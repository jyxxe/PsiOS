//! Read evidence visible to a local operator even when Core is unavailable.
use crate::{
    Result, err, linux_cgroup, linux_clock, linux_proc,
    node::{mounts, pressure},
    require,
};
use rustix::fs::{AtFlags, FileType, Mode, OFlags, Stat, fstat, fstatfs, open, openat, statat};
use rustix::io::Errno;
use rustix::time::{ClockId, clock_gettime};
use serde_json::{Value, json};
use std::{
    fs,
    io::{self, Read},
    os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt},
    path::Path,
};
use uuid::Uuid;

const MANIFEST: &str = "/psios-deployment.json";
const MANIFEST_LIMIT: u64 = 64 * 1024;
const TMPFS_MAGIC: u32 = 0x0102_1994;
const DIRECTORY: OFlags = OFlags::PATH
    .union(OFlags::DIRECTORY)
    .union(OFlags::NOFOLLOW)
    .union(OFlags::CLOEXEC);

fn manifest(path: &Path) -> Result<(Value, String)> {
    let unavailable = || {
        err(
            "UnsupportedCapability",
            "expected a native PsiOS deployment manifest",
        )
    };
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags((OFlags::NOFOLLOW | OFlags::NONBLOCK).bits() as i32)
        .open(path)
        .map_err(|_| unavailable())?;
    let info = file.metadata()?;
    require(
        info.is_file()
            && info.uid() == 0
            && info.gid() == 0
            && info.nlink() == 1
            && info.mode() & 0o7777 == 0o644
            && (1..=MANIFEST_LIMIT).contains(&info.len()),
        "UnsupportedCapability",
        "native deployment manifest lacks expected custody or size",
    )?;
    let mut bytes = Vec::with_capacity(info.len() as usize);
    (&file).take(MANIFEST_LIMIT + 1).read_to_end(&mut bytes)?;
    let revision = |metadata: &fs::Metadata| {
        (
            metadata.dev(),
            metadata.ino(),
            metadata.len(),
            metadata.mtime(),
            metadata.mtime_nsec(),
            metadata.ctime(),
            metadata.ctime_nsec(),
        )
    };
    require(
        bytes.len() as u64 == info.len()
            && revision(&info) == revision(&fs::symlink_metadata(path)?),
        "Conflict",
        "native deployment manifest changed during observation",
    )?;
    let data = psios_api::parse(&bytes)?;
    let source = data["core_source_commit"].as_str().unwrap_or_default();
    let volumes = &data["required_filesystems"];
    let uuid = |key: &str| {
        volumes[key].as_str().is_some_and(|value| {
            Uuid::parse_str(value).is_ok_and(|id| !id.is_nil() && id.to_string() == value)
        })
    };
    if data["format"].as_u64() != Some(1)
        || data["architecture"] != "x86_64"
        || data["firmware"] != "UEFI"
        || source.len() != 40
        || !source
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        || !uuid("state")
        || !uuid("home")
        || volumes["state"] == volumes["home"]
    {
        return Err(unavailable());
    }
    Ok((data, psios_api::sha256(&bytes)))
}

fn socket_status(path: &Path) -> &'static str {
    match fs::symlink_metadata(path) {
        Ok(info) if info.file_type().is_socket() => "Present",
        Ok(_) => "UnexpectedType",
        Err(error) if error.kind() == io::ErrorKind::NotFound => "Absent",
        Err(_) => "Unavailable",
    }
}

fn core_endpoint(profile: Option<&Value>) -> Value {
    let (profile, service_uid, directory_mode) = match profile {
        None => ("Default", 1000, 0o700),
        Some(value) if value == "SeparateOwnerV1" => ("SeparateOwnerV1", 1001, 0o2750),
        Some(_) => return json!({"status":"Unsupported"}),
    };
    let expected = json!({"uid":service_uid,"gid":1000,"mode":"0660"});
    let sample = || -> io::Result<Option<Stat>> {
        let runtime = open("/run", DIRECTORY, Mode::empty())?;
        let root = fstat(&runtime)?;
        if root.st_uid != 0
            || root.st_gid != 0
            || root.st_mode & 0o7777 != 0o755
            || fstatfs(&runtime)?.f_type as u32 != TMPFS_MAGIC
        {
            return Err(io::ErrorKind::InvalidData.into());
        }
        let directory = openat(&runtime, "psios", DIRECTORY, Mode::empty())?;
        let before = fstat(&directory)?;
        if before.st_dev != root.st_dev
            || before.st_uid != service_uid
            || before.st_gid != 1000
            || before.st_mode & 0o7777 != directory_mode
        {
            return Err(io::ErrorKind::InvalidData.into());
        }
        let socket = || statat(&directory, "api.sock", AtFlags::SYMLINK_NOFOLLOW);
        let entry = match socket() {
            Ok(info) if FileType::from_raw_mode(info.st_mode) == FileType::Socket => Some(info),
            Ok(_) => return Err(io::ErrorKind::InvalidData.into()),
            Err(Errno::NOENT) => None,
            Err(error) => return Err(error.into()),
        };
        let stamp = |info: &Stat| {
            (
                info.st_dev,
                info.st_ino,
                info.st_uid,
                info.st_gid,
                info.st_mode,
            )
        };
        let current = open("/run", DIRECTORY, Mode::empty())?;
        if stamp(&root) != stamp(&fstat(&current)?)
            || stamp(&before) != stamp(&statat(&current, "psios", AtFlags::SYMLINK_NOFOLLOW)?)
            || match (&entry, socket()) {
                (Some(old), Ok(new)) => stamp(old) != stamp(&new),
                (None, Err(Errno::NOENT)) => false,
                _ => true,
            }
        {
            return Err(io::ErrorKind::Interrupted.into());
        }
        Ok(entry)
    };
    match sample() {
        Ok(Some(info)) => {
            let observed = json!({"uid":info.st_uid,"gid":info.st_gid,
                                  "mode":format!("{:04o}", info.st_mode & 0o7777)});
            json!({"profile":profile,"status":if observed == expected { "Observed" } else { "Invalid" },
                   "expected":expected,"socket":observed})
        }
        Ok(None) => json!({"profile":profile,"status":"Absent","expected":expected}),
        Err(error) => json!({"profile":profile,"expected":expected,
                            "status":if error.kind() == io::ErrorKind::InvalidData { "Invalid" } else { "Unavailable" }}),
    }
}

fn core_resources(expected: Option<&Value>) -> Value {
    let Some(expected) = expected else {
        return json!({"status":"NotConfigured"});
    };
    let valid = expected.as_object().is_some_and(|limits| {
        limits.len() == 3
            && [("cpu_millicores", 10), ("memory_mib", 1), ("pids_max", 1)]
                .into_iter()
                .all(|(key, min)| {
                    limits
                        .get(key)
                        .and_then(Value::as_u64)
                        .is_some_and(|n| (min..(1_u64 << 31)).contains(&n))
                })
    });
    if !valid {
        return json!({"status":"Invalid"});
    }
    let sample = || -> io::Result<Value> {
        let path = Path::new("psios-core");
        let group = linux_cgroup::group(linux_cgroup::root()?, path)?;
        let identity = fstat(&group).map_err(io::Error::from)?;
        let observation = pressure::cgroup_snapshot(&group)?;
        let current = linux_cgroup::group(linux_cgroup::root()?, path)?;
        let after = fstat(&current).map_err(io::Error::from)?;
        if (identity.st_dev, identity.st_ino) != (after.st_dev, after.st_ino) {
            return Err(io::ErrorKind::Interrupted.into());
        }
        Ok(observation)
    };
    match sample() {
        Ok(observation) => {
            json!({"status":"Observed","expected_limits":expected,"value":observation})
        }
        Err(_) => json!({"status":"Unavailable","expected_limits":expected}),
    }
}

fn clock_evidence() -> Value {
    let realtime = clock_gettime(ClockId::Realtime);
    // Linux timex contains integer fields. Zero modes make adjtimex read-only.
    let mut observation: libc::timex = unsafe { std::mem::zeroed() };
    let state = unsafe { libc::adjtimex(&mut observation) };
    let discipline = if state < 0 {
        json!({"status": "Unavailable"})
    } else {
        let kernel_state = match state {
            libc::TIME_OK => "Normal",
            libc::TIME_INS => "LeapInsertionPending",
            libc::TIME_DEL => "LeapDeletionPending",
            libc::TIME_OOP => "LeapInProgress",
            libc::TIME_WAIT => "LeapCompleted",
            libc::TIME_ERROR => "ClockError",
            _ => "Unknown",
        };
        json!({
            "status": "Observed",
            "state": kernel_state,
            "unsynchronized": observation.status & libc::STA_UNSYNC != 0,
            "max_error_us": u64::try_from(observation.maxerror).ok(),
            "estimated_error_us": u64::try_from(observation.esterror).ok(),
        })
    };
    json!({
        "realtime_utc": {"unix_seconds": realtime.tv_sec, "nanoseconds": realtime.tv_nsec},
        "kernel_discipline": discipline,
    })
}

/// Observe the installed native boot in the caller's Linux namespace.
pub fn native_status() -> Result<Value> {
    let (manifest, digest) = manifest(Path::new(MANIFEST))?;
    let proc = linux_proc::root()?;
    let boot_id = linux_clock::boot_id_in(&proc)?;
    let kernel = linux_proc::kernel_release(&proc)?;
    let storage = mounts::native_storage(&proc)?;
    Ok(json!({
        "boot_id": boot_id,
        "kernel_release": kernel,
        "boottime_ms": linux_clock::elapsed_millis()?,
        "clock": clock_evidence(),
        "deployment_manifest_sha256": digest,
        "core_source_commit": manifest["core_source_commit"],
        "firmware": if Path::new("/sys/firmware/efi").is_dir() { "UEFI" } else { "Unavailable" },
        "secure_boot_required": manifest["secure_boot"].is_object()
            || manifest["secure_boot_enforcement_required"] == true,
        "expected_filesystems": {
            "state": manifest["required_filesystems"]["state"],
            "home": manifest["required_filesystems"]["home"],
        },
        "storage": storage,
        "core_cgroup": core_resources(manifest.get("core_limits")),
        "core_socket": socket_status(Path::new("/run/psios/api.sock")),
        "core_endpoint": core_endpoint(manifest.get("core_service_identity")),
    }))
}

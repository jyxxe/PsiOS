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
    collections::BTreeSet,
    fs,
    io::{self, Read},
    os::{
        fd::AsRawFd,
        unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt},
    },
    path::Path,
};
use uuid::Uuid;

const MANIFEST: &str = "/psios-deployment.json";
const BOOT_EVIDENCE: &str = "psios-boot.json";
const MANIFEST_LIMIT: u64 = 64 * 1024;
const TMPFS_MAGIC: u32 = 0x0102_1994;
const DIRECTORY: OFlags = OFlags::PATH
    .union(OFlags::DIRECTORY)
    .union(OFlags::NOFOLLOW)
    .union(OFlags::CLOEXEC);
const EVIDENCE_LIMIT: u64 = 1024;

fn read_record(path: &Path, mode: u32, limit: u64, device: Option<u64>) -> Result<Option<Vec<u8>>> {
    let file = match fs::OpenOptions::new()
        .read(true)
        .custom_flags((OFlags::NOFOLLOW | OFlags::NONBLOCK).bits() as i32)
        .open(path)
    {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error.into()),
    };
    let info = file.metadata()?;
    require(
        info.is_file()
            && info.uid() == 0
            && info.gid() == 0
            && info.nlink() == 1
            && device.is_none_or(|dev| info.dev() == dev)
            && info.mode() & 0o7777 == mode
            && (1..=limit).contains(&info.len()),
        "UnsupportedCapability",
        "native metadata lacks expected custody or size",
    )?;
    let mut bytes = Vec::with_capacity(info.len() as usize);
    (&file).take(limit + 1).read_to_end(&mut bytes)?;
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
        "native metadata changed during observation",
    )?;
    Ok(Some(bytes))
}

fn manifest(path: &Path) -> Result<(Value, String)> {
    let unavailable = || {
        err(
            "UnsupportedCapability",
            "expected a native PsiOS deployment manifest",
        )
    };
    let bytes = read_record(path, 0o644, MANIFEST_LIMIT, None)?.ok_or_else(unavailable)?;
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
        || data
            .get("uefi_boot_entries")
            .is_some_and(|enabled| enabled.as_bool() != Some(true))
    {
        return Err(unavailable());
    }
    Ok((data, psios_api::sha256(&bytes)))
}

fn boot_evidence(boot_id: &str, digest: &str) -> Result<Option<Value>> {
    let flags = OFlags::PATH | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let runtime = open("/run", flags, Mode::empty()).map_err(io::Error::from)?;
    let info = fstat(&runtime).map_err(io::Error::from)?;
    require(
        fstatfs(&runtime).map_err(io::Error::from)?.f_type as u32 == TMPFS_MAGIC
            && info.st_uid == 0
            && info.st_gid == 0
            && info.st_mode & 0o7777 == 0o755,
        "UnsupportedCapability",
        "native firmware evidence requires the protected runtime mount",
    )?;
    let path = format!("/proc/self/fd/{}/{BOOT_EVIDENCE}", runtime.as_raw_fd());
    let evidence = read_record(Path::new(&path), 0o444, EVIDENCE_LIMIT, Some(info.st_dev))?;
    let current = open("/run", flags, Mode::empty()).map_err(io::Error::from)?;
    let after = fstat(current).map_err(io::Error::from)?;
    require(
        (
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_uid,
            info.st_gid,
        ) == (
            after.st_dev,
            after.st_ino,
            after.st_mode,
            after.st_uid,
            after.st_gid,
        ),
        "Conflict",
        "native runtime mount changed during firmware observation",
    )?;
    let Some(bytes) = evidence else {
        return Ok(None);
    };
    let record = psios_api::parse(&bytes)?;
    require(
        record["format"].as_u64() == Some(1)
            && record["boot_id"] == boot_id
            && record["deployment_manifest_sha256"] == digest,
        "Conflict",
        "native evidence does not match the current deployment and boot",
    )?;
    Ok(Some(record))
}

fn secure_boot_observation(evidence: &Result<Option<Value>>, required: bool) -> &'static str {
    match evidence {
        Ok(Some(record)) => match record["secure_boot"].as_str() {
            Some("Enforced") if required => "Enforced",
            Some("Unmeasured") if !required => "Unmeasured",
            _ => "Invalid",
        },
        Ok(None) => "Unavailable",
        Err(_) => "Invalid",
    }
}

fn uefi_boot_entries(evidence: &Result<Option<Value>>, enabled: bool) -> Value {
    if !enabled {
        return json!({"status": "NotRequested"});
    }
    let entries = match evidence {
        Ok(Some(record)) => &record["uefi_boot_entries"],
        Ok(None) => return json!({"status": "Unavailable"}),
        Err(_) => return json!({"status": "Invalid"}),
    };
    if entries["status"] == "Unavailable" {
        return json!({"status": "Unavailable"});
    }
    if entries["status"] == "Observed" {
        let entry = |value: &Value| u16::try_from(value.as_u64()?).ok();
        if let (Some(current), Some(order)) =
            (entry(&entries["current"]), entries["order"].as_array())
            && (1..=64).contains(&order.len())
            && order
                .iter()
                .map(entry)
                .collect::<Option<BTreeSet<_>>>()
                .is_some_and(|seen| seen.len() == order.len())
        {
            return json!({"status": "Observed", "current": current, "order": order});
        }
    }
    json!({"status": "Invalid"})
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
    let secure_boot_required = manifest["secure_boot_enforcement_required"] == true;
    let evidence = boot_evidence(&boot_id, &digest);
    Ok(json!({
        "boot_id": boot_id,
        "kernel_release": kernel,
        "boottime_ms": linux_clock::elapsed_millis()?,
        "clock": clock_evidence(),
        "deployment_manifest_sha256": digest,
        "core_source_commit": manifest["core_source_commit"],
        "firmware": if Path::new("/sys/firmware/efi").is_dir() { "UEFI" } else { "Unavailable" },
        "secure_boot_required": secure_boot_required,
        "secure_boot_observation": secure_boot_observation(&evidence, secure_boot_required),
        "uefi_boot_entries": uefi_boot_entries(&evidence, manifest["uefi_boot_entries"] == true),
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

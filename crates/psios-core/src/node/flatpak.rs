//! Bounded observations of installed applications through the local Flatpak backend.
use super::sysfs::{inventory_page, validate_inventory};
use crate::{Result, command, err, host::Work, linux_clock, now, require};
use psios_api::{DeviceInventoryQuery, sha256};
use serde::Serialize;
use serde_json::{Value, json};
use std::{fs, os::unix::fs::MetadataExt, process::Command};

pub(crate) const TOOL: &str = "node.flatpak_apps";
pub(crate) const FORMAT: u32 = super::usb::FORMAT + 1;
const MAX_ROWS: usize = 256;
const LABEL: &str = "Flatpak application inventory";

#[derive(PartialEq, Eq, Serialize)]
struct Application {
    reference: String,
    origin: Option<String>,
    commit: String,
}

fn name(part: &str, maximum: usize) -> bool {
    (1..=maximum).contains(&part.len())
        && !matches!(part, "." | "..")
        && part
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"._-".contains(&byte))
}

fn application_ref(reference: &str) -> Option<String> {
    let reference = reference.strip_prefix("app/").unwrap_or(reference);
    let mut segments = reference.split('/');
    let (id, arch, branch) = (segments.next()?, segments.next()?, segments.next()?);
    (segments.next().is_none()
        && id.contains('.')
        && name(id, 255)
        && name(arch, 32)
        && name(branch, 128))
    .then(|| format!("app/{reference}"))
}

fn applications(bytes: &[u8]) -> Result<Vec<Application>> {
    let malformed = || {
        err(
            "DependencyUnavailable",
            "Flatpak returned invalid application metadata",
        )
    };
    let text = std::str::from_utf8(bytes).map_err(|_| malformed())?;
    let mut rows = Vec::new();
    for line in text.lines() {
        require(
            rows.len() < MAX_ROWS,
            "QuotaExceeded",
            "Flatpak observation exceeds 256 applications",
        )?;
        let mut columns = line.split('\t');
        let (Some(reference), Some(origin), Some(commit), None) = (
            columns.next(),
            columns.next(),
            columns.next(),
            columns.next(),
        ) else {
            return Err(malformed());
        };
        let reference = application_ref(reference).ok_or_else(malformed)?;
        require(
            (matches!(origin, "" | "-") || name(origin, 255))
                && commit.len() == 64
                && commit
                    .bytes()
                    .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte)),
            "DependencyUnavailable",
            "Flatpak returned invalid deployment identity",
        )?;
        rows.push(Application {
            reference,
            origin: (!matches!(origin, "" | "-")).then(|| origin.to_owned()),
            commit: commit.to_owned(),
        });
    }
    rows.sort_unstable_by(|left, right| left.reference.cmp(&right.reference));
    require(
        rows.windows(2)
            .all(|pair| pair[0].reference != pair[1].reference),
        "Conflict",
        "Flatpak returned duplicate installed application references",
    )?;
    Ok(rows)
}

fn sample() -> Result<Vec<Application>> {
    let mut command = Command::new("/usr/bin/flatpak");
    command
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("LC_ALL", "C")
        .env("GIO_USE_VFS", "local")
        .args([
            "list",
            "--system",
            "--app",
            "--columns=ref:full,origin:full,active:full",
        ]);
    let output = command::capture(command, false, "Flatpak", 4)?;
    require(
        !output.truncated,
        "QuotaExceeded",
        "Flatpak inventory exceeds the output limit",
    )?;
    require(
        output.stderr.is_empty(),
        "DependencyUnavailable",
        "Flatpak reported incomplete application metadata",
    )?;
    applications(&output.stdout)
}

pub(crate) fn validate(query: &DeviceInventoryQuery) -> Result<()> {
    validate_inventory(query, LABEL, MAX_ROWS)
}

pub(super) fn observe(work: &Work, query: &DeviceInventoryQuery) -> Result<Value> {
    let boot_id = linux_clock::boot_id()?;
    let mount_namespace = fs::metadata("/proc/self/ns/mnt")?.ino();
    let applications = sample()?;
    require(
        applications == sample()? && mount_namespace == fs::metadata("/proc/self/ns/mnt")?.ino(),
        "Conflict",
        "Flatpak applications changed during observation",
    )?;
    let digest = sha256(&serde_json::to_vec(&(
        "psios/node.flatpak_apps/1",
        work.target.reference(),
        &work.task.owner,
        &work.task.spec["delegation_ref"],
        &boot_id,
        mount_namespace,
        &applications,
    ))?);
    let (page, next) = inventory_page(&applications, query, &digest, LABEL)?;
    Ok(
        json!({"scope":"System","boot_id":boot_id,"mount_namespace_inode":mount_namespace.to_string(),
              "observed_at":now(),"applications":page,"snapshot_digest":digest,"next_cursor":next}),
    )
}

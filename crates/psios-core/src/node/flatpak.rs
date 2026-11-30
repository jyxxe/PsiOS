//! Bounded observations of installed applications through the local Flatpak backend.
pub(crate) mod context;
pub(crate) mod runtime;

use super::sysfs::{inventory_page, validate_inventory};
use crate::{Result, command, err, host::Work, linux_clock, now, require};
use psios_api::{DeviceInventoryQuery, FlatpakContextQuery, MAX_FLATPAK_INVENTORY_ROWS, sha256};
use serde::Serialize;
use serde_json::{Value, json};
use std::{
    fs,
    os::unix::fs::MetadataExt,
    process::Command,
    time::{Duration, Instant},
};

pub(crate) const TOOL: &str = "node.flatpak_apps";
pub(crate) const FORMAT: u32 = crate::chat::THREADS_FORMAT + 1;
const MAX_ROWS: usize = MAX_FLATPAK_INVENTORY_ROWS as usize;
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
    deployment_ref(reference, "app/")
}

fn deployment_ref(reference: &str, prefix: &str) -> Option<String> {
    let reference = reference.strip_prefix(prefix).unwrap_or(reference);
    let mut segments = reference.split('/');
    let (id, arch, branch) = (segments.next()?, segments.next()?, segments.next()?);
    (segments.next().is_none()
        && id.contains('.')
        && name(id, 255)
        && name(arch, 32)
        && name(branch, 128))
    .then(|| format!("{prefix}{reference}"))
}

fn commit_bytes(value: &str) -> bool {
    value
        .bytes()
        .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

pub(crate) fn validate_deployment(query: &FlatpakContextQuery) -> Result<()> {
    require(
        application_ref(&query.reference).as_deref() == Some(query.reference.as_str())
            && query.expected_commit.len() == 64
            && commit_bytes(&query.expected_commit),
        "InvalidArgument",
        "expected an exact Flatpak application reference and full commit",
    )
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
                && matches!(commit.len(), 12 | 64)
                && commit_bytes(commit),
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

fn flatpak(args: &[&str], deadline: Instant) -> Result<Vec<u8>> {
    let remaining = deadline.saturating_duration_since(Instant::now());
    require(
        !remaining.is_zero(),
        "DependencyUnavailable",
        "Flatpak inventory exceeded its time limit",
    )?;
    let mut command = Command::new("/usr/bin/flatpak");
    command
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("LC_ALL", "C")
        .env("GIO_USE_VFS", "local")
        .args(args);
    let output = command::capture_for(command, false, "Flatpak", remaining)?;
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
    Ok(output.stdout)
}

fn full_commit(reference: &str, deadline: Instant) -> Result<String> {
    let bytes = flatpak(
        &["info", "--system", "--show-commit", "--", reference],
        deadline,
    )?;
    let commit = std::str::from_utf8(&bytes).map_err(|_| {
        err(
            "DependencyUnavailable",
            "Flatpak returned invalid commit metadata",
        )
    })?;
    let commit = commit.strip_suffix('\n').unwrap_or(commit);
    require(
        commit.len() == 64 && commit_bytes(commit),
        "DependencyUnavailable",
        "Flatpak returned an invalid full deployment commit",
    )?;
    Ok(commit.to_owned())
}

fn sample(deadline: Instant) -> Result<Vec<Application>> {
    let list = flatpak(
        &[
            "list",
            "--system",
            "--app",
            "--columns=ref:full,origin:full,active:full",
        ],
        deadline,
    )?;
    let mut rows = applications(&list)?;
    // The list renderer abbreviates commits even when its display column is full width.
    for application in &mut rows {
        let commit = full_commit(&application.reference, deadline)?;
        require(
            commit.starts_with(&application.commit),
            "Conflict",
            "Flatpak deployment changed during observation",
        )?;
        application.commit = commit;
    }
    Ok(rows)
}

pub(crate) fn validate(query: &DeviceInventoryQuery) -> Result<()> {
    validate_inventory(query, LABEL, MAX_ROWS)
}

pub(super) fn observe(work: &Work, query: &DeviceInventoryQuery) -> Result<Value> {
    let boot_id = linux_clock::boot_id()?;
    let mount_namespace = fs::metadata("/proc/self/ns/mnt")?.ino();
    let deadline = Instant::now() + Duration::from_secs(8);
    let applications = sample(deadline)?;
    require(
        applications == sample(deadline)?
            && mount_namespace == fs::metadata("/proc/self/ns/mnt")?.ino(),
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

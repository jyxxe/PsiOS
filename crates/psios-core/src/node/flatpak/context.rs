//! Observe the static permissions Flatpak reports for an exact installed application.
use super::{application_ref, commit_bytes, flatpak, full_commit};
use crate::{Result, err, linux_clock, now, require};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    os::unix::fs::MetadataExt,
    time::{Duration, Instant},
};

pub(crate) const TOOL: &str = "node.flatpak_context";
pub(crate) const FORMAT: u32 = super::FORMAT + 1;
const MAX_METADATA: usize = 16 * 1024;

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Query {
    reference: String,
    expected_commit: String,
}

impl Query {
    pub(crate) fn validate(&self) -> Result<()> {
        require(
            application_ref(&self.reference).as_deref() == Some(self.reference.as_str())
                && self.expected_commit.len() == 64
                && commit_bytes(&self.expected_commit),
            "InvalidArgument",
            "Flatpak context requires an exact app reference and full commit",
        )
    }
}

#[derive(Default, PartialEq, Eq, Serialize)]
struct Permissions {
    context: BTreeMap<String, String>,
    session_bus_policy: BTreeMap<String, String>,
    system_bus_policy: BTreeMap<String, String>,
}

fn permissions(bytes: &[u8]) -> Result<Permissions> {
    require(
        bytes.len() <= MAX_METADATA,
        "QuotaExceeded",
        "Flatpak permissions exceed the metadata limit",
    )?;
    let malformed = || {
        err(
            "DependencyUnavailable",
            "invalid Flatpak permissions metadata",
        )
    };
    let text = std::str::from_utf8(bytes).map_err(|_| malformed())?;
    let mut result = Permissions::default();
    let mut seen = BTreeSet::new();
    let mut group = "";
    for line in text.lines().filter(|line| !line.is_empty()) {
        if let Some(header) = line.strip_prefix('[') {
            group = header.strip_suffix(']').ok_or_else(malformed)?;
            require(
                seen.insert(group),
                "DependencyUnavailable",
                "duplicate Flatpak permissions group",
            )?;
            continue;
        }
        let entries = match group {
            "Context" => &mut result.context,
            "Session Bus Policy" => &mut result.session_bus_policy,
            "System Bus Policy" => &mut result.system_bus_policy,
            _ => continue,
        };
        let (key, value) = line.split_once('=').ok_or_else(malformed)?;
        require(
            (1..=256).contains(&key.len())
                && key.bytes().all(|byte| byte.is_ascii_graphic())
                && value.chars().all(|ch| !ch.is_control()),
            "DependencyUnavailable",
            "invalid Flatpak permissions entry",
        )?;
        require(
            entries.insert(key.to_owned(), value.to_owned()).is_none(),
            "DependencyUnavailable",
            "duplicate Flatpak permissions entry",
        )?;
    }
    Ok(result)
}

pub(crate) fn observe(query: &Query) -> Result<Value> {
    let boot_id = linux_clock::boot_id()?;
    let mount_namespace = fs::metadata("/proc/self/ns/mnt")?.ino();
    let deadline = Instant::now() + Duration::from_secs(6);
    let commit = full_commit(&query.reference, deadline)?;
    require(
        commit == query.expected_commit,
        "PreconditionFailed",
        "Flatpak deployment commit changed",
    )?;
    let read = || {
        permissions(&flatpak(
            &[
                "info",
                "--system",
                "--show-permissions",
                "--",
                &query.reference,
            ],
            deadline,
        )?)
    };
    let report = read()?;
    require(
        report == read()?
            && commit == full_commit(&query.reference, deadline)?
            && mount_namespace == fs::metadata("/proc/self/ns/mnt")?.ino(),
        "Conflict",
        "Flatpak permissions or deployment changed during observation",
    )?;
    Ok(
        json!({"scope":"System","reference":query.reference,"commit":commit,
              "boot_id":boot_id,"mount_namespace_inode":mount_namespace.to_string(),
              "observed_at":now(),"permissions":report}),
    )
}

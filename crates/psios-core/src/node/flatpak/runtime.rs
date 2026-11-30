//! Observe the installed runtime of one exact system Flatpak deployment.
use super::{deployment_ref, flatpak, full_commit};
use crate::{Result, err, linux_clock, now, require};
use psios_api::{
    FlatpakContextQuery, FlatpakDeploymentRevision, FlatpakRuntimeObservation, FlatpakScope,
    NODE_FLATPAK_RUNTIME_TOOL,
};
use serde_json::Value;
use std::{
    fs,
    os::unix::fs::MetadataExt,
    time::{Duration, Instant},
};

pub(crate) const TOOL: &str = NODE_FLATPAK_RUNTIME_TOOL;
pub(crate) const FORMAT: u32 = crate::mcp_tasks::FLATPAK_BINDING_FORMAT + 1;

fn installed_runtime(application: &str, deadline: Instant) -> Result<FlatpakDeploymentRevision> {
    let bytes = flatpak(
        &["info", "--system", "--show-runtime", "--", application],
        deadline,
    )?;
    let invalid = || {
        err(
            "DependencyUnavailable",
            "Flatpak returned an invalid runtime reference",
        )
    };
    let reported = std::str::from_utf8(&bytes).map_err(|_| invalid())?;
    let reported = reported.strip_suffix('\n').unwrap_or(reported);
    let reference = deployment_ref(reported, "runtime/").ok_or_else(invalid)?;
    let commit = full_commit(&reference, deadline)?;
    Ok(FlatpakDeploymentRevision { reference, commit })
}

pub(crate) fn observe(query: &FlatpakContextQuery) -> Result<Value> {
    let boot_id = linux_clock::boot_id()?;
    let mount_namespace = fs::metadata("/proc/self/ns/mnt")?.ino();
    let deadline = Instant::now() + Duration::from_secs(6);
    let application = &query.reference;
    let commit = full_commit(application, deadline)?;
    require(
        commit == query.expected_commit,
        "PreconditionFailed",
        "Flatpak deployment commit changed",
    )?;
    let runtime = installed_runtime(application, deadline)?;
    require(
        runtime == installed_runtime(application, deadline)?
            && commit == full_commit(application, deadline)?
            && mount_namespace == fs::metadata("/proc/self/ns/mnt")?.ino(),
        "Conflict",
        "Flatpak application or runtime changed during observation",
    )?;
    Ok(serde_json::to_value(FlatpakRuntimeObservation {
        scope: FlatpakScope::System,
        application: FlatpakDeploymentRevision {
            reference: application.clone(),
            commit,
        },
        runtime,
        boot_id,
        mount_namespace_inode: mount_namespace.to_string(),
        observed_at: now(),
    })?)
}

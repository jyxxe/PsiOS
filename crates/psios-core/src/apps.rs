//! OCI adapter for a trusted local Docker Engine. No registry pulls, shell or client-provided host paths.
use crate::{
    db::{Db, Doc},
    host::{Action, Install, VolumeAccess, Work},
    policy, *,
};
use psios_api::{VERSION, id};
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};
use std::{collections::BTreeMap, os::unix::fs::FileTypeExt, process::Command};

pub(crate) mod artifact_install;
pub(crate) mod attached_read;
pub(crate) mod capture;
pub(crate) mod catalog;
mod cgroup;
pub(crate) mod create_recovery;
pub(crate) mod health;
pub(crate) mod inventory;
pub(crate) mod log_tail;
pub(crate) mod mount_observation;
pub(crate) mod publisher;
pub(crate) mod release_archive;
pub(crate) mod release_retirement;
pub(crate) mod restart;
pub(crate) mod restore_archive;
pub(crate) mod restore_image;
pub(crate) mod stop;
pub(crate) mod volume_rebind;

pub(crate) const RUN_TMPFS_FORMAT: u32 = crate::node::credentials::FORMAT + 1;
const MAX_EPHEMERAL_BYTES: u64 = 64 * 1024 * 1024;

fn environment(env: &BTreeMap<String, String>) -> Result<()> {
    require(
        env.len() <= 32,
        "InvalidArgument",
        &format!(
            "OCI environment has {} entries, over the 32-entry limit",
            env.len()
        ),
    )?;
    for (key, value) in env {
        require(
            !key.is_empty(),
            "InvalidArgument",
            "OCI environment key must not be empty",
        )?;
        require(
            key.len() < 128,
            "InvalidArgument",
            &format!(
                "OCI environment key {key:?} is {} bytes, must be under 128 bytes",
                key.len()
            ),
        )?;
        require(
            key.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_'),
            "InvalidArgument",
            &format!(
                "OCI environment key {key:?} must contain only ASCII letters, digits and underscore"
            ),
        )?;
        require(
            value.len() <= 1024,
            "InvalidArgument",
            &format!(
                "OCI environment value for {key:?} is {} bytes, over the 1024-byte limit",
                value.len()
            ),
        )?;
        require(
            !value.contains('\0'),
            "InvalidArgument",
            &format!("OCI environment value for {key:?} contains a NUL byte"),
        )?;
    }
    Ok(())
}
fn valid_image_id(image: &str) -> bool {
    image.len() == 71
        && image.starts_with("sha256:")
        && image[7..]
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}
fn install_label(field: &'static str, value: &str) -> Result<()> {
    require(
        !value.is_empty(),
        "InvalidArgument",
        &format!("OCI {field} must not be empty"),
    )?;
    require(
        value.len() <= 200,
        "InvalidArgument",
        &format!(
            "OCI {field} is {} bytes, over the 200-byte limit",
            value.len()
        ),
    )?;
    require(
        !value.chars().any(char::is_control),
        "InvalidArgument",
        &format!("OCI {field} contains a control character"),
    )
}

pub fn validate(s: &Install) -> Result<()> {
    install_label("name", &s.name)?;
    install_label("release_version", &s.release_version)?;
    install_label("license_expression", &s.license_expression)?;
    require(
        valid_image_id(&s.image_id),
        "InvalidArgument",
        "expected immutable local OCI image configuration digest",
    )?;
    require(
        !s.argv.is_empty(),
        "InvalidArgument",
        "OCI argv must contain between 1 and 64 entries",
    )?;
    require(
        s.argv.len() <= 64,
        "InvalidArgument",
        &format!(
            "OCI argv has {} entries, over the 64-entry limit",
            s.argv.len()
        ),
    )?;
    let program = &s.argv[0];
    let shown = if program.len() <= 64 {
        format!("{program:?}")
    } else {
        format!("a relative path of {} bytes", program.len())
    };
    require(
        program.starts_with('/'),
        "InvalidArgument",
        &format!("OCI argv[0] must be an absolute path, got {shown}"),
    )?;
    for (index, argument) in s.argv.iter().enumerate() {
        require(
            argument.len() <= 4096,
            "InvalidArgument",
            &format!(
                "OCI argv[{index}] is {} bytes, over the 4096-byte limit",
                argument.len()
            ),
        )?;
        require(
            !argument.contains('\0'),
            "InvalidArgument",
            &format!("OCI argv[{index}] contains a NUL byte"),
        )?;
    }
    require(
        (10..=4000).contains(&s.cpu_millicores),
        "InvalidArgument",
        &format!(
            "OCI cpu millicores {} must be between 10 and 4000",
            s.cpu_millicores
        ),
    )?;
    require(
        (16 * 1024 * 1024..=2 * 1024 * 1024 * 1024).contains(&s.memory_max_bytes),
        "InvalidArgument",
        &format!(
            "OCI memory limit {} bytes must be between 16777216 and 2147483648 bytes",
            s.memory_max_bytes
        ),
    )?;
    require(
        (4..=256).contains(&s.pids_max),
        "InvalidArgument",
        &format!("OCI pid limit {} must be between 4 and 256", s.pids_max),
    )?;
    require(
        (4096..=MAX_EPHEMERAL_BYTES).contains(&s.ephemeral_max_bytes),
        "InvalidArgument",
        &format!(
            "OCI ephemeral storage limit {} bytes must be between 4096 and 67108864 bytes",
            s.ephemeral_max_bytes
        ),
    )?;
    if let Some(run) = s.run_max_bytes {
        let page = rustix::param::page_size() as u64;
        require(
            (4096..=MAX_EPHEMERAL_BYTES).contains(&run)
                && run.is_multiple_of(page)
                && run + s.ephemeral_max_bytes.next_multiple_of(page) <= MAX_EPHEMERAL_BYTES,
            "InvalidArgument",
            &format!(
                "OCI /run tmpfs limit {} bytes must be page-aligned, between 4096 and 67108864 bytes, and fit with ephemeral storage",
                run
            ),
        )?;
    }
    if let Some(probe) = &s.health_check {
        probe.validate()?;
    }
    environment(&s.environment)
}
pub fn profiles(db: &Db<'_>) -> Result<()> {
    let profiles = [
        (
            "oci-local",
            "RuntimeProfile",
            json!({
                "driver": "Docker",
                "image": "local-config-digest",
                "rootfs": "ReadOnly",
                "restart": "Never"
            }),
        ),
        (
            "oci-user",
            "ExecutionIdentityProfile",
            json!({
                "uid": rustix::process::geteuid().as_raw(),
                "gid": rustix::process::getegid().as_raw(),
                "capabilities": [],
                "no_new_privileges": true
            }),
        ),
        (
            "oci-namespaces",
            "NamespaceProfile",
            json!({
                "pid": "private",
                "ipc": "none",
                "network": "none",
                "user_mapping": "engine-default",
                "seccomp": "engine-default"
            }),
        ),
        (
            "oci-io",
            "IOProfile",
            json!({
                "ephemeral": "bounded tmpfs",
                "persistent": "explicit volume",
                "block_io_quota": "Unsupported"
            }),
        ),
        (
            "oci-network",
            "NetworkPolicy",
            json!({"driver": "none", "ports": [], "egress": false}),
        ),
        (
            "oci-health",
            "HealthCheck",
            json!({
                "probe": "inspect container ID, image, application label and State.Running",
                "scope": "process liveness"
            }),
        ),
        (
            "local-migration",
            "MigrationPlan",
            json!({"online_migrations": "Unsupported", "data_format": "application-managed"}),
        ),
        (
            "local-rollback",
            "RollbackPolicy",
            json!({"automatic": false, "restore": "separate offline volume clone"}),
        ),
        (
            "local-backup",
            "BackupPolicy",
            json!({
                "scope": "single offline volume",
                "consistency": "crash_consistent",
                "restore": "new incarnation"
            }),
        ),
        (
            "local-files",
            "VolumeSchema",
            json!({"format": "directory", "attachment": "single_node_rw"}),
        ),
    ];
    for (id, kind, body) in profiles {
        db.create(kind, id, policy::SYSTEM, body.clone(), body)?;
    }
    Ok(())
}
pub fn launch_spec(db: &Db<'_>, app: &Doc, authorizing_start: bool) -> Result<Install> {
    launch_from_history(db.c, app, |release, spec| {
        release_retirement::available(db, release)?;
        artifact_install::check_release_source(db, release)?;
        if authorizing_start {
            publisher::check_launch(db, release, spec)?;
        }
        Ok(())
    })
}

fn launch_from_history(
    conn: &rusqlite::Connection,
    app: &Doc,
    verify_source: impl FnOnce(&Doc, &Doc) -> Result<()>,
) -> Result<Install> {
    let deployment = crate::db::resolve(conn, &app.spec["deployment_ref"])?;
    require(
        deployment.kind == "Deployment"
            && deployment.spec["application_id"] == app.id
            && deployment.spec["release_ref"] == app.spec["release_ref"]
            && deployment.spec["volume_id"] == app.spec["volume_id"]
            && deployment.spec["data_incarnation"] == app.spec["data_incarnation"],
        "PreconditionFailed",
        "invalid deployment selection",
    )?;
    let release = crate::db::resolve(conn, &deployment.spec["release_ref"])?;
    let spec = crate::db::resolve(conn, &release.body["release_spec_ref"])?;
    let image = crate::db::resolve(conn, &release.body["artifact_ref"])?;
    require(
        release.kind == "ApplicationRelease"
            && release.body["application_id"] == app.id
            && spec.kind == "ApplicationReleaseSpec"
            && image.kind == "OCIImage"
            && app.spec["image_id"] == image.body["config_digest"],
        "PreconditionFailed",
        "release references do not describe this deployment",
    )?;
    verify_source(&release, &spec)?;
    let access = release_volume_access(&spec, app.spec["volume_id"].is_string())?;
    let r = &spec.body["resources"];
    let count = |k: &str| {
        r[k].as_str()
            .and_then(|s| s.parse::<u64>().ok())
            .ok_or_else(|| err("InvalidArgument", "invalid release resource limit"))
    };
    let run_max_bytes = r
        .get("run_max_bytes")
        .map(|_| count("run_max_bytes"))
        .transpose()?;
    let launch = decode(&json!({
        "name": app.spec["name"],
        "release_version": release.body["release_version"],
        "image_id": image.body["config_digest"],
        "argv": spec.body["execution"]["argv"],
        "environment": deployment.spec["environment"],
        "license_expression": spec.body["provenance"]["license_expression"],
        "cpu_millicores": count("cpu_millicores")?,
        "memory_max_bytes": count("memory_max_bytes")?,
        "pids_max": count("pids_max")?,
        "ephemeral_max_bytes": count("ephemeral_max_bytes")?,
        "run_max_bytes": run_max_bytes,
        "volume_access": access,
        "health_check": health::release(conn, &release, &spec, &image)?
    }))?;
    validate(&launch)?;
    Ok(launch)
}

fn release_volume_access(spec: &Doc, has_volume: bool) -> Result<VolumeAccess> {
    let bindings = spec.body["permission_requests"]["volume_bindings"]
        .as_array()
        .map(Vec::as_slice);
    match (has_volume, bindings) {
        (false, Some([])) => Ok(VolumeAccess::ReadWrite),
        (true, Some([binding]))
            if binding["manifest_volume_name"] == "data" && binding["mount_path"] == "/data" =>
        {
            decode(&binding["requested_access"]).map_err(|_| {
                err(
                    "RecoveryRequired",
                    "selected release has invalid volume access",
                )
            })
        }
        _ => Err(err(
            "RecoveryRequired",
            "selected release does not describe its application volume",
        )),
    }
}

pub(super) fn selected_volume_access(
    conn: &rusqlite::Connection,
    app: &Doc,
) -> Result<VolumeAccess> {
    let release = crate::db::resolve(conn, &app.spec["release_ref"])?;
    let spec = crate::db::resolve(conn, &release.body["release_spec_ref"])?;
    require(
        release.kind == "ApplicationRelease"
            && release.body["application_id"] == app.id
            && spec.kind == "ApplicationReleaseSpec",
        "RecoveryRequired",
        "application volume access has no matching release",
    )?;
    release_volume_access(&spec, app.spec["volume_id"].is_string())
}

pub(crate) fn check_selected_publisher(db: &Db<'_>, app: &Doc) -> Result<()> {
    let release = db.resolve(&app.spec["release_ref"])?;
    let spec = db.resolve(&release.body["release_spec_ref"])?;
    artifact_install::check_release_source(db, &release)?;
    publisher::check_launch(db, &release, &spec)
}

pub(crate) fn check_release_selection(db: &Db<'_>, app: &Doc, reference: &Value) -> Result<()> {
    let release = release_retirement::associated(db, app, reference)?;
    release_retirement::available(db, &release)?;
    artifact_install::check_release_source(db, &release)?;
    let spec = db.resolve(&release.body["release_spec_ref"])?;
    publisher::check_launch(db, &release, &spec)?;
    release_volume_access(&spec, app.spec["volume_id"].is_string())?;
    require(
        app.body["lifecycle"] == "Stopped",
        "PreconditionFailed",
        "release selection requires a stopped application and its own immutable release",
    )
}

fn stage_precondition(app: &Doc, release: &Install) -> Result<()> {
    require(
        !release.volume_access().read_only() || app.spec["volume_id"].is_string(),
        "InvalidArgument",
        "read-only release access requires a bound application volume",
    )?;
    require(
        app.body["lifecycle"] != "Uninstalled" && app.spec["name"] == release.name,
        "PreconditionFailed",
        "staged release must belong to an installed application with the same name",
    )
}

pub fn preflight(db: &Db<'_>, w: &Work) -> Result<()> {
    match w.action {
        Action::Stage { ref release, .. } => stage_precondition(&w.target, release)?,
        Action::Select {
            ref release_ref, ..
        } => check_release_selection(db, &w.target, release_ref)?,
        Action::Start(_) | Action::Uninstall(_) => require(
            w.target.body["lifecycle"] == "Stopped",
            "PreconditionFailed",
            "application must be stopped",
        )?,
        Action::Stop(_)
        | Action::ContinueOciStop(_)
        | Action::RestartApp(_)
        | Action::InspectOciInstance(_) => require(
            w.target.body["lifecycle"] == "Running",
            "PreconditionFailed",
            "application has no active deployment",
        )?,
        Action::Refresh(_) | Action::Logs(_) | Action::Health(_) => require(
            w.target.body["lifecycle"] != "Uninstalled",
            "PreconditionFailed",
            "application uninstalled",
        )?,
        _ => {}
    }
    if matches!(
        w.action,
        Action::Start(_) | Action::RestartApp(_) | Action::InspectOciInstance(_)
    ) && let Some(v) = &w.volume
    {
        require(
            w.target.spec["data_incarnation"] == v.body["data_incarnation"],
            "PreconditionFailed",
            "volume incarnation changed",
        )?;
    }
    if matches!(w.action, Action::Logs(_)) && w.target.body["lifecycle"] == "Running" {
        log_tail::check_live(db, &w.target)?;
    }
    Ok(())
}
struct Engine<'a>(&'a Config);

pub(crate) const RUNTIME_OBSERVATION_TOOL: &str = "node.oci_runtime";
pub(crate) const RUNTIME_OBSERVATION_FORMAT: u32 =
    crate::cluster::COMPATIBILITY_EVIDENCE_FORMAT + 1;

pub(crate) fn observe_runtime(config: &Config) -> Result<Value> {
    let boot = crate::linux_clock::boot_id()?;
    let mut report = if rustix::process::geteuid().is_root() {
        json!({"status":"Unsupported", "reason":"NonRootCoreRequired"})
    } else {
        match Engine(config).check_engine() {
            Ok(engine) => json!({
                "status":"Available", "cgroup_version":if engine.unified_cgroups { 2 } else { 1 },
                "seccomp_profile":"Builtin",
            }),
            Err(error) if error.0.code == "UnsupportedCapability" => {
                json!({"status":"Unsupported", "reason":"RequiredEngineControlsUnavailable"})
            }
            Err(_) => json!({"status":"Unavailable", "reason":"EngineInformationUnavailable"}),
        }
    };
    report["driver"] = json!("Docker");
    report["boot_id"] = json!(boot);
    report["observed_at"] = json!(now());
    Ok(report)
}

struct EngineProfile {
    id: String,
    unified_cgroups: bool,
}

pub(crate) fn confirms_runtime_limits(limits: &Value) -> bool {
    match limits["source"].as_str() {
        Some("LinuxCgroupV2") => {
            let isolation = &limits["process_isolation"];
            isolation["seccomp_mode"] == 2
                && isolation["no_new_privileges"] == true
                && isolation["capability_sets_empty"] == true
        }
        Some("DockerCgroupV1") => true,
        _ => false,
    }
}

impl EngineProfile {
    fn observe_controls(
        &self,
        cid: &str,
        state: &Value,
        release: &Install,
        include_usage: bool,
    ) -> Result<(Value, Option<Value>)> {
        if self.unified_cgroups {
            cgroup::observe(cid, state, release, include_usage)
        } else {
            require(
                !include_usage,
                "UnsupportedCapability",
                "OCI resource usage requires a local cgroup v2 engine",
            )?;
            Ok((json!({"source": "DockerCgroupV1"}), None))
        }
    }
}
impl Engine<'_> {
    fn observe_mount(
        &self,
        work: &Work,
        engine: &EngineProfile,
        container: &str,
        start_op: &str,
        state: &Value,
        report: &mut Value,
    ) -> Result<()> {
        if !work.mount_observation_required {
            return Ok(());
        }
        require(
            engine.unified_cgroups,
            "UnsupportedCapability",
            "effective OCI mount observation requires a local cgroup v2 engine",
        )?;
        let volume = work.volume.as_ref().ok_or_else(|| {
            err(
                "RecoveryRequired",
                "effective OCI mount has no approved volume",
            )
        })?;
        let access = work
            .launch
            .as_ref()
            .ok_or_else(|| {
                err(
                    "RecoveryRequired",
                    "effective OCI mount has no approved release",
                )
            })?
            .volume_access();
        let proof =
            mount_observation::observe(volume, access, &engine.id, container, state, || {
                let latest = self.managed(work, container, start_op)?;
                require(
                    self.identity()? == engine.id,
                    "PreconditionFailed",
                    "OCI engine changed during effective mount observation",
                )?;
                Ok(latest["State"].clone())
            })?;
        report[mount_observation::FIELD] = proof;
        require(
            mount_observation::matches(volume, report, access),
            "PreconditionFailed",
            "effective OCI mount disagrees with the observed process",
        )
    }
    fn command_line(&self, args: &[String]) -> Command {
        let mut cmd = Command::new("/usr/bin/docker");
        cmd.env_clear()
            .env("PATH", "/usr/bin:/bin")
            .arg("--host")
            .arg(format!("unix://{}", self.0.docker_socket.display()))
            .args(args);
        cmd
    }
    fn command(&self, args: &[String], effect: bool) -> Result<crate::command::Output> {
        crate::command::capture(self.command_line(args), effect, "Docker", 20)
    }
    fn inspect(&self, kind: &str, id: &str) -> Result<Value> {
        let args = [kind, "inspect", "--format", "{{json .}}", id].map(String::from);
        let out = self.command(&args, false)?;
        require(
            !out.truncated,
            "QuotaExceeded",
            "OCI metadata exceeds limit",
        )?;
        serde_json::from_slice(&out.stdout)
            .map_err(|_| err("DependencyUnavailable", "unreadable OCI metadata"))
    }
    fn image(&self, image: &str) -> Result<Value> {
        self.inspect_image(image, None)
    }
    fn inspect_image(&self, image: &str, probe: Option<&health::Probe>) -> Result<Value> {
        let v = self.inspect("image", image)?;
        require(
            v["Id"] == image
                && v["Os"] == "linux"
                && v["Config"]["Volumes"]
                    .as_object()
                    .is_none_or(|o| o.is_empty()),
            "UnsupportedCapability",
            "expected local Linux image without implicit volumes",
        )?;
        let mut inspection = json!({
            "config_digest": image,
            "os": v["Os"],
            "architecture": v["Architecture"],
            "created": v["Created"],
            "layers": v["RootFS"]["Layers"],
            "inspected_at": now()
        });
        if let Some(probe) = probe {
            probe.require_image(&v)?;
            inspection["health_check"] = json!(probe);
        }
        Ok(inspection)
    }
    fn check_engine(&self) -> Result<EngineProfile> {
        require(
            self.0
                .docker_socket
                .metadata()
                .is_ok_and(|metadata| metadata.file_type().is_socket()),
            "DependencyUnavailable",
            "local OCI engine socket unavailable",
        )?;
        let out = self.command(&["info", "--format", "{{json .}}"].map(String::from), false)?;
        require(
            !out.truncated,
            "DependencyUnavailable",
            "OCI engine information exceeds the observation limit",
        )?;
        let v: Value = serde_json::from_slice(&out.stdout)
            .map_err(|_| err("DependencyUnavailable", "cannot inspect engine limits"))?;
        let engine = v["ID"]
            .as_str()
            .filter(|id| (16..=128).contains(&id.len()))
            .ok_or_else(|| err("DependencyUnavailable", "engine identity unavailable"))?;
        require(
            v["OSType"] == "linux"
                && v["MemoryLimit"] == true
                && v["SwapLimit"] == true
                && v["CpuCfsQuota"] == true
                && v["PidsLimit"] == true,
            "UnsupportedCapability",
            "OCI runtime requires a Linux engine with CPU, memory, swap, and PID controls",
        )?;
        require(
            v["SecurityOptions"].as_array().is_some_and(|options| {
                options
                    .iter()
                    .filter_map(Value::as_str)
                    .filter(|option| {
                        *option == "name=seccomp" || option.starts_with("name=seccomp,")
                    })
                    .eq(["name=seccomp,profile=builtin"])
            }),
            "UnsupportedCapability",
            "OCI runtime requires the built-in Docker seccomp profile",
        )?;
        let unified_cgroups = match v["CgroupVersion"].as_str() {
            Some("1") => false,
            Some("2") => {
                cgroup::root()?;
                true
            }
            _ => {
                return Err(err(
                    "UnsupportedCapability",
                    "engine cgroup version unavailable",
                ));
            }
        };
        Ok(EngineProfile {
            id: engine.into(),
            unified_cgroups,
        })
    }
    fn identity(&self) -> Result<String> {
        let out = self.command(&["info", "--format", "{{.ID}}"].map(String::from), false)?;
        let value = std::str::from_utf8(&out.stdout)
            .ok()
            .map(str::trim)
            .filter(|id| !out.truncated && (16..=128).contains(&id.len()))
            .ok_or_else(|| err("DependencyUnavailable", "engine identity unavailable"))?;
        Ok(value.into())
    }
    /// Only successful full listings from the same engine can prove removal.
    fn removed(&self, w: &Work, cid: &str) -> Result<bool> {
        let Some(engine) = w.target.body["engine_id"].as_str() else {
            return Ok(false);
        };
        self.absent(w, cid, engine)
    }
    fn absent(&self, w: &Work, cid: &str, engine: &str) -> Result<bool> {
        self.application_absent(&w.target.id, Some(cid), engine)
    }
    fn application_absent(&self, app: &str, cid: Option<&str>, engine: &str) -> Result<bool> {
        require(
            self.identity()? == engine,
            "PreconditionFailed",
            "OCI engine identity changed",
        )?;
        for filter in [
            cid.map(|cid| format!("id={cid}")),
            Some(format!("label=io.psios.application={app}")),
        ]
        .into_iter()
        .flatten()
        {
            let args = [
                "container",
                "ls",
                "--all",
                "--no-trunc",
                "--format",
                "{{.ID}}",
                "--filter",
                &filter,
            ]
            .map(String::from);
            let listing = self.command(&args, false)?;
            if listing.truncated || !listing.stdout.iter().all(u8::is_ascii_whitespace) {
                return Ok(false);
            }
        }
        require(
            self.identity()? == engine,
            "PreconditionFailed",
            "OCI engine changed during observation",
        )?;
        Ok(true)
    }
    fn discard_unstarted(&self, w: &Work, cid: &str, engine: &str, attempt: &str) -> Result<bool> {
        if self.identity()? != engine {
            return Ok(false);
        }
        let created = self.managed(w, cid, &w.op.id)?;
        let state = &created["State"];
        // This compensation is local to the worker that received Docker's full
        // create ID and has not sent Start. A stopped invocation is insufficient.
        if created["Name"] != format!("/psios-{}", w.target.id)
            || created["Config"]["Labels"]["io.psios.create-attempt"] != attempt
            || state["Status"] != "created"
            || state["Running"] != false
            || state["Paused"] != false
            || state["Restarting"] != false
            || state["Dead"] != false
            || state["Pid"] != 0
            || state["StartedAt"] != "0001-01-01T00:00:00Z"
            || created["RestartCount"] != 0
            || self.identity()? != engine
        {
            return Ok(false);
        }
        self.command(&["container", "rm", cid].map(String::from), true)?;
        self.absent(w, cid, engine)
    }
    fn managed(&self, w: &Work, id: &str, start_op: &str) -> Result<Value> {
        self.managed_application(&w.target, id, start_op)
    }
    fn managed_application(&self, application: &Doc, id: &str, start_op: &str) -> Result<Value> {
        if let Some(engine) = application.body["engine_id"].as_str() {
            require(
                self.identity()? == engine,
                "PreconditionFailed",
                "instance belongs to a different engine",
            )?;
        }
        let v = self.inspect("container", id)?;
        require(
            v["Id"] == id
                && v["Config"]["Labels"]["io.psios.application"] == application.id
                && v["Image"] == application.spec["image_id"]
                && v["Config"]["Labels"]["io.psios.operation"] == start_op,
            "PreconditionFailed",
            "container identity mismatch",
        )?;
        Ok(v)
    }
}
// The checkpoint is an immutable authority resource. A container name or label
// found after a crash cannot substitute for the ID returned by the original engine.
pub fn pending_start(db: &Db<'_>, app: &Doc) -> Result<Option<Doc>> {
    let operation: Option<String> =
        db.c.query_row(
            "SELECT h.holder FROM holds h JOIN current o ON o.id=h.holder
         JOIN current t ON t.id=o.spec->>'task_id'
         WHERE h.volume=?1 AND t.spec->>'task_type'='application.start'",
            [&app.id],
            |r| r.get(0),
        )
        .optional()?;
    let Some(op) = operation else { return Ok(None) };
    let checkpoint = db.find(&format!("oci-start-{op}"))?.ok_or_else(|| {
        err(
            "PreconditionFailed",
            "start has no verified container checkpoint",
        )
    })?;
    require(
        checkpoint.kind == "OCIStartCheckpoint"
            && checkpoint.body["application_ref"] == app.reference()
            && checkpoint.body["start_operation_id"] == op,
        "RecoveryRequired",
        "OCI checkpoint no longer matches the application",
    )?;
    Ok(Some(checkpoint))
}

pub fn start(
    w: &Work,
    mut checkpoint: impl FnMut(host::Checkpoint<'_>) -> Result<()>,
) -> Result<Value> {
    let e = Engine(&w.cfg);
    let s = w
        .launch
        .as_ref()
        .ok_or_else(|| err("PreconditionFailed", "missing validated release"))?;
    e.inspect_image(&s.image_id, s.health_check.as_ref())?;
    let engine = e.check_engine()?;
    require(
        !w.mount_observation_required || engine.unified_cgroups,
        "UnsupportedCapability",
        "effective OCI mount observation requires a local cgroup v2 engine",
    )?;
    let uid = rustix::process::geteuid().as_raw();
    let gid = rustix::process::getegid().as_raw();
    require(
        uid != 0,
        "UnsupportedCapability",
        "OCI profile requires non-root service identity",
    )?;
    let user = format!("{uid}:{gid}");
    let cname = format!("psios-{}", w.target.id);
    let attempt = create_recovery::new_attempt()?;
    let mut args = [
        "create",
        "--pull=never",
        "--read-only",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--restart=no",
        "--ipc=none",
        "--log-driver=local",
        "--log-opt=max-size=1m",
        "--log-opt=max-file=1",
        "--log-opt=compress=false",
        "--stop-signal=SIGTERM",
        "--workdir=/",
        "--name",
        &cname,
        "--user",
        &user,
    ]
    .map(String::from)
    .to_vec();
    if s.health_check.is_none() {
        args.push("--no-healthcheck".into());
    }
    args.extend([
        format!("--label=io.psios.application={}", w.target.id),
        format!("--label=io.psios.operation={}", w.op.id),
        format!("--label=io.psios.create-attempt={attempt}"),
        format!("--pids-limit={}", s.pids_max),
        format!("--memory={}", s.memory_max_bytes),
        format!("--memory-swap={}", s.memory_max_bytes),
        format!(
            "--cpus={}.{:03}",
            s.cpu_millicores / 1000,
            s.cpu_millicores % 1000
        ),
    ]);
    args.extend(
        tmpfs_mounts(s)
            .into_iter()
            .map(|(path, options)| format!("--tmpfs={path}:{options}")),
    );
    if let Some(data) = &w.data {
        let path = data
            .to_str()
            .ok_or_else(|| err("UnsupportedCapability", "non-UTF8 volume root"))?;
        require(
            !path.contains([',', '"', '\n']),
            "UnsupportedCapability",
            "volume path unsupported by OCI adapter",
        )?;
        let access = if s.volume_access().read_only() {
            ",readonly"
        } else {
            ""
        };
        args.push(format!("--mount=type=bind,src={path},dst=/data,bind-propagation=rprivate,bind-recursive=disabled{access}"));
    }
    for (k, v) in &s.environment {
        args.push(format!("--env={k}={v}"))
    }
    args.extend([format!("--entrypoint={}", s.argv[0]), s.image_id.clone()]);
    args.extend(s.argv[1..].iter().cloned());
    checkpoint(host::Checkpoint::OciCreateIssued {
        engine: &engine.id,
        attempt: &attempt,
        boot: &restart::boot_id()?,
    })?;
    let created = e.command(&args, true)?;
    let cid = String::from_utf8_lossy(&created.stdout).trim().to_owned();
    require(
        !created.truncated && cid.len() == 64 && cid.bytes().all(|b| b.is_ascii_hexdigit()),
        "OutcomeUnknown",
        "invalid OCI create receipt",
    )?;
    require(
        e.identity().is_ok_and(|actual| actual == engine.id),
        "OutcomeUnknown",
        "engine changed before the create acknowledgement",
    )?;
    checkpoint(host::Checkpoint::OciCreateAcknowledged(&cid)).map_err(|_| {
        err(
            "OutcomeUnknown",
            "create acknowledgement could not be committed",
        )
    })?;
    let v = e.managed(w, &cid, &w.op.id).map_err(|_| {
        err(
            "OutcomeUnknown",
            "created instance identity requires reconciliation",
        )
    })?;
    require(
        v["Config"]["Labels"]["io.psios.create-attempt"] == attempt,
        "OutcomeUnknown",
        "created OCI attempt identity differs from the checkpoint",
    )?;
    let verified = verify_isolation(w, &v, s, &user).and_then(|()| {
        let current = e.check_engine()?;
        require(
            current.id == engine.id && current.unified_cgroups == engine.unified_cgroups,
            "PreconditionFailed",
            "OCI engine or cgroup profile changed after container creation",
        )
    });
    if let Err(error) = verified {
        if matches!(
            error.0.code.as_str(),
            "PreconditionFailed" | "UnsupportedCapability"
        ) && e
            .discard_unstarted(w, &cid, &engine.id, &attempt)
            .unwrap_or(false)
        {
            return Err(error);
        }
        return Err(err("OutcomeUnknown", error.0.message));
    }
    if let Err(denial) = checkpoint(host::Checkpoint::OciStart {
        engine: &engine.id,
        container: &cid,
    }) {
        if matches!(
            denial.0.code.as_str(),
            "PermissionDenied" | "RecoveryRequired" | "ResultEvicted"
        ) && e
            .discard_unstarted(w, &cid, &engine.id, &attempt)
            .unwrap_or(false)
        {
            return Err(denial);
        }
        return Err(err(
            "OutcomeUnknown",
            "created container could not be authorized and checkpointed before start",
        ));
    }
    e.command(&["start".into(), cid.clone()], true)
        .map_err(|_| err("OutcomeUnknown", "created instance start unconfirmed"))?;
    let observed = e
        .managed(w, &cid, &w.op.id)
        .map_err(|_| err("OutcomeUnknown", "start receipt requires reconciliation"))?;
    verify_isolation(w, &observed, s, &user)
        .map_err(|error| err("OutcomeUnknown", error.0.message))?;
    let state = &observed["State"];
    let running = state["Running"]
        .as_bool()
        .ok_or_else(|| err("OutcomeUnknown", "running state unavailable"))?;
    let limits = if running {
        engine
            .observe_controls(&cid, state, s, false)
            .map_err(|e| err("OutcomeUnknown", e.0.message))?
            .0
    } else {
        Value::Null
    };
    require(
        e.identity().is_ok_and(|id| id == engine.id),
        "OutcomeUnknown",
        "engine changed before the start receipt",
    )?;
    let mut report = json!({
        "container_id": cid,
        "engine_id":engine.id,
        "process_running": running,
        "effective_limits": limits,
        "observed_at": now()
    });
    e.observe_mount(w, &engine, &cid, &w.op.id, state, &mut report)
        .map_err(|error| err("OutcomeUnknown", error.0.message))?;
    health::status(&mut report, s.health_check.as_ref(), state);
    Ok(report)
}
fn tmpfs_options(bytes: u64) -> String {
    format!("rw,noexec,nosuid,nodev,size={bytes}")
}

fn tmpfs_mounts(install: &Install) -> BTreeMap<&'static str, String> {
    let mut mounts = BTreeMap::from([("/tmp", tmpfs_options(install.ephemeral_max_bytes))]);
    if let Some(limit) = install.run_max_bytes {
        let uid = rustix::process::geteuid().as_raw();
        let gid = rustix::process::getegid().as_raw();
        let options = tmpfs_options(limit);
        mounts.insert("/run", format!("{options},mode=0700,uid={uid},gid={gid}"));
    }
    mounts
}

fn no_entries(value: &Value) -> bool {
    value.is_null() || value.as_array().is_some_and(Vec::is_empty)
}

fn approved_mounts(data: Option<&std::path::Path>, v: &Value, access: VolumeAccess) -> bool {
    let h = &v["HostConfig"];
    let mounts = &v["Mounts"];
    let declarations = &h["Mounts"];
    let Some(data) = data else {
        return no_entries(mounts) && no_entries(declarations);
    };
    let Some(source) = data.to_str() else {
        return false;
    };
    match (
        mounts.as_array().map(Vec::as_slice),
        declarations.as_array().map(Vec::as_slice),
    ) {
        (Some([mounted]), Some([declared])) => {
            mounted["Type"] == "bind"
                && mounted["Destination"] == "/data"
                && mounted["Source"] == source
                && mounted["RW"] == !access.read_only()
                && mounted["Propagation"] == "rprivate"
                && declared["Type"] == "bind"
                && declared["Target"] == "/data"
                && declared["Source"] == source
                && (declared["ReadOnly"] == access.read_only()
                    || (!access.read_only() && declared["ReadOnly"].is_null()))
                && declared["BindOptions"]["Propagation"] == "rprivate"
                && declared["BindOptions"]["NonRecursive"] == true
        }
        _ => false,
    }
}

fn verify_isolation(w: &Work, v: &Value, s: &Install, user: &str) -> Result<()> {
    verify_static_isolation(w.data.as_deref(), v, s, user)
}

fn verify_static_isolation(
    data: Option<&std::path::Path>,
    v: &Value,
    s: &Install,
    user: &str,
) -> Result<()> {
    let h = &v["HostConfig"];
    let no_extra_access = [
        "Binds",
        "VolumesFrom",
        "CapAdd",
        "GroupAdd",
        "Devices",
        "DeviceRequests",
        "DeviceCgroupRules",
    ]
    .into_iter()
    .all(|name| no_entries(&h[name]));
    let no_new_privileges = h["SecurityOpt"].as_array().is_some_and(|options| {
        matches!(options.as_slice(), [option]
            if matches!(option.as_str(), Some("no-new-privileges" | "no-new-privileges:true")))
    });
    require(
        approved_mounts(data, v, s.volume_access())
            && h["Tmpfs"] == json!(tmpfs_mounts(s))
            && v["Config"]["User"] == user
            && h["NetworkMode"] == "none"
            && h["IpcMode"] == "none"
            && matches!(h["PidMode"].as_str(), Some("" | "private"))
            && h["ReadonlyRootfs"] == true
            && h["Privileged"] == false
            && h["Memory"] == s.memory_max_bytes
            && h["MemorySwap"] == s.memory_max_bytes
            && h["PidsLimit"] == s.pids_max
            && h["NanoCpus"] == u64::from(s.cpu_millicores) * 1_000_000
            && no_extra_access
            && h["CapDrop"]
                .as_array()
                .is_some_and(|a| a.iter().any(|v| v == "ALL" || v == "CAP_ALL"))
            && no_new_privileges
            && h["RestartPolicy"]["Name"] == "no"
            && h["LogConfig"]["Type"] == "local"
            && h["LogConfig"]["Config"]["max-size"] == "1m"
            && h["LogConfig"]["Config"]["max-file"] == "1",
        "PreconditionFailed",
        "OCI instance configuration differs from the approved isolation profile",
    )?;
    health::verify_runtime(s.health_check.as_ref(), v)
}

fn observe_start(w: &Work, e: &Engine<'_>, checkpoint: &Doc) -> Result<Value> {
    let c = &checkpoint.body;
    let engine = e.check_engine()?;
    require(
        c["engine_id"] == engine.id,
        "PreconditionFailed",
        "OCI checkpoint belongs to a different engine",
    )?;
    let cid = c["container_id"]
        .as_str()
        .ok_or_else(|| err("RecoveryRequired", "checkpoint container ID missing"))?;
    let op = c["start_operation_id"]
        .as_str()
        .ok_or_else(|| err("RecoveryRequired", "checkpoint operation ID missing"))?;
    let v = e.managed(w, cid, op)?;
    let user = format!(
        "{}:{}",
        rustix::process::geteuid().as_raw(),
        rustix::process::getegid().as_raw()
    );
    let launch = w
        .launch
        .as_ref()
        .ok_or_else(|| err("RecoveryRequired", "checkpoint release unavailable"))?;
    verify_isolation(w, &v, launch, &user).map_err(|_| {
        err(
            "PreconditionFailed",
            "checkpointed runtime configuration differs from its release",
        )
    })?;
    let state = &v["State"];
    let running = state["Running"] == true && state["Status"] == "running";
    let limits = if running {
        engine
            .observe_controls(cid, state, launch, false)
            .map_err(|e| err("PreconditionFailed", e.0.message))?
            .0
    } else {
        Value::Null
    };
    require(
        e.identity()? == engine.id,
        "PreconditionFailed",
        "OCI engine changed during observation",
    )?;
    let mut report = json!({"container_id":cid, "engine_id":engine.id, "start_operation_id":op,
        "checkpoint_ref":checkpoint.reference(), "process_running":running,
        "runtime_state":state["Status"], "effective_limits":limits,"observed_at":now()});
    e.observe_mount(w, &engine, cid, op, state, &mut report)?;
    health::status(&mut report, launch.health_check.as_ref(), state);
    Ok(report)
}

pub fn perform(w: &Work) -> Result<Value> {
    let e = Engine(&w.cfg);
    match &w.action {
        Action::InspectOciInstance(_) => restart::observe(w),
        Action::Install(s) | Action::Stage { release: s, .. } => {
            e.inspect_image(&s.image_id, s.health_check.as_ref())
        }
        Action::InstallArtifact(_) | Action::StageArtifactRelease(_) => {
            let s = artifact_spec(w)?;
            e.inspect_image(&s.image_id, s.health_check.as_ref())
        }
        Action::Select { release_ref, .. } => Ok(json!({"release_ref":release_ref})),
        Action::RetireRelease(_) => Ok(json!({})),
        Action::Health(_) if w.start_checkpoint.is_some() => {
            observe_start(w, &e, w.start_checkpoint.as_ref().unwrap())
        }
        Action::Uninstall(_) => Ok(json!({"data_retained": true})),
        Action::Logs(_) => log_tail::capture(w, &e),
        Action::Refresh(_) | Action::Health(_) if w.target.body["lifecycle"] == "Stopped" => {
            Ok(json!({
                "process_running": false,
                "runtime_state": "Absent",
                "health": "Unknown",
                "readiness": "NotReady",
                "observed_at": now()
            }))
        }
        Action::Refresh(_) | Action::Health(_) => {
            let cid = w.target.body["container_id"]
                .as_str()
                .ok_or_else(|| err("RecoveryRequired", "instance ID missing"))?;
            let start_op = w.target.body["start_operation_id"]
                .as_str()
                .ok_or_else(|| err("RecoveryRequired", "instance operation ID missing"))?;
            let v = match e.managed(w, cid, start_op) {
                Ok(v) => v,
                Err(_) if e.removed(w, cid)? => {
                    return Ok(
                        json!({"container_id":cid,"engine_id":w.target.body["engine_id"],
                        "start_operation_id":w.target.body["start_operation_id"],"removal_confirmed":true,
                        "process_running":false,"runtime_state":"Absent","readiness":"NotReady","health":"Unknown",
                        "observed_at":now()}),
                    );
                }
                Err(e) => return Err(e),
            };
            require(
                e.identity()? == w.target.body["engine_id"],
                "PreconditionFailed",
                "OCI engine changed during health observation",
            )?;
            health::verify_runtime(w.oci_health_check.as_ref(), &v)?;
            let mut observation = stop::health(&w.target.body, &v);
            health::status(&mut observation, w.oci_health_check.as_ref(), &v["State"]);
            Ok(observation)
        }
        _ => Err(err("UnsupportedCapability", "unknown OCI operation")),
    }
}
fn record_release(
    db: &Db<'_>,
    work: &Work,
    app: &str,
    has_volume: bool,
    s: &Install,
    r: &Value,
) -> Result<Doc> {
    require(
        has_volume || !s.volume_access().read_only(),
        "InvalidArgument",
        "read-only release access requires a bound application volume",
    )?;
    let owner = if work.target.kind == "Application" {
        &work.target.owner
    } else {
        &work.task.owner
    };
    let release = id("release");
    let specid = id("release-spec");
    let profile = db.get("oci-local")?.reference();
    let archive = artifact_install::work_archive(db, work)?;
    let mut image = json!({"config_digest": s.image_id, "inspection": r, "source": "local-engine",
        "health_admission":health::record(db,work,s)?});
    if let Some(archive) = &archive {
        archive.check_image(r)?;
        image["image_archive_ref"] = archive.artifact.reference();
        image["image_capture_ref"] = archive.proof.reference();
    }
    let image = db.record("OCIImage", owner, image)?;
    let mut sources = vec![image.reference()];
    let (publisher, source_trust, admission) =
        match artifact_install::publisher_verification(db, work)? {
            Some(signer) => {
                sources.push(signer.artifact_ref);
                (
                    signer.publisher_ref,
                    "PublisherVerified",
                    signer.evidence_ref,
                )
            }
            None => (
                db.get(owner)?.reference(),
                "UserSuppliedUnverified",
                db.record(
                    "AdmissionRecord",
                    owner,
                    json!({"operation":work.op.id,
                "source_trust":"UserSuppliedUnverified","scope":"local-image-id"}),
                )?
                .reference(),
            ),
        };
    if let Some(archive) = archive {
        sources.push(archive.artifact.reference());
        sources.push(archive.proof.reference());
    }
    let license=db.record("LicenseMaterial",owner,json!({"declared_by": owner, "expression": s.license_expression, "verification": "Unverified"}))?.reference();
    let build = db
        .record(
            "BuildRecord",
            owner,
            json!({
                "source": "local OCI image metadata",
                "config_digest": s.image_id,
                "created": r["created"],
                "upstream_build_attestation": "Unavailable",
                "arch": r["architecture"]
            }),
        )?
        .reference();
    let sbom = db
        .record(
            "ComponentInventory",
            owner,
            json!({
                "scope": "OCI image and content layers",
                "image_config": s.image_id,
                "layers": r["layers"],
                "package_inventory": "Unavailable"
            }),
        )?
        .reference();
    let bindings = if has_volume {
        json!([{"manifest_volume_name":"data","mount_path":"/data","requested_access":s.volume_access()}])
    } else {
        json!([])
    };
    let mut spec = json!({
        "schema_version": VERSION,
        "release_spec_id": specid,
        "execution": {"argv": s.argv, "working_directory": "/", "environment": s.environment},
        "lifecycle": {
            "stop_signal": "SIGTERM",
            "stop_grace_seconds": "5",
            "start_deadline_seconds": "20",
            "restart_policy": "Never",
            "max_restarts": "0"
        },
        "identity": {
            "execution_identity_profile_ref": db.get("oci-user")?.reference(),
            "namespace_mapping_profile_ref": db.get("oci-namespaces")?.reference()
        },
        "permission_requests": {
            "capability_refs": [],
            "secret_refs": [],
            "device_profile_refs": [],
            "volume_bindings": bindings
        },
        "resources": {
            "cpu_millicores": s.cpu_millicores.to_string(),
            "memory_max_bytes": s.memory_max_bytes.to_string(),
            "pids_max": s.pids_max.to_string(),
            "ephemeral_max_bytes": s.ephemeral_max_bytes.to_string(),
            "io_profile_ref": db.get("oci-io")?.reference()
        },
        "provenance": {
            "source_refs": sources,
            "license_expression": s.license_expression,
            "license_material_ref": license,
            "source_trust": source_trust,
            "trust_evidence_or_admission_policy_ref": admission,
            "build_record_ref": build,
            "sbom_ref": sbom
        },
        "dependency_release_refs": [],
        "backup_scope_ref": db.get("local-backup")?.reference()
    });
    if let Some(limit) = s.run_max_bytes {
        spec["resources"]["run_max_bytes"] = json!(limit.to_string());
    }
    let spec = db.create("ApplicationReleaseSpec", &specid, owner, json!({}), spec)?;
    let health_check_ref = health::pin(db, &spec, &image, s.health_check.as_ref())?;
    let volumes = if has_volume {
        json!([{"name":"data","minimum_bytes":"1","access_mode":"single_node_rw","schema_ref":db.get("local-files")?.reference()}])
    } else {
        json!([])
    };
    let manifest = json!({
        "schema_version": VERSION,
        "application_id": app,
        "release_id": release,
        "release_version": s.release_version,
        "artifact_ref": image.reference(),
        "publisher_identity_ref": publisher,
        "runtime_profile_ref": profile,
        "release_spec_ref": spec.reference(),
        "package_format": "OCI",
        "required_capability_refs": [],
        "volume_requirements": volumes,
        "network_policy_ref": db.get("oci-network")?.reference(),
        "health_check_ref": health_check_ref,
        "migration_plan_ref": db.get("local-migration")?.reference(),
        "rollback_policy_ref": db.get("local-rollback")?.reference(),
        "compatibility_claims": [{"capability":"Recognized","result":"Passed","profile_ref":profile,"evidence_refs":[image.reference()],"limitations":["Local image inspection only"]}]
    });
    db.create("ApplicationRelease", &release, owner, json!({}), manifest)
}
fn install(db: &Db<'_>, w: &Work, s: &Install, r: &Value) -> Result<Value> {
    let owner = &w.task.owner;
    let app = format!("app-{}", w.op.id);
    let release = record_release(db, w, &app, w.volume.is_some(), s, r)?;
    let deploy_spec = json!({
        "application_id": app,
        "release_ref": release.reference(),
        "environment": s.environment,
        "volume_id": w.volume.as_ref().map(|v|&v.id),
        "data_incarnation": w.volume.as_ref().map(|v|&v.body["data_incarnation"])
    });
    let deploy = db.create(
        "Deployment",
        &id("deployment"),
        owner,
        deploy_spec.clone(),
        json!({"lifecycle": "Prepared", "desired_state": "Stopped"}),
    )?;
    let spec = json!({
        "name": s.name,
        "release_ref": release.reference(),
        "image_id": s.image_id,
        "deployment_ref": deploy.reference(),
        "volume_id": deploy_spec["volume_id"],
        "data_incarnation": deploy_spec["data_incarnation"]
    });
    let application = db.create(
        "Application",
        &app,
        owner,
        spec,
        json!({
            "lifecycle": "Stopped",
            "desired_state": "Stopped",
            "runtime_state": "Absent",
            "health": "Unknown",
            "readiness": "NotReady",
            "observed_at": now()
        }),
    )?;
    Ok(
        artifact_install::retain(db, w, &application, &release, Some(&deploy))?
            .unwrap_or_else(|| application.reference()),
    )
}
fn attachment(db: &Db<'_>, app: &Doc, op_id: &str, v: &Doc, start: bool) -> Result<Value> {
    let mut b = v.body.clone();
    if start {
        let aid = id("attachment");
        let access = selected_volume_access(db.c, app)?;
        let body = json!({
            "schema_version": VERSION,
            "attachment_id": aid,
            "volume_id": v.id,
            "data_incarnation": v.body["data_incarnation"],
            "node_id": db.meta("authority")?,
            "workload_id": app.id,
            "requested_access": access,
            "effective_access": access,
            "lifecycle": "Attached"
        });
        let a = db.create("VolumeAttachment", &aid, &app.owner, json!({}), body)?;
        b["attachment_refs"] = json!([a.reference()]);
        require(
            db.c.execute(
                "UPDATE holds SET holder=?1 WHERE volume=?2 AND holder=?3",
                params![app.id, v.id, op_id],
            )? == 1,
            "RecoveryRequired",
            "volume hold lost",
        )?;
    } else {
        let a = db.resolve(&b["attachment_refs"][0])?;
        require(
            a.body["workload_id"] == app.id
                && a.body["data_incarnation"] == v.body["data_incarnation"],
            "RecoveryRequired",
            "volume attachment identity changed",
        )?;
        let mut ab = a.body.clone();
        ab["effective_access"] = json!("Blocked");
        ab["lifecycle"] = json!("Detached");
        db.status(&a, ab)?;
        b["attachment_refs"] = json!([]);
        require(
            db.c.execute(
                "DELETE FROM holds WHERE volume=?1 AND holder=?2",
                params![v.id, app.id],
            )? == 1,
            "RecoveryRequired",
            "application volume hold is absent",
        )?;
    }
    Ok(db.status(v, b)?.reference())
}
pub fn stopped(
    db: &Db<'_>,
    app: &Doc,
    op_id: &str,
    volume: Option<&Doc>,
    tail: Option<&Value>,
) -> Result<Value> {
    if let Some(tail) = tail {
        log_tail::retain(db, app, op_id, tail)?;
    }
    if let Some(volume) = volume {
        attachment(db, app, op_id, volume, false)?;
    }
    let deploy = db.resolve(&app.spec["deployment_ref"])?;
    let deploy = db.status(
        &deploy,
        json!({"lifecycle":"Active","desired_state":"Stopped"}),
    )?;
    let instance = db.resolve(&app.body["instance_ref"])?;
    db.status(
        &instance,
        json!({"lifecycle":"Absent","observed_at":now(),"stop_operation_id":op_id}),
    )?;
    let mut spec = app.spec.clone();
    spec["deployment_ref"] = deploy.reference();
    Ok(db.update(app,spec,json!({"lifecycle":"Stopped","desired_state":"Stopped","runtime_state":"Absent","last_stop_operation_id":op_id,
        "health":"Unknown","readiness":"NotReady","observed_at":now()}))?.reference())
}
fn artifact_spec(work: &Work) -> Result<&Install> {
    work.launch
        .as_ref()
        .ok_or_else(|| err("RecoveryRequired", "artifact release specification missing"))
}

fn stage(db: &Db<'_>, work: &Work, release: &Install, inspection: &Value) -> Result<Value> {
    let has_volume = work.target.spec["volume_id"].is_string();
    let mut release = release.clone();
    if has_volume && release.volume_access.is_none() {
        release.volume_access = Some(selected_volume_access(db.c, &work.target)?);
    }
    let staged = record_release(db, work, &work.target.id, has_volume, &release, inspection)?;
    Ok(
        artifact_install::retain(db, work, &work.target, &staged, None)?
            .unwrap_or_else(|| staged.reference()),
    )
}

pub fn apply(db: &Db<'_>, w: &Work, r: &Value) -> Result<Value> {
    match &w.action {
        Action::Install(s) => install(db, w, s, r),
        Action::InstallArtifact(_) => install(db, w, artifact_spec(w)?, r),
        Action::Stage { release, .. } => stage(db, w, release, r),
        Action::StageArtifactRelease(_) => stage(db, w, artifact_spec(w)?, r),
        Action::Select { release_ref, .. } => {
            let release = release_retirement::associated(db, &w.target, release_ref)?;
            let spec = db.resolve(&release.body["release_spec_ref"])?;
            let image = db.resolve(&release.body["artifact_ref"])?;
            select_deployment(
                db,
                &w.target,
                &release,
                &image.body["config_digest"],
                spec.body["execution"]["environment"].clone(),
            )
        }
        Action::RetireRelease(input) => release_retirement::retire(db, w, input),
        Action::Refresh(_) => {
            let mut b = w.target.body.clone();
            b["last_observation"] = r.clone();
            for field in ["runtime_state", "readiness", "health", "observed_at"] {
                b[field] = r[field].clone();
            }
            if let Some(reference) = w.target.body.get("instance_ref") {
                let instance = db.resolve(reference)?;
                let instance = db.status(
                    &instance,
                    json!({"lifecycle":r["runtime_state"],"observation":r}),
                )?;
                b["instance_ref"] = instance.reference();
            }
            Ok(db.status(&w.target, b)?.reference())
        }
        Action::Start(_) => started(db, &w.target, &w.op.id, w.volume.as_ref(), r, false),
        Action::RestartApp(_) => restart::settle(db, &w.op, &w.target, r),
        Action::Stop(_) => stopped(
            db,
            &w.target,
            &w.op.id,
            w.volume.as_ref(),
            r.get("retained_tail").filter(|tail| !tail.is_null()),
        ),
        Action::Uninstall(_) => {
            let deployment = db.resolve(&w.target.spec["deployment_ref"])?;
            let deployment = db.status(
                &deployment,
                json!({"lifecycle":"Removed","desired_state":"Removed"}),
            )?;
            let mut spec = w.target.spec.clone();
            spec["deployment_ref"] = deployment.reference();
            let retained_data: Vec<_> = spec["volume_id"]
                .as_str()
                .map(|volume_id| {
                    json!({"volume_id":volume_id,"data_incarnation":spec["data_incarnation"]})
                })
                .into_iter()
                .collect();
            let body = json!({"lifecycle":"Uninstalled","data_retained":true,"retained_data":retained_data,
                "desired_state":"Removed","runtime_state":"Absent","health":"Unknown","observed_at":now(),
                "readiness":"NotReady"});
            Ok(db.update(&w.target, spec, body)?.reference())
        }
        _ => Ok(r.clone()),
    }
}
pub fn started(
    db: &Db<'_>,
    app: &Doc,
    op_id: &str,
    volume: Option<&Doc>,
    r: &Value,
    recovered: bool,
) -> Result<Value> {
    if let Some(v) = volume {
        let access = selected_volume_access(db.c, app)?;
        let issued = db.find(&format!("oci-start-{op_id}"))?;
        require(
            !(access.read_only()
                || db.cfg.oci_effective_volume_observation
                || issued.as_ref().is_some_and(mount_observation::required))
                || mount_observation::matches(v, r, access),
            "OutcomeUnknown",
            "OCI start has no verified effective volume mount",
        )?;
        attachment(db, app, op_id, v, true)?;
    }
    let deployment = db.resolve(&app.spec["deployment_ref"])?;
    let deployment = db.status(
        &deployment,
        json!({"lifecycle":"Active","desired_state":"Running"}),
    )?;
    let running = r["process_running"] == true;
    let runtime = if running { "Running" } else { "Exited" };
    let mut instance_body = json!({"lifecycle": runtime, "observed_at": r["observed_at"]});
    if r.get(mount_observation::FIELD).is_some() {
        instance_body["observation"] = r.clone();
    }
    let instance = db.create(
        "RuntimeInstance", &id("instance"), &app.owner,
        json!({
            "application_id": app.id, "deployment_ref": deployment.reference(),
            "container_id": r["container_id"], "engine_id": r["engine_id"], "start_operation_id": op_id
        }),
        instance_body,
    )?;
    let mut spec = app.spec.clone();
    spec["deployment_ref"] = deployment.reference();
    let mut b = app.body.clone();
    b["lifecycle"] = json!("Running");
    b["desired_state"] = json!("Running");
    b["runtime_state"] = json!(runtime);
    let (health, readiness) = health::projection(r, recovered);
    b["health"] = json!(health);
    b["readiness"] = json!(readiness);
    b["observed_at"] = r["observed_at"].clone();
    b["start_operation_id"] = json!(op_id);
    b["engine_id"] = r["engine_id"].clone();
    b["container_id"] = r["container_id"].clone();
    b["instance_ref"] = instance.reference();
    b["last_observation"] = r.clone();
    Ok(db.update(app, spec, b)?.reference())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Configure {
    id: String,
    expected_resource_version: String,
    environment: BTreeMap<String, String>,
}
pub fn configure(db: &Db<'_>, actor: &str, p: &Value) -> Result<Value> {
    let p: Configure = decode(p)?;
    policy::can_target(db, actor, "application.install", &p.id)?;
    environment(&p.environment)?;
    let d = db.of(&p.id, "Application")?;
    policy::owned(actor, &d)?;
    d.cas(&p.expected_resource_version)?;
    require(
        d.body["lifecycle"] == "Stopped"
            && !db.c.query_row(
                "SELECT EXISTS(SELECT 1 FROM holds WHERE volume=?1)",
                [&d.id],
                |r| r.get::<_, bool>(0),
            )?,
        "Conflict",
        "configuration requires an idle stopped application",
    )?;
    let release = db.resolve(&d.spec["release_ref"])?;
    select_deployment(db, &d, &release, &d.spec["image_id"], json!(p.environment))
}
fn select_deployment(
    db: &Db<'_>,
    d: &Doc,
    release: &Doc,
    image: &Value,
    environment: Value,
) -> Result<Value> {
    release_retirement::available(db, release)?;
    let mut spec = d.spec.clone();
    let previous = db.resolve(&d.spec["deployment_ref"])?;
    db.status(
        &previous,
        json!({"lifecycle": "Superseded", "desired_state": "Stopped"}),
    )?;
    let mut config = previous.spec.clone();
    config.as_object_mut().unwrap().remove("restore_rebind");
    config["environment"] = environment;
    config["release_ref"] = release.reference();
    spec["release_ref"] = release.reference();
    spec["image_id"] = image.clone();
    let selected = db.create(
        "Deployment",
        &id("deployment"),
        &d.owner,
        config,
        json!({"lifecycle": "Prepared", "desired_state": "Stopped"}),
    )?;
    spec["deployment_ref"] = selected.reference();
    Ok(db.update(d, spec, d.body.clone())?.reference())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn install() -> Install {
        Install {
            image_id: format!("sha256:{}", "a".repeat(64)),
            argv: vec!["/probe".to_string()],
            name: "install-diagnostics".to_string(),
            release_version: "1.0.0".to_string(),
            license_expression: "0BSD".to_string(),
            environment: BTreeMap::new(),
            cpu_millicores: 200,
            memory_max_bytes: 32 * 1024 * 1024,
            pids_max: 8,
            ephemeral_max_bytes: 1024 * 1024,
            run_max_bytes: None,
            volume: None,
            volume_access: None,
            health_check: None,
        }
    }

    fn refusal(change: impl FnOnce(&mut Install)) -> String {
        let mut spec = install();
        change(&mut spec);
        let error = validate(&spec).expect_err("expected an install refusal");
        assert_eq!(error.0.code, "InvalidArgument");
        error.0.message
    }

    #[test]
    fn argv_refusals_name_entry_and_limit() {
        assert!(
            refusal(|spec| spec.argv.clear())
                .contains("OCI argv must contain between 1 and 64 entries")
        );
        assert!(
            refusal(|spec| {
                spec.argv = std::iter::once("/probe".to_string())
                    .chain((0..64).map(|i| format!("arg{i}")))
                    .collect()
            })
            .contains("OCI argv has 65 entries, over the 64-entry limit")
        );
        assert!(
            refusal(|spec| spec.argv = vec!["relative-command".to_string()])
                .contains("OCI argv[0] must be an absolute path, got \"relative-command\"")
        );
        assert!(
            refusal(|spec| spec.argv = vec!["/probe".to_string(), "x".repeat(4097)])
                .contains("OCI argv[1] is 4097 bytes, over the 4096-byte limit")
        );
        assert!(
            refusal(|spec| spec.argv = vec!["/probe".to_string(), "x\0y".to_string()])
                .contains("OCI argv[1] contains a NUL byte")
        );
        let oversized = "z".repeat(4097);
        let message = refusal(|spec| spec.argv = vec!["/probe".to_string(), oversized.clone()]);
        assert!(message.contains("OCI argv[1] is 4097 bytes, over the 4096-byte limit"));
        assert!(!message.contains(&"z".repeat(65)));
        let long = "x".repeat(4097);
        let message = refusal(|spec| spec.argv = vec![long.clone()]);
        assert!(message.contains("got a relative path of 4097 bytes"));
        assert!(!message.contains(&long));
        let edge = "q".repeat(65);
        let message = refusal(|spec| spec.argv = vec![edge.clone()]);
        assert!(message.contains("got a relative path of 65 bytes"));
        assert!(!message.contains(&edge));
    }

    #[test]
    fn environment_refusals_name_key_and_limit() {
        assert!(
            refusal(|spec| spec.environment = (0..33)
                .map(|i| (format!("K{i}"), "v".to_string()))
                .collect())
            .contains("OCI environment has 33 entries, over the 32-entry limit")
        );
        assert!(
            refusal(|spec| spec.environment = BTreeMap::from([(String::new(), "v".to_string())]))
                .contains("OCI environment key must not be empty")
        );
        assert!(
            refusal(|spec| spec.environment = BTreeMap::from([("K".repeat(128), "v".to_string())]))
                .contains("is 128 bytes, must be under 128 bytes")
        );
        assert!(
            refusal(
                |spec| spec.environment = BTreeMap::from([("K=V".to_string(), "v".to_string())])
            )
            .contains("must contain only ASCII letters, digits and underscore")
        );
        assert!(refusal(|spec| spec.environment =
            BTreeMap::from([("K".to_string(), "v".repeat(1025))]))
        .contains("OCI environment value for \"K\" is 1025 bytes, over the 1024-byte limit"));
        assert!(
            refusal(
                |spec| spec.environment = BTreeMap::from([("K".to_string(), "v\0".to_string())])
            )
            .contains("OCI environment value for \"K\" contains a NUL byte")
        );
    }

    #[test]
    fn boundary_values_are_accepted() {
        let mut spec = install();
        spec.argv = std::iter::once("/probe".to_string())
            .chain((0..62).map(|i| format!("arg{i}")))
            .chain(std::iter::once("x".repeat(4096)))
            .collect();
        spec.environment = (0..31)
            .map(|i| (format!("K{i}"), "v".to_string()))
            .collect();
        spec.environment.insert("K".repeat(127), "v".repeat(1024));
        validate(&spec).expect("boundary values are valid");
    }

    fn label_mut<'a>(spec: &'a mut Install, field: &str) -> &'a mut String {
        match field {
            "name" => &mut spec.name,
            "release_version" => &mut spec.release_version,
            "license_expression" => &mut spec.license_expression,
            _ => unreachable!(),
        }
    }

    #[test]
    fn label_refusals_name_field_and_rule() {
        for field in ["name", "release_version", "license_expression"] {
            let message = refusal(|spec| *label_mut(spec, field) = String::new());
            assert!(message.contains(&format!("OCI {field} must not be empty")));
            let message = refusal(|spec| *label_mut(spec, field) = "x".repeat(201));
            assert!(message.contains(&format!(
                "OCI {field} is 201 bytes, over the 200-byte limit"
            )));
            let message = refusal(|spec| *label_mut(spec, field) = "x\ny".to_string());
            assert!(message.contains(&format!("OCI {field} contains a control character")));
        }
    }

    #[test]
    fn label_boundary_values_are_accepted() {
        let mut spec = install();
        spec.name = "n".repeat(200);
        spec.release_version = "v".repeat(200);
        spec.license_expression = "L".repeat(200);
        validate(&spec).expect("200-byte labels are valid");
    }

    #[test]
    fn label_length_counts_utf8_bytes() {
        let mut spec = install();
        spec.name = "名".repeat(66);
        validate(&spec).expect("a 198-byte name is valid");
        let message = refusal(|spec| spec.name = "名".repeat(67));
        assert!(message.contains("OCI name is 201 bytes, over the 200-byte limit"));
    }
}

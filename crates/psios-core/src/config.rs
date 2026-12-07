use crate::*;
use serde::{Deserialize, Serialize};
use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    net::SocketAddr,
    os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
};

pub const DEFAULT_BACKUP_MAX_BYTES: u64 = 256 * 1024 * 1024;
pub const MAX_BACKUP_BYTES: u64 = 1024 * 1024 * 1024 * 1024;
const DEFAULT_BACKUP_MAX_ENTRIES: usize = 4096;
pub(crate) const MAX_BACKUP_ENTRIES: usize = 16_384;
pub(crate) const MAX_QUEUE_LIMIT: u32 = 4096;
const DEFAULT_BACKUP_CAPTURE_TIMEOUT_SECONDS: u32 = 30;

fn default_backup_max_bytes() -> u64 {
    DEFAULT_BACKUP_MAX_BYTES
}

fn default_backup_max_entries() -> usize {
    DEFAULT_BACKUP_MAX_ENTRIES
}

fn default_backup_capture_timeout_seconds() -> u32 {
    DEFAULT_BACKUP_CAPTURE_TIMEOUT_SECONDS
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub state_dir: PathBuf,
    pub witness_dir: PathBuf,
    pub socket: PathBuf,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_peer_uid: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_client: Option<OwnerClientConfig>,
    #[serde(default = "default_queue")]
    pub queue_limit: u32,
    #[serde(default)]
    pub principal_queue_limit: Option<u32>,
    #[serde(default)]
    pub read_result_bytes_per_principal: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub artifact_upload_history: Option<ArtifactUploadHistoryLimit>,
    #[serde(default = "default_recovery_queue")]
    pub recovery_queue_limit: u32,
    #[serde(default = "default_tick")]
    pub tick_ms: u64,
    #[serde(default = "default_workers")]
    pub workers: u32,
    #[serde(default)]
    pub services: Vec<ServiceConfig>,
    #[serde(default)]
    pub network_probes: Vec<NetworkProbeConfig>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub network_link: Option<NetworkLinkConfig>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub block_device_reconcile_ms: Option<u64>,
    #[serde(default = "default_docker")]
    pub docker_socket: PathBuf,
    #[serde(default)]
    pub oci_effective_volume_observation: bool,
    #[serde(default = "default_oci_capture_bytes")]
    pub oci_capture_max_bytes: u32,
    #[serde(default = "default_oci_capture_staging_bytes")]
    pub oci_capture_staging_max_bytes: u32,
    #[serde(default)]
    pub oci_archive_storage: OciArchiveStorage,
    #[serde(default)]
    pub authority_reserve: AuthorityReserve,
    #[serde(default = "default_backup_max_bytes")]
    pub backup_max_bytes: u64,
    #[serde(default = "default_backup_max_entries")]
    pub backup_max_entries: usize,
    #[serde(default)]
    pub backup_user_xattrs: bool,
    #[serde(default = "default_backup_capture_timeout_seconds")]
    pub backup_capture_timeout_seconds: u32,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct OwnerClientConfig {
    pub service_uid: u32,
    pub credential_file: PathBuf,
}

#[derive(Clone, Default, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct AuthorityReserve {
    pub state_bytes: u64,
    pub witness_bytes: u64,
    pub state_inodes: u64,
    pub witness_inodes: u64,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ArtifactUploadHistoryLimit {
    pub per_principal: u32,
    pub node: u32,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct OciArchiveStorage {
    pub principal_bytes: u32,
    pub node_bytes: u32,
}

impl Default for OciArchiveStorage {
    fn default() -> Self {
        Self {
            principal_bytes: 32 * 1024 * 1024,
            node_bytes: 128 * 1024 * 1024,
        }
    }
}
#[derive(Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum Manager {
    User,
    System,
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ServiceConfig {
    pub unit: String,
    pub manager: Manager,
    #[serde(default)]
    pub allow_control: bool,
    pub definition_digest: Option<String>,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct NetworkProbeConfig {
    pub name: String,
    pub endpoint: SocketAddr,
    #[serde(default = "default_probe_timeout")]
    pub timeout_ms: u64,
    pub dns: Option<DnsProbeConfig>,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct NetworkLinkConfig {
    pub interface: String,
    pub mac: String,
    pub original_uuid: String,
    pub candidate_uuid: String,
    pub confirmation_seconds: u32,
}

impl NetworkLinkConfig {
    fn validate(&self) -> Result<()> {
        let iface = self.interface.as_bytes();
        require(
            (1..=15).contains(&iface.len())
                && iface[0].is_ascii_alphanumeric()
                && iface
                    .iter()
                    .all(|byte| byte.is_ascii_alphanumeric() || b"_.-".contains(byte))
                && self.interface != "lo",
            "InvalidArgument",
            "network link requires a valid non-loopback interface name",
        )?;
        let mac: Vec<&str> = self.mac.split(':').collect();
        require(
            mac.len() == 6
                && mac.iter().all(|octet| {
                    octet.len() == 2
                        && octet
                            .bytes()
                            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
                })
                && u8::from_str_radix(mac[0], 16).is_ok_and(|first| first & 1 == 0)
                && self.mac != "00:00:00:00:00:00",
            "InvalidArgument",
            "network link requires a canonical nonzero unicast MAC",
        )?;
        let profile_id = |value: &str| {
            uuid::Uuid::parse_str(value)
                .is_ok_and(|id| !id.is_nil() && id.hyphenated().to_string() == value)
        };
        require(
            profile_id(&self.original_uuid)
                && profile_id(&self.candidate_uuid)
                && self.original_uuid != self.candidate_uuid,
            "InvalidArgument",
            "network link requires two distinct canonical profile UUIDs",
        )?;
        require(
            (20..=120).contains(&self.confirmation_seconds),
            "InvalidArgument",
            "network confirmation window must be between 20 and 120 seconds",
        )
    }
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DnsProbeConfig {
    pub resolver: SocketAddr,
    pub name: String,
}

fn default_probe_timeout() -> u64 {
    2_000
}
fn default_workers() -> u32 {
    4
}
fn default_queue() -> u32 {
    256
}
fn default_recovery_queue() -> u32 {
    2
}
fn default_tick() -> u64 {
    60
}
fn default_docker() -> PathBuf {
    "/var/run/docker.sock".into()
}
fn default_oci_capture_bytes() -> u32 {
    storage::oci_archive::DEFAULT_CAPTURE_BYTES
}

fn default_oci_capture_staging_bytes() -> u32 {
    storage::oci_archive::DEFAULT_STAGING_BYTES
}
impl Default for Config {
    fn default() -> Self {
        Self::local(Path::new("/var/lib/psios"))
    }
}
impl Config {
    /// Explicit paths win. Only an absent system configuration selects the historical local layout.
    pub fn resolve(config: Option<&Path>, state: Option<&Path>) -> Result<Self> {
        match (config, state) {
            (Some(_), Some(_)) => Err(err("InvalidArgument", "choose one of --config and --state")),
            (Some(file), None) => Self::load(file),
            (None, Some(path)) => Ok(Self::local(&std::path::absolute(path)?)),
            (None, None) => {
                let file = Path::new("/etc/psios/core.json");
                match fs::symlink_metadata(file) {
                    Ok(_) => Self::load(file),
                    Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Self::default()),
                    Err(e) => Err(err(
                        "StorageUnavailable",
                        format!("cannot read configuration {file:?}: {e}"),
                    )),
                }
            }
        }
    }

    pub fn local(path: &Path) -> Self {
        // file_name ignores trailing separators, so the witness remains a sibling.
        let mut witness_name = path.file_name().unwrap_or_default().to_os_string();
        witness_name.push(".witness");
        let witness = path.with_file_name(witness_name);
        Self {
            state_dir: path.into(),
            witness_dir: witness,
            socket: path.join("api.sock"),
            owner_peer_uid: None,
            owner_client: None,
            queue_limit: default_queue(),
            principal_queue_limit: None,
            read_result_bytes_per_principal: None,
            artifact_upload_history: None,
            recovery_queue_limit: default_recovery_queue(),
            workers: default_workers(),
            services: Vec::new(),
            network_probes: Vec::new(),
            network_link: None,
            block_device_reconcile_ms: None,
            tick_ms: default_tick(),
            docker_socket: default_docker(),
            oci_effective_volume_observation: false,
            oci_capture_max_bytes: default_oci_capture_bytes(),
            oci_capture_staging_max_bytes: default_oci_capture_staging_bytes(),
            oci_archive_storage: OciArchiveStorage::default(),
            authority_reserve: AuthorityReserve::default(),
            backup_max_bytes: DEFAULT_BACKUP_MAX_BYTES,
            backup_max_entries: DEFAULT_BACKUP_MAX_ENTRIES,
            backup_user_xattrs: false,
            backup_capture_timeout_seconds: DEFAULT_BACKUP_CAPTURE_TIMEOUT_SECONDS,
        }
    }

    pub(crate) fn artifact_upload_receipt_limits(&self) -> (u32, u32) {
        self.artifact_upload_history.as_ref().map_or(
            (
                artifact::ingress::OWNER_REQUESTS,
                artifact::ingress::TOTAL_REQUESTS,
            ),
            |limits| (limits.per_principal, limits.node),
        )
    }

    pub fn load(path: &Path) -> Result<Self> {
        let mut source = OpenOptions::new()
            .read(true)
            .custom_flags(rustix::fs::OFlags::NONBLOCK.bits() as i32)
            .open(path)
            .map_err(|e| {
                err(
                    "StorageUnavailable",
                    format!("cannot read configuration {path:?}: {e}"),
                )
            })?;
        let metadata = source.metadata().map_err(|e| {
            err(
                "StorageUnavailable",
                format!("cannot read configuration {path:?}: {e}"),
            )
        })?;
        require(
            metadata.is_file(),
            "InvalidArgument",
            &format!("configuration must be a regular file: {path:?}"),
        )?;
        let size = metadata.len();
        require(
            size <= psios_api::MAX_FRAME as u64,
            "InvalidArgument",
            &format!(
                "configuration {path:?} is {size} bytes, above the {}-byte input limit",
                psios_api::MAX_FRAME
            ),
        )?;
        let mut bytes = Vec::new();
        (&mut source)
            .take(psios_api::MAX_FRAME as u64 + 1)
            .read_to_end(&mut bytes)?;
        require(
            bytes.len() <= psios_api::MAX_FRAME,
            "InvalidArgument",
            &format!(
                "configuration {path:?} exceeds the {}-byte input limit",
                psios_api::MAX_FRAME
            ),
        )?;
        let parsed = psios_api::parse(&bytes).map_err(|_| {
            err(
                "InvalidArgument",
                format!("configuration is not valid JSON: {path:?}"),
            )
        })?;
        let c: Self = decode(&parsed).map_err(|_| {
            err(
                "InvalidArgument",
                format!("configuration has invalid fields or types: {path:?}"),
            )
        })?;
        if c.network_link.is_some() || c.owner_peer_uid.is_some() {
            let opened = source.metadata()?;
            let current = fs::symlink_metadata(path)?;
            require(
                current.is_file()
                    && opened.dev() == current.dev()
                    && opened.ino() == current.ino()
                    && opened.uid() == 0
                    && opened.mode() & 0o022 == 0,
                "PermissionDenied",
                if c.owner_peer_uid.is_some() {
                    "owner UID binding requires a root-owned configuration file protected from writes"
                } else {
                    "network link enrollment requires a root-owned configuration file protected from writes"
                },
            )?;
        }
        c.validate()?;
        Ok(c)
    }
    pub fn validate(&self) -> Result<()> {
        if let Some(uid) = self.owner_peer_uid {
            let overflow = fs::read_to_string("/proc/sys/kernel/overflowuid")?
                .trim()
                .parse::<u32>()
                .map_err(|_| err("DependencyUnavailable", "kernel overflow UID unavailable"))?;
            require(
                uid != u32::MAX && uid != overflow,
                "InvalidArgument",
                "owner peer UID cannot be an invalid or overflow UID",
            )?;
            if let Some(client) = &self.owner_client {
                require(
                    client.service_uid != uid
                        && client.service_uid != u32::MAX
                        && client.service_uid != overflow,
                    "InvalidArgument",
                    "owner client requires a separate valid service UID",
                )?;
            }
        } else {
            require(
                self.owner_client.is_none(),
                "InvalidArgument",
                "owner client settings require an explicit owner peer UID",
            )?;
        }
        for (field, p) in [
            ("state_dir", &self.state_dir),
            ("witness_dir", &self.witness_dir),
            ("socket", &self.socket),
            ("docker_socket", &self.docker_socket),
        ]
        .into_iter()
        .chain(
            self.owner_client
                .iter()
                .map(|client| ("credential_file", &client.credential_file)),
        ) {
            require(
                p.is_absolute(),
                "InvalidArgument",
                &format!("configuration {field} path {p:?} must be an absolute path"),
            )?;
            require(
                !p.components().any(|c| c == std::path::Component::ParentDir),
                "InvalidArgument",
                &format!("configuration {field} path {p:?} must not contain \"..\" components"),
            )?;
            require(
                p.file_name().is_some(),
                "InvalidArgument",
                &format!("configuration {field} path {p:?} must not be the filesystem root"),
            )?;
        }
        if self.witness_dir.starts_with(&self.state_dir) {
            require(
                false,
                "InvalidArgument",
                &format!(
                    "witness directory {:?} must not be inside state directory {:?}",
                    self.witness_dir, self.state_dir
                ),
            )?;
        }
        if self.state_dir.starts_with(&self.witness_dir) {
            require(
                false,
                "InvalidArgument",
                &format!(
                    "state directory {:?} must not be inside witness directory {:?}",
                    self.state_dir, self.witness_dir
                ),
            )?;
        }
        require(
            self.owner_client.as_ref().is_none_or(|client| {
                !client.credential_file.starts_with(&self.state_dir)
                    && !client.credential_file.starts_with(&self.witness_dir)
            }),
            "InvalidArgument",
            "owner client credential must be outside the service state and witness",
        )?;
        let mut units = std::collections::HashSet::new();
        require(
            self.services.len() <= 64,
            "InvalidArgument",
            &format!(
                "at most 64 service allowlist entries are allowed (got {})",
                self.services.len()
            ),
        )?;
        for s in &self.services {
            require(
                s.unit.len() <= 120,
                "InvalidArgument",
                &format!(
                    "service unit {:?} must be at most 120 bytes (got {})",
                    s.unit,
                    s.unit.len()
                ),
            )?;
            require(
                s.unit.ends_with(".service"),
                "InvalidArgument",
                &format!("service unit {:?} must end with \".service\"", s.unit),
            )?;
            require(
                s.unit
                    .as_bytes()
                    .first()
                    .is_some_and(u8::is_ascii_alphanumeric),
                "InvalidArgument",
                &format!(
                    "service unit {:?} must start with an ASCII letter or digit",
                    s.unit
                ),
            )?;
            require(
                s.unit
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"_.@-".contains(&b)),
                "InvalidArgument",
                &format!(
                    "service unit {:?} must use only ASCII letters, digits, \"_\", \".\", \"@\" and \"-\"",
                    s.unit
                ),
            )?;
            require(
                !s.allow_control || s.definition_digest.is_some(),
                "InvalidArgument",
                &format!(
                    "service unit {:?} allows control and requires definition_digest",
                    s.unit
                ),
            )?;
            require(
                s.definition_digest.as_deref().is_none_or(|d| {
                    d.strip_prefix("sha256:").is_some_and(|h| {
                        h.len() == 64
                            && h.bytes()
                                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                    })
                }),
                "InvalidArgument",
                &format!(
                    "service unit {:?} definition_digest must be \"sha256:\" followed by 64 lowercase hex characters",
                    s.unit
                ),
            )?;
            require(
                units.insert(&s.unit),
                "InvalidArgument",
                &format!("service unit {:?} is duplicated in the allowlist", s.unit),
            )?;
        }
        node::network::probe::validate(&self.network_probes)?;
        if let Some(link) = &self.network_link {
            link.validate()?;
        }
        require(
            self.block_device_reconcile_ms
                .is_none_or(|interval| (250..=60_000).contains(&interval)),
            "InvalidArgument",
            "block device reconciliation interval must be between 250 and 60000 milliseconds",
        )?;
        require(
            (1..=storage::oci_archive::MAX_BYTES).contains(&self.oci_capture_max_bytes),
            "InvalidArgument",
            &format!(
                "OCI capture maximum {} bytes must be between 1 and {} bytes",
                self.oci_capture_max_bytes,
                storage::oci_archive::MAX_BYTES
            ),
        )?;
        require(
            self.oci_capture_staging_max_bytes >= self.oci_capture_max_bytes,
            "InvalidArgument",
            &format!(
                "OCI staging capacity {} bytes must cover one maximum capture of {} bytes",
                self.oci_capture_staging_max_bytes, self.oci_capture_max_bytes
            ),
        )?;
        require(
            self.oci_capture_staging_max_bytes <= storage::oci_archive::MAX_STAGING_BYTES,
            "InvalidArgument",
            &format!(
                "OCI staging capacity {} bytes is over the {}-byte limit",
                self.oci_capture_staging_max_bytes,
                storage::oci_archive::MAX_STAGING_BYTES
            ),
        )?;
        require(
            self.oci_archive_storage.principal_bytes >= self.oci_capture_max_bytes,
            "InvalidArgument",
            &format!(
                "OCI retained capacity: principal {} bytes must cover one maximum capture of {} bytes",
                self.oci_archive_storage.principal_bytes, self.oci_capture_max_bytes
            ),
        )?;
        require(
            self.oci_archive_storage.node_bytes >= self.oci_archive_storage.principal_bytes,
            "InvalidArgument",
            &format!(
                "OCI retained capacity: node {} bytes must cover the principal capacity of {} bytes",
                self.oci_archive_storage.node_bytes, self.oci_archive_storage.principal_bytes
            ),
        )?;
        require(
            self.oci_archive_storage.node_bytes <= storage::oci_archive::MAX_RETAINED_BYTES,
            "InvalidArgument",
            &format!(
                "OCI retained capacity: node {} bytes is over the {}-byte limit",
                self.oci_archive_storage.node_bytes,
                storage::oci_archive::MAX_RETAINED_BYTES
            ),
        )?;
        require(
            (1..=MAX_BACKUP_BYTES).contains(&self.backup_max_bytes),
            "InvalidArgument",
            "backup maximum must be between 1 byte and 1 TiB",
        )?;
        require(
            (1..=MAX_BACKUP_ENTRIES).contains(&self.backup_max_entries),
            "InvalidArgument",
            "backup entry maximum must be between 1 and 16384",
        )?;
        require(
            (1..=86_400).contains(&self.backup_capture_timeout_seconds),
            "InvalidArgument",
            "backup capture timeout must be between 1 and 86400 seconds",
        )?;
        require(
            self.read_result_bytes_per_principal.is_none_or(|limit| {
                (artifact::capacity::RESERVATION..=1024 * 1024 * 1024 * 1024).contains(&limit)
            }),
            "InvalidArgument",
            "read result quota must be between 4 MiB and 1 TiB",
        )?;
        let (principal, node) = self.artifact_upload_receipt_limits();
        require(
            (1..=artifact::ingress::OWNER_REQUESTS).contains(&principal),
            "InvalidArgument",
            &format!(
                "artifact upload history per-principal limit must be between 1 and {} (got {principal})",
                artifact::ingress::OWNER_REQUESTS
            ),
        )?;
        require(
            (principal..=artifact::ingress::TOTAL_REQUESTS).contains(&node),
            "InvalidArgument",
            &format!(
                "artifact upload history node limit must be between the per-principal limit {principal} and {} (got {node})",
                artifact::ingress::TOTAL_REQUESTS
            ),
        )?;
        require(
            (1..=16).contains(&self.workers),
            "InvalidArgument",
            &format!("workers must be between 1 and 16 (got {})", self.workers),
        )?;
        require(
            (1..=MAX_QUEUE_LIMIT).contains(&self.queue_limit),
            "InvalidArgument",
            &format!(
                "queue limit must be between 1 and {MAX_QUEUE_LIMIT} (got {})",
                self.queue_limit
            ),
        )?;
        if let Some(limit) = self.principal_queue_limit {
            require(
                (1..=self.queue_limit).contains(&limit),
                "InvalidArgument",
                &format!(
                    "principal queue limit must be between 1 and the queue limit {} (got {limit})",
                    self.queue_limit
                ),
            )?;
        }
        require(
            self.recovery_queue_limit <= 16,
            "InvalidArgument",
            &format!(
                "recovery queue limit must be at most 16 (got {})",
                self.recovery_queue_limit
            ),
        )?;
        require(
            (5..=5000).contains(&self.tick_ms),
            "InvalidArgument",
            &format!(
                "scheduler tick must be between 5 and 5000 milliseconds (got {})",
                self.tick_ms
            ),
        )
    }
}
pub(crate) fn private_dir(p: &Path, create: bool) -> Result<()> {
    // Name the directory in every failure: state and witness dirs share this helper, and the
    // generic `local I/O: <kind>` conversion drops the path that tells an operator which one broke.
    let prepare = |e: std::io::Error| {
        err(
            "StorageUnavailable",
            format!("cannot prepare private directory {p:?}: {e}"),
        )
    };
    if create {
        match fs::DirBuilder::new().mode(0o700).create(p) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {}
            Err(e) => return Err(prepare(e)),
        }
    }
    let m = fs::symlink_metadata(p).map_err(prepare)?;
    require(
        m.is_dir()
            && m.uid() == rustix::process::geteuid().as_raw()
            && m.mode() & 0o077 == 0
            && fs::canonicalize(p).map_err(prepare)? == p,
        "PermissionDenied",
        &format!("{p:?} must be a private, owned, real directory"),
    )
}
pub(crate) fn new_file(p: &Path, bytes: &[u8]) -> Result<()> {
    let mut f = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(p)
        .map_err(|e| {
            err(
                "StorageUnavailable",
                format!("cannot create file {p:?}: {e}"),
            )
        })?;
    f.write_all(bytes).map_err(|e| {
        err(
            "StorageUnavailable",
            format!("cannot write file {p:?}: {e}"),
        )
    })?;
    f.sync_all()
        .map_err(|e| err("StorageUnavailable", format!("cannot sync file {p:?}: {e}")))?;
    File::open(p.parent().unwrap())
        .and_then(|d| d.sync_all())
        .map_err(|e| {
            err(
                "StorageUnavailable",
                format!("cannot sync directory of {p:?}: {e}"),
            )
        })?;
    Ok(())
}
pub(crate) fn replace(p: &Path, bytes: &[u8]) -> Result<()> {
    replace_checked(p, bytes, || Ok(()))
}

pub(crate) fn replace_checked(
    p: &Path,
    bytes: &[u8],
    check: impl FnOnce() -> Result<()>,
) -> Result<()> {
    let dir = p.parent().unwrap();
    let mut f = tempfile::NamedTempFile::new_in(dir)?;
    f.write_all(bytes)?;
    f.as_file().sync_all()?;
    check()?;
    f.persist(p).map_err(|e| e.error)?;
    File::open(dir)?.sync_all()?;
    Ok(())
}

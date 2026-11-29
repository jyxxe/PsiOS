use crate::{
    config::{new_file, private_dir, replace},
    *,
};
use psios_api::{ResourceRef, VERSION, canonical, contract, id, sha256};
use rusqlite::{Connection, OptionalExtension, Row, params};
use serde_json::{Value, json};
use std::{
    fs::{self, File, OpenOptions},
    io::{ErrorKind, Read},
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::Path,
};
use zeroize::Zeroizing;

mod space;
pub(crate) use space::check_restore_capacity;
mod checkpoint;
mod compact;
mod input_inventory;
mod verify;

pub struct Store {
    pub(crate) config: Config,
    conn: Connection,
    _lock: StateLock,
    keys: Zeroizing<Vec<u8>>,
    sealed: bool,
    pub(crate) changes: std::sync::Arc<watch::Changes>,
    pub(crate) export_cache: std::sync::Arc<storage::export::Cache>,
}
pub(crate) struct Db<'a> {
    pub c: &'a Connection,
    pub cfg: &'a Config,
    pub keys: &'a [u8],
    pub correlation: &'a str,
    pub incarnation: String,
}
#[derive(Clone, Debug)]
pub(crate) struct Doc {
    pub id: String,
    pub rev: i64,
    pub generation: i64,
    pub kind: String,
    pub owner: String,
    pub spec: Value,
    pub body: Value,
    pub created: String,
    pub stamp: String,
}
impl Doc {
    pub fn version(&self) -> String {
        format!("r{}", self.rev)
    }
    pub fn reference(&self) -> Value {
        let digest = artifact::stored_digest(self)
            .cloned()
            .unwrap_or_else(|| json!(sha256(&canonical(&self.body))));
        json!({
            "resource_id": self.id,
            "version": self.version(),
            "digest": digest
        })
    }
    pub fn envelope(&self, domain: &str) -> Value {
        json!({
            "api_version": "psios.v1",
            "schema_version": VERSION,
            "kind": self.kind,
            "metadata": {
                "resource_id": self.id,
                "identity_domain_id": domain,
                "authority_id": domain,
                "security_domain_id": domain,
                "owner_principal_id": self.owner,
                "resource_version": self.version(),
                "spec_generation": self.generation.to_string(),
                "created_at": self.created,
                "updated_at": self.stamp
            },
            "spec": self.spec,
            "status": {
                "observed_generation": self.generation.to_string(),
                "lifecycle": self.body.get("lifecycle").and_then(Value::as_str).unwrap_or("Active"),
                "conditions": self.body.get("conditions").cloned().unwrap_or_else(||json!([]))
            }
        })
    }
    pub fn cas(&self, expected: &str) -> Result<()> {
        require(
            self.version() == expected,
            "Conflict",
            "resource version changed",
        )
    }
}
pub(crate) fn row(r: &Row<'_>) -> rusqlite::Result<Doc> {
    Ok(Doc {
        id: r.get("id")?,
        rev: r.get("rev")?,
        generation: r.get("gen")?,
        kind: r.get("kind")?,
        owner: r.get("owner")?,
        spec: r.get("spec")?,
        body: r.get("body")?,
        created: r.get("created")?,
        stamp: r.get("stamp")?,
    })
}
pub(crate) fn find(conn: &Connection, id: &str) -> Result<Option<Doc>> {
    Ok(conn
        .query_row(
            "SELECT * FROM versions WHERE id=?1 ORDER BY rev DESC LIMIT 1",
            [id],
            row,
        )
        .optional()?)
}
pub(crate) fn resolve(conn: &Connection, reference: &Value) -> Result<Doc> {
    let rf: ResourceRef = decode(reference)?;
    let d = conn
        .query_row(
            "SELECT * FROM versions WHERE id=?1 AND 'r'||rev=?2",
            params![rf.resource_id, rf.version],
            row,
        )
        .optional()?
        .ok_or_else(|| err("PreconditionFailed", "resource version unavailable"))?;
    require(
        d.reference() == *reference,
        "PreconditionFailed",
        "reference digest mismatch",
    )?;
    Ok(d)
}
fn token() -> String {
    format!(
        "{}{}",
        uuid::Uuid::new_v4().simple(),
        uuid::Uuid::new_v4().simple()
    )
}
pub(crate) fn credential() -> String {
    token()
}
struct StateLock(File);
impl Drop for StateLock {
    fn drop(&mut self) {
        // A concurrent fork can retain the open file description until exec.
        // The store drops its SQLite connection before dropping this guard.
        let _ = self.0.unlock();
    }
}
fn lock(c: &Config) -> Result<StateLock> {
    let f = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .open(c.state_dir.join("daemon.lock"))?;
    f.try_lock()
        .map_err(|_| err("Conflict", "another authority holds the state lock"))?;
    Ok(StateLock(f))
}
fn setup(c: &Connection) -> Result<()> {
    c.execute_batch("PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON; PRAGMA trusted_schema=OFF;")?;
    Ok(())
}
fn open_regular(path: &Path) -> std::io::Result<File> {
    let flags = rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK;
    let f = OpenOptions::new()
        .read(true)
        .custom_flags(flags.bits() as i32)
        .open(path)?;
    let m = f.metadata()?;
    if !m.is_file() || m.uid() != rustix::process::geteuid().as_raw() {
        return Err(std::io::Error::new(
            ErrorKind::PermissionDenied,
            "expected a private regular file",
        ));
    }
    Ok(f)
}

fn witness_bytes(path: &Path, max: u64) -> Result<Zeroizing<Vec<u8>>> {
    let mut bytes = Zeroizing::new(Vec::new());
    open_regular(path)?.take(max + 1).read_to_end(&mut bytes)?;
    require(
        bytes.len() as u64 <= max,
        "RecoveryRequired",
        "invalid witness file size",
    )?;
    Ok(bytes)
}
pub(super) const CURRENT_FORMAT: u32 = crate::mcp_tasks::FLATPAK_RUNTIME_BINDING_FORMAT;
struct CheckedHead {
    version: u32,
    head: String,
    witness: Value,
    keys: Zeroizing<Vec<u8>>,
}
fn checked_head(conn: &Connection, cfg: &Config) -> Result<CheckedHead> {
    let ver: u32 = conn.pragma_query_value(None, "user_version", |r| r.get(0))?;
    require(
        (1..=CURRENT_FORMAT).contains(&ver),
        "SchemaVersionUnsupported",
        "unsupported state database version",
    )?;
    let head: String =
        conn.query_row("SELECT value FROM meta WHERE key='head'", [], |r| r.get(0))?;
    let path = cfg.witness_dir.join("head");
    let witness: Value = witness_bytes(&path, 4096)
        .ok()
        .and_then(|b| serde_json::from_slice(&b).ok())
        .unwrap_or(Value::Null);
    require(
        witness["committed"] == head || witness["pending"] == head,
        "RecoveryRequired",
        "state and external witness disagree; writes quarantined",
    )?;
    let keys = witness_bytes(&cfg.witness_dir.join("keys"), 64)
        .map_err(|_| err("RecoveryRequired", "vault and cursor keys unavailable"))?;
    let expected: String =
        conn.query_row("SELECT value FROM meta WHERE key='keys_digest'", [], |r| {
            r.get(0)
        })?;
    require(
        keys.len() == 64 && sha256(&keys) == expected,
        "RecoveryRequired",
        "local key material mismatch",
    )?;
    Ok(CheckedHead {
        version: ver,
        head,
        witness,
        keys,
    })
}
impl Store {
    pub fn init(cfg: &Config) -> Result<()> {
        cfg.validate()?;
        private_dir(&cfg.state_dir, true)?;
        private_dir(&cfg.witness_dir, true)?;
        let _lock = lock(cfg)?;
        let file = cfg.state_dir.join("state.db");
        require(
            !file.try_exists()?
                && fs::read_dir(&cfg.witness_dir)?.next().is_none()
                && fs::read_dir(&cfg.state_dir)?
                    .all(|e| e.is_ok_and(|f| f.file_name() == "daemon.lock")),
            "Conflict",
            "initialization requires empty state and witness directories",
        )?;
        new_file(&file, &[])?;
        let mut conn = Connection::open(&file)?;
        setup(&conn)?;
        let tx = conn.transaction()?;
        tx.execute_batch(include_str!("state.sql"))?;
        tx.execute_batch(include_str!("policy/deadlines.sql"))?;
        let mut key = [0u8; 64];
        use ring::rand::{SecureRandom, SystemRandom};
        SystemRandom::new()
            .fill(&mut key)
            .map_err(|_| err("InternalError", "entropy unavailable"))?;
        let inc = id("incarnation");
        let head = id("head");
        for (k, v) in [
            ("incarnation", inc.as_str()),
            ("head", &head),
            ("epoch", "1"),
            ("keys_digest", &sha256(&key)),
            ("authority", &id("node")),
        ] {
            tx.execute("INSERT INTO meta VALUES(?1,?2)", [k, v])?;
        }
        let db = Db {
            c: &tx,
            cfg,
            keys: &key,
            correlation: "bootstrap",
            incarnation: inc,
        };
        let owner_token = token();
        policy::bootstrap(&db, &owner_token)?;
        for dir in ["volumes", "backups"] {
            private_dir(&cfg.state_dir.join(dir), true)?
        }
        new_file(&cfg.witness_dir.join("keys"), &key)?;
        new_file(&cfg.witness_dir.join("owner.token"), owner_token.as_bytes())?;
        new_file(
            &cfg.witness_dir.join("head"),
            &canonical(&json!({"committed": head})),
        )?;
        tx.commit()?;
        File::open(&cfg.state_dir)?.sync_all()?;
        Ok(())
    }
    pub fn open(cfg: Config) -> Result<Self> {
        cfg.validate()?;
        private_dir(&cfg.state_dir, false)?;
        private_dir(&cfg.witness_dir, false)?;
        let lock = lock(&cfg)?;
        let conn = Connection::open_with_flags(
            cfg.state_dir.join("state.db"),
            rusqlite::OpenFlags::SQLITE_OPEN_READ_WRITE,
        )?;
        let CheckedHead {
            version: ver,
            head,
            witness,
            keys,
        } = checked_head(&conn, &cfg)?;
        let path = cfg.witness_dir.join("head");
        if witness.get("pending").is_some() {
            replace(&path, &canonical(&json!({"committed": head})))?;
        }
        // Complete an operator's interrupted credential rotation only when the DB committed it.
        let next = cfg.witness_dir.join("owner.next");
        if next.try_exists()? {
            let bytes = witness_bytes(&next, 128)?;
            let active: bool = conn.query_row(
                "SELECT EXISTS(SELECT 1 FROM credentials WHERE principal=?1 AND digest=?2)",
                params![policy::OWNER, sha256(&bytes)],
                |r| r.get(0),
            )?;
            if active {
                fs::rename(&next, cfg.witness_dir.join("owner.token"))?
            } else {
                fs::remove_file(&next)?
            }
            File::open(&cfg.witness_dir)?.sync_all()?;
        }
        setup(&conn)?;
        let mut store = Self {
            config: cfg,
            conn,
            _lock: lock,
            keys,
            sealed: false,
            changes: Default::default(),
            export_cache: Default::default(),
        };
        if ver < CURRENT_FORMAT {
            store.transaction(&format!("core-upgrade-v{CURRENT_FORMAT}"), |db| {
                if ver == 1 {
                    db.c.execute_batch(include_str!("upgrade.sql"))?;
                    policy::upgrade(db)?;
                    db.audit(policy::SYSTEM, "Core.Upgrade", None, "Version2")?;
                }
                if ver < 5 {
                    db.c.execute_batch(
                        "ALTER TABLE session_turns ADD COLUMN boot_id TEXT;
                     ALTER TABLE session_turns ADD COLUMN deadline_boot_ms INTEGER;
                     CREATE INDEX pending_model_turns ON session_turns(session) WHERE receipt IS NULL;",
                    )?;
                }
                if ver < 9 {
                    db.c.execute_batch(include_str!("schedule.sql"))?;
                }
                if ver < 12 {
                    db.c.execute_batch(include_str!("workflow.sql"))?;
                }
                if ver < 13 {
                    db.c.execute_batch(include_str!("chat.sql"))?;
                }
                if ver < 17 {
                    db.c.execute_batch(include_str!("agent/queue.sql"))?;
                }
                if ver < 20 {
                    db.c.execute_batch(include_str!("chat/rooms.sql"))?;
                }
                if ver < 25 {
                    db.c.execute_batch(include_str!("policy/deadlines.sql"))?;
                }
                if ver < artifact::FORMAT {
                    db.c.execute_batch(include_str!("artifact.sql"))?;
                }
                if ver < artifact::retention::FORMAT {
                    db.c.execute_batch(include_str!("artifact/retention.sql"))?;
                }
                if ver < 32 {
                    db.c.execute_batch(include_str!("schedule/resource_event.sql"))?;
                }
                if ver < node::service_state::FORMAT {
                    db.c.execute_batch(node::service_state::SCHEMA)?;
                }
                if ver < agent::model_time::FORMAT {
                    db.c.execute_batch(agent::model_time::SCHEMA)?;
                }
                if ver < workflow::run::FORMAT {
                    db.c.execute_batch(workflow::run::SCHEMA)?;
                }
                if ver < storage::retirement::FORMAT {
                    db.c.execute_batch(storage::retirement::SCHEMA)?;
                }
                if ver < broker::concurrency::FORMAT {
                    db.c.execute_batch(broker::concurrency::SCHEMA)?;
                }
                if ver < broker::dependencies::FORMAT {
                    db.c.execute_batch(broker::dependencies::SCHEMA)?;
                }
                if ver < events::query::FORMAT {
                    db.c.execute_batch(events::query::SCHEMA)?;
                }
                if ver < broker::result_access::FORMAT {
                    db.c.execute_batch(broker::result_access::SCHEMA)?;
                }
                if ver < broker::admission::FORMAT {
                    db.c.execute_batch(broker::admission::SCHEMA)?;
                }
                if ver < agent::fallback::FORMAT {
                    db.c.execute_batch(agent::fallback::SCHEMA)?;
                }
                if ver < storage::read_holds::FORMAT {
                    db.c.execute_batch(storage::read_holds::SCHEMA)?;
                }
                if ver < artifact::capacity::FORMAT {
                    db.c.execute_batch(artifact::capacity::SCHEMA)?;
                    artifact::capacity::migrate(db)?;
                }
                if ver < events::query::SNAPSHOT_FORMAT {
                    db.c.execute_batch(events::query::SNAPSHOT_SCHEMA)?;
                }
                if ver < artifact::ingress::FORMAT {
                    db.c.execute_batch(artifact::ingress::SCHEMA)?;
                }
                if ver < apps::artifact_install::FORMAT {
                    db.c.execute_batch(apps::artifact_install::SCHEMA)?;
                }
                if ver < apps::release_retirement::FORMAT {
                    db.c.execute_batch(apps::release_retirement::SCHEMA)?;
                }
                if ver < apps::artifact_install::STAGE_FORMAT {
                    db.c.execute_batch(apps::artifact_install::STAGE_SCHEMA)?;
                }
                if ver < apps::inventory::FORMAT {
                    db.c.execute_batch(apps::inventory::SCHEMA)?;
                }
                if ver < artifact::session_output::FORMAT {
                    db.c.execute_batch(artifact::session_output::SCHEMA)?;
                }
                if ver < apps::publisher::FORMAT {
                    db.c.execute_batch(apps::publisher::SCHEMA)?;
                }
                if ver < apps::capture::FORMAT {
                    db.c.execute_batch(apps::capture::SCHEMA)?;
                }
                if ver < apps::release_archive::FORMAT {
                    db.c.execute_batch(apps::release_archive::SCHEMA)?;
                }
                if ver < apps::restore_archive::FORMAT {
                    db.c.execute_batch(apps::restore_archive::SCHEMA)?;
                }
                if ver < apps::restore_image::FORMAT {
                    db.c.execute_batch(apps::restore_image::SCHEMA)?;
                }
                if ver < agent::tool_context::FORMAT {
                    db.c.execute_batch(agent::tool_context::SCHEMA)?;
                }
                if ver < artifact::files::FORMAT {
                    db.c.execute_batch(artifact::files::SCHEMA)?;
                }
                if ver < agent::inference::FORMAT {
                    db.c.execute_batch(agent::inference::SCHEMA)?;
                }
                if ver < node::service_control::FORMAT {
                    node::service_control::migrate(db)?;
                }
                if ver < apps::stop::FORMAT {
                    apps::stop::migrate(db)?;
                }
                if ver < apps::restart::CUSTODY_FORMAT {
                    apps::restart::migrate(db)?;
                }
                if ver < node::network::probe::state::FORMAT {
                    db.c.execute_batch(node::network::probe::state::SCHEMA)?;
                    node::network::probe::sync(db, &db.meta("authority")?)?;
                }
                if ver < events::scopes::FORMAT {
                    db.c.execute_batch(events::scopes::SCHEMA)?;
                }
                if ver < apps::health::FORMAT {
                    apps::health::migrate(db)?;
                }
                if ver < events::offsets::FORMAT {
                    db.c.execute_batch(events::offsets::SCHEMA)?;
                }
                if ver < storage::restore_publication::DISPOSAL_FORMAT {
                    db.c.execute_batch(storage::restore_publication::DISPOSAL_SCHEMA)?;
                }
                if ver < node::service_manager::FORMAT {
                    node::service_manager::migrate(db)?;
                }
                if ver < agent::provider_authority::FORMAT {
                    db.c.execute_batch(agent::provider_authority::SCHEMA)?;
                }
                if ver < project::FORMAT {
                    db.c.execute_batch(project::SCHEMA)?;
                    db.c.execute_batch(project::evidence::SCHEMA)?;
                }
                if ver < project::milestone::FORMAT {
                    db.c.execute_batch(project::milestone::SCHEMA)?;
                }
                if ver < project::hierarchy::FORMAT {
                    db.c.execute_batch(project::hierarchy::SCHEMA)?;
                }
                if ver < artifact::retention::selection::FORMAT {
                    db.c.execute_batch(artifact::retention::selection::SCHEMA)?;
                }
                if ver < project::assigned::FORMAT {
                    db.c.execute_batch(project::assigned::SCHEMA)?;
                }
                if ver < artifact::retention::delayed::FORMAT {
                    db.c.execute_batch(artifact::retention::delayed::SCHEMA)?;
                }
                if ver < node::work_admission::FORMAT {
                    node::work_admission::migrate(db)?;
                }
                if ver < node::work_admission::BLOCKERS_FORMAT {
                    db.c.execute_batch(crate::agent::work_admission_status::SCHEMA)?;
                }
                if ver < agent::late_decision::FORMAT {
                    db.c.execute_batch(agent::late_decision::SCHEMA)?;
                }
                if ver < broker::preparation::FORMAT {
                    db.c.execute_batch(broker::preparation::SCHEMA)?;
                }
                if ver < artifact::ingress::authority::FORMAT {
                    db.c.execute_batch(artifact::ingress::authority::SCHEMA)?;
                }
                if ver < workflow::admission_delay::FORMAT {
                    db.c.execute_batch(workflow::admission_delay::SCHEMA)?;
                }
                if ver < agent::session_inputs::FORMAT {
                    db.c.execute_batch(agent::session_inputs::SCHEMA)?;
                }
                if ver < schedule::admission_delay::FORMAT {
                    db.c.execute_batch(schedule::admission_delay::SCHEMA)?;
                }
                if ver < apps::mount_observation::FORMAT {
                    apps::mount_observation::migrate(db)?;
                }
                if ver < storage::transfer::FORMAT {
                    db.c.execute_batch(storage::transfer::SCHEMA)?;
                }
                if ver < agent::session_inputs::BROKERED_FORMAT {
                    db.c.execute_batch(agent::session_inputs::BROKERED_SCHEMA)?;
                }
                if ver < agent::default_context::FORMAT {
                    agent::default_context::migrate(db)?;
                }
                if ver < apps::create_recovery::FORMAT {
                    apps::create_recovery::migrate(db)?;
                }
                if ver < node::block_device::retirement::FORMAT {
                    db.c.execute_batch(node::block_device::retirement::SCHEMA)?;
                }
                if ver < storage::entry_retirement::FORMAT {
                    db.c.execute_batch(storage::entry_retirement::SCHEMA)?;
                }
                if ver < workflow::session_join::FORMAT {
                    db.c.execute_batch(workflow::session_join::SCHEMA)?;
                }
                if ver < storage::restore_publication::CREATE_FORMAT {
                    storage::restore_publication::migrate_create(db)?;
                }
                if ver < schedule::coalescence::FORMAT {
                    db.c.execute_batch(schedule::coalescence::SCHEMA)?;
                }
                if ver < storage::directory_create::FORMAT {
                    db.c.execute_batch(storage::directory_create::SCHEMA)?;
                }
                if ver < schedule::event_workflow_overlap::FORMAT {
                    db.c.execute_batch(schedule::event_workflow_overlap::SCHEMA)?;
                }
                if ver < mcp_tasks::FORMAT {
                    db.c.execute_batch(mcp_tasks::SCHEMA)?;
                }
                if ver < storage::publication::FORMAT {
                    db.c.execute_batch(storage::publication::DISPOSAL_SCHEMA)?;
                }
                if ver < chat::CAPACITY_FORMAT {
                    db.c.execute_batch(chat::CAPACITY_SCHEMA)?;
                }
                if ver < artifact::ingress::windows::FORMAT {
                    db.c.execute_batch(artifact::ingress::windows::SCHEMA)?;
                }
                if ver < artifact::ingress::windows::RELEASE_FORMAT {
                    db.c.execute_batch(artifact::ingress::windows::RELEASE_SCHEMA)?;
                }
                if ver < policy::secrets::receipts::FORMAT {
                    db.c.execute_batch(policy::secrets::receipts::SCHEMA)?;
                }
                if ver < chat::THREADS_FORMAT {
                    db.c.execute_batch(chat::THREADS_SCHEMA)?;
                }
                policy::upgrade_tool_catalog(db, CURRENT_FORMAT)
            })?;
        }
        store.transaction("node-config", |db| {
            schedule::coalescence::check_active(db.c)?;
            schedule::event_workflow_overlap::check_active(db.c)?;
            node::work_admission::draining(db)?;
            node::sync(db)
        })?;
        Ok(store)
    }

    pub(crate) fn reclaim_oci_archives(&self) -> Result<()> {
        artifact::files::reclaim(&self.conn, &self.config.state_dir)
    }

    pub(crate) fn transaction_is_uncertain(&self) -> bool {
        self.sealed
    }
    /// Offline recovery requires the Linux service account, exclusive lock and a fresh witness.
    pub fn recover_owner(&mut self) -> Result<()> {
        let fresh = Zeroizing::new(credential());
        let next = self.config.witness_dir.join("owner.next");
        new_file(&next, fresh.as_bytes())?;
        self.transaction("local-owner-recovery", |db| {
            let n = db.c.execute(
                "UPDATE credentials SET digest=?1 WHERE principal=?2",
                params![sha256(fresh.as_bytes()), policy::OWNER],
            )?;
            require(
                n == 1,
                "RecoveryRequired",
                "bootstrap principal unavailable",
            )?;
            db.c.execute(
                "UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='epoch'",
                [],
            )?;
            db.c.execute(
                "DELETE FROM chat_send_windows WHERE sender=?1 OR conversation IN
                    (SELECT id FROM direct_chats WHERE inviter=?1 OR invitee=?1)",
                [policy::OWNER],
            )?;
            db.audit(
                policy::OWNER,
                "Principal.RecoverOwner",
                Some(policy::OWNER),
                "Rotated",
            )
        })?;
        fs::rename(next, self.config.witness_dir.join("owner.token"))?;
        File::open(&self.config.witness_dir)?.sync_all()?;
        Ok(())
    }
    pub(crate) fn authority_available(&self) -> bool {
        !self.sealed
    }

    pub(crate) fn transaction<T>(
        &mut self,
        correlation: &str,
        f: impl FnOnce(&Db<'_>) -> Result<T>,
    ) -> Result<T> {
        require(!self.sealed, "RecoveryRequired", "authority is quarantined")?;
        let tx = self
            .conn
            .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let changes = tx.total_changes();
        let incarnation =
            tx.query_row("SELECT value FROM meta WHERE key='incarnation'", [], |r| {
                r.get(0)
            })?;
        let db = Db {
            c: &tx,
            cfg: &self.config,
            keys: &self.keys,
            correlation,
            incarnation,
        };
        let result = f(&db)?;
        if tx.total_changes() == changes {
            tx.commit()?;
            return Ok(result);
        }
        let head = id("head");
        let previous = db.meta("head")?;
        let path = self.config.witness_dir.join("head");
        tx.execute("UPDATE meta SET value=?1 WHERE key='head'", [&head])?;
        // Never acknowledge a request or cross the host boundary while a witness intent is pending.
        // On restart SQLite can select either side of this one unacknowledged transaction.
        self.sealed = true;
        replace(
            &path,
            &canonical(&json!({"committed": previous, "pending": head})),
        )?;
        tx.commit()?;
        replace(&path, &canonical(&json!({"committed": head})))?;
        self.sealed = false;
        self.changes.notify();
        Ok(result)
    }
}
impl Db<'_> {
    pub fn meta(&self, key: &str) -> Result<String> {
        Ok(self
            .c
            .query_row("SELECT value FROM meta WHERE key=?1", [key], |r| r.get(0))?)
    }
    pub fn find(&self, id: &str) -> Result<Option<Doc>> {
        find(self.c, id)
    }
    pub fn get(&self, id: &str) -> Result<Doc> {
        self.find(id)?
            .ok_or_else(|| err("NotFound", "resource unavailable"))
    }
    pub fn of(&self, id: &str, kind: &str) -> Result<Doc> {
        let d = self.get(id)?;
        require(
            d.kind == kind,
            "InvalidArgument",
            "unexpected resource kind",
        )?;
        Ok(d)
    }
    pub fn resolve(&self, v: &Value) -> Result<Doc> {
        resolve(self.c, v)
    }
    pub fn create(
        &self,
        kind: &str,
        id: &str,
        owner: &str,
        spec: Value,
        body: Value,
    ) -> Result<Doc> {
        let stamp = now();
        self.insert(Doc {
            id: id.into(),
            rev: 1,
            generation: 1,
            kind: kind.into(),
            owner: owner.into(),
            spec,
            body,
            created: stamp.clone(),
            stamp,
        })
    }
    pub fn record(&self, kind: &str, owner: &str, body: Value) -> Result<Doc> {
        self.create(
            kind,
            &id(&kind.to_ascii_lowercase()),
            owner,
            body.clone(),
            body,
        )
    }
    pub fn update(&self, d: &Doc, spec: Value, body: Value) -> Result<Doc> {
        self.get(&d.id)?.cas(&d.version())?;
        self.insert(Doc {
            rev: d.rev + 1,
            generation: d.generation + i64::from(d.spec != spec),
            stamp: now(),
            spec,
            body,
            ..d.clone()
        })
    }
    pub fn status(&self, d: &Doc, body: Value) -> Result<Doc> {
        self.update(d, d.spec.clone(), body)
    }
    fn insert(&self, mut d: Doc) -> Result<Doc> {
        apps::log_tail::redact_status(&d.kind, &mut d.body);
        apps::log_tail::redact_status(&d.kind, &mut d.spec);
        let (schema, version) = match d.kind.as_str() {
            "Task" => ("task", "task_revision"),
            "Run" => ("run", ""),
            "Volume" => ("volume", "resource_version"),
            "VolumeAttachment" => ("volume-attachment", ""),
            "Operation" => ("operation", "operation_revision"),
            "OperationPlan" => ("operation-plan", ""),
            "Effect" => ("effect-record", ""),
            "ExecutionPermit" => ("execution-permit", ""),
            "ApprovalRequest" => ("approval-request", ""),
            "ApprovalDecision" => ("approval-decision", ""),
            "ApprovalUse" => ("approval-use", "resource_version"),
            "Capability" => ("capability-descriptor", ""),
            "ApplicationRelease" => ("application-manifest", ""),
            "ApplicationReleaseSpec" => ("application-release-spec", ""),
            "Revocation" => ("revocation-result", ""),
            _ => ("", ""),
        };
        if !version.is_empty() {
            d.body[version] = json!(d.version())
        }
        if !schema.is_empty() {
            contract(schema, &d.body)?
        }
        self.c.execute("INSERT INTO versions(id,rev,gen,kind,owner,spec,body,created,stamp,event_id,correlation,incarnation)
          VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12)",params![d.id,d.rev,d.generation,d.kind,d.owner,d.spec,d.body,d.created,d.stamp,id("event"),self.correlation,self.incarnation])?;
        Ok(d)
    }
    pub fn audit(
        &self,
        actor: &str,
        method: &str,
        target: Option<&str>,
        decision: &str,
    ) -> Result<()> {
        self.c.execute("INSERT INTO audit(at,actor,method,resource,decision,request) VALUES(?1,?2,?3,?4,?5,?6)",params![now(),actor,method,target,decision,self.correlation])?;
        Ok(())
    }
}

#[cfg(test)]
mod state_lock_tests {
    use super::*;

    #[test]
    fn closing_store_releases_lock_even_if_a_fork_retains_the_file_description() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = Config::local(&dir.path().join("state"));
        Store::init(&cfg).unwrap();
        let store = Store::open(cfg.clone()).unwrap();
        let inherited = store._lock.0.try_clone().unwrap();
        assert!(matches!(Store::open(cfg.clone()), Err(e) if e.0.code == "Conflict"));
        drop(store);
        let reopened = Store::open(cfg.clone()).unwrap();
        drop(inherited);
        assert!(matches!(Store::open(cfg), Err(e) if e.0.code == "Conflict"));
        drop(reopened);
    }
}

use clap::{Args, Parser, Subcommand, ValueEnum};
use psios_api::{
    Client, ClusterController, FlatpakContextQuery, LocalInventoryModel, MAX_SECRET_BYTES,
    NodeCredential, NodeJoinChallengeInput, OciImageCaptureRequest, OciPublisherSignature,
    ResourceRef, SessionModel, SignedClusterJoinOffer, SignedNodeClusterProfile,
    SignedNodeJoinProof, StatusProvider, TaskOutputRequirement, WorkAdmissionMode,
    WorkItemPriority, parse, validate_max_bytes,
};
use psios_core::{Config, DEFAULT_BACKUP_MAX_BYTES, MAX_BACKUP_BYTES};
use serde_json::{Value, json};
use std::{
    fs,
    io::{IsTerminal, Read, Write},
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::Path,
    path::PathBuf,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};
use zeroize::Zeroizing;

/// `println!` panics when stdout is a closed pipe or a full device, which turns an already
/// produced result into exit 101 plus a panic dump. Every other byte this binary writes out
/// goes through `write_all`, so stdout failures now share that one-line-error/exit-1 contract.
macro_rules! emit {
    ($($arg:tt)*) => {{
        let mut out = std::io::stdout().lock();
        out.write_fmt(format_args!($($arg)*))
            .and_then(|()| out.write_all(b"\n"))
            .map_err(|e| format!("cannot write result to stdout: {e}"))
    }};
}

/// Binary results share the `emit!` contract: without an explicit flush, `Stdout`'s
/// line buffering would silently drop small results on a full device or closed pipe.
fn emit_result_bytes(bytes: &[u8]) -> Result<(), String> {
    let mut out = std::io::stdout().lock();
    out.write_all(bytes)
        .and_then(|()| out.flush())
        .map_err(|e| format!("cannot write result to stdout: {e}"))
}

#[path = "psiosctl/conversation.rs"]
mod conversation;
#[path = "shell/mod.rs"]
mod shell;

#[derive(Parser)]
#[command(name = "psiosctl", version, about = "PsiOS local system client")]
struct Opts {
    /// Use the daemon configuration for the socket and owner credential paths.
    #[arg(long, global = true, conflicts_with = "state")]
    config: Option<PathBuf>,
    /// Use an isolated state directory and its sibling witness (same layout as psiosd).
    #[arg(long, global = true)]
    state: Option<PathBuf>,
    /// Connect to the Core socket at this path instead of the configured one.
    #[arg(long, global = true)]
    socket: Option<PathBuf>,
    /// Read the principal credential from this private token file.
    #[arg(long, global = true)]
    token_file: Option<PathBuf>,
    /// Run as this service UID when resolving the local owner credential.
    #[arg(long, global = true)]
    service_uid: Option<u32>,
    #[command(subcommand)]
    cmd: Cmd,
}
#[derive(Subcommand)]
enum Cmd {
    Whoami,
    Capabilities,
    /// Report native boot and mount evidence without contacting the Core daemon.
    NativeStatus,
    /// Serve a paired PsiOS Shell on this machine.
    Shell {
        /// Allow the paired browser to cancel queued or approval-pending Tasks.
        #[arg(long)]
        cancel_pending_tasks: bool,
        /// Allow the paired browser to send plain-text messages through Agent Chat.
        #[arg(long)]
        send_chat: bool,
        /// Allow the paired browser to accept or return pending PsiFlow evidence.
        #[arg(long)]
        review_work_items: bool,
        /// Allow the paired browser to pause and resume Agent sessions at a model boundary.
        #[arg(long)]
        manage_agent_sessions: bool,
        /// Open the file browser for this exact Volume using the paired Core identity.
        #[arg(long, requires = "files_delegation", value_name = "VOLUME_ID")]
        files_volume: Option<String>,
        /// Authorize the configured Volume through this existing Core Delegation.
        #[arg(long, requires = "files_volume", value_name = "DELEGATION_ID")]
        files_delegation: Option<String>,
        /// Allow bounded UTF-8 text previews with a volume.read_chunk delegation.
        #[arg(long, requires = "files_volume")]
        files_preview: bool,
        /// Allow verified downloads from the configured Volume with a volume.read_chunk delegation.
        #[arg(long, requires = "files_volume")]
        files_download: bool,
        /// Allow paired browser submissions for bounded root text edits with volume.write.
        #[arg(long, requires = "files_preview")]
        files_edit: bool,
        /// Allow the paired browser to observe the local resolver with this exact delegation.
        #[arg(long)]
        resolver_delegation: Option<String>,
        /// Allow the paired browser to observe PCI devices with this exact Node delegation.
        #[arg(long, value_name = "DELEGATION_ID")]
        pci_delegation: Option<String>,
        /// Allow the paired browser to observe USB devices with this exact Node delegation.
        #[arg(long, value_name = "DELEGATION_ID")]
        usb_delegation: Option<String>,
        /// Allow the paired browser to read system Flatpak apps through this Node delegation.
        #[arg(long, value_name = "DELEGATION_ID")]
        flatpak_delegation: Option<String>,
        /// Read the static permissions of listed Flatpak apps through a separate Node delegation.
        #[arg(long, requires = "flatpak_delegation", value_name = "DELEGATION_ID")]
        flatpak_context_delegation: Option<String>,
        /// Inspect the installed runtime of a listed Flatpak deployment through a separate Node delegation.
        #[arg(long, requires = "flatpak_delegation", value_name = "DELEGATION_ID")]
        flatpak_runtime_delegation: Option<String>,
        /// Let the paired browser submit application start and stop Tasks with this delegation.
        #[arg(long, value_name = "DELEGATION_ID")]
        application_actions_delegation: Option<String>,
    },
    Status {
        /// Delegation ID that authorizes the system.status call.
        #[arg(long, default_value = "owner-delegation")]
        delegation: String,
    },
    /// Observe the installed runtime of a pinned system Flatpak application.
    FlatpakRuntime {
        /// Full Flatpak application reference to inspect.
        #[arg(value_name = "APP_REF")]
        reference: String,
        /// Expected 64-digit lowercase commit of that deployment.
        #[arg(value_name = "COMMIT")]
        expected_commit: String,
        /// Delegation ID that authorizes this request.
        #[arg(long, value_name = "DELEGATION_ID")]
        delegation: String,
        /// Reuse this key to retrieve the result of the same accepted Task.
        #[arg(long)]
        key: Option<String>,
    },
    /// JSON from a file or stdin (-). Credentials and secrets need not enter shell history.
    Call {
        /// Core method name to call.
        method: String,
        /// JSON request body from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Import, rotate or revoke an explicitly authorized local Secret.
    Secret {
        /// Reuse this client-generated key with the same input after an ambiguous response.
        #[arg(long, global = true)]
        idempotency_key: Option<String>,
        #[command(subcommand)]
        command: SecretCommand,
    },
    /// Renew a completed interval schedule using a JSON request from a file or stdin.
    ScheduleRenew {
        /// JSON schedule renewal request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    Get {
        /// Exact resource ID.
        id: String,
    },
    /// Export the visible history of one conversation into a new private JSON file.
    ConversationExport {
        /// Exact resource ID.
        id: String,
        /// Delegation ID that authorizes this request.
        #[arg(long)]
        delegation: String,
        /// Path of the new private conversation file.
        #[arg(long)]
        output: PathBuf,
    },
    List {
        /// Resource kind to list.
        kind: Option<String>,
        /// Narrow the listing to this exact resource ID.
        #[arg(long)]
        id: Option<String>,
        /// Continue after this cursor from the previous list response.
        #[arg(long, value_name = "CURSOR")]
        cursor: Option<String>,
        /// Maximum number of entries to return (1 to 128).
        #[arg(long, value_parser = clap::value_parser!(u32).range(1..=128))]
        limit: Option<u32>,
    },
    Watch {
        /// Watch cursor JSON returned by the previous page.
        cursor: String,
        /// Wait for new events for 1 to 10000 milliseconds.
        #[arg(long, value_parser = clap::value_parser!(u64).range(1..=10_000))]
        wait_ms: Option<u64>,
    },
    /// Read your confirmed event offset and revision.
    EventOffset {
        /// Event consumer identity.
        consumer: String,
    },
    /// Confirm a processed watch position against the previous confirmed cursor.
    EventAck {
        /// Event consumer identity.
        consumer: String,
        /// Watch cursor JSON returned by the previous page.
        cursor: String,
        /// Previously confirmed cursor required to advance.
        #[arg(long)]
        previous: Option<String>,
        /// Guard the advance with a revision from event-offset.
        #[arg(long, requires = "previous")]
        expected_revision: Option<String>,
    },
    /// List confirmed event consumer revisions.
    EventOffsets {
        /// Revoked principal ID for local-owner maintenance.
        #[arg(long)]
        owner: Option<String>,
        /// Return entries after this consumer ID.
        #[arg(long)]
        after: Option<String>,
        /// Maximum number of entries to return.
        #[arg(long)]
        limit: Option<u32>,
    },
    /// Remove the exact confirmed event offset revision.
    EventOffsetDelete {
        /// Event consumer identity.
        consumer: String,
        /// Revision that must still match before the advance.
        #[arg(long)]
        expected_revision: String,
        /// Revoked principal ID for local-owner maintenance.
        #[arg(long)]
        owner: Option<String>,
    },
    /// Read a host-enrolled spare network link.
    NetworkLink {
        /// Exact resource ID.
        id: String,
    },
    /// Request a local confirmation challenge for an exact trial.
    NetworkTrialConfirmation {
        /// Network trial operation ID.
        operation: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
    },
    /// Confirm a trial with the challenge JSON from a file or stdin.
    NetworkTrialConfirm {
        /// Network trial operation ID.
        operation: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
        /// Challenge JSON from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Request immediate rollback of an exact active trial.
    NetworkTrialRollback {
        /// Network trial operation ID.
        operation: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
    },
    /// Manage a local Project and its members.
    Project {
        #[command(subcommand)]
        command: ProjectCommand,
    },
    /// Manage a Project milestone and its grouped WorkItems.
    Milestone {
        #[command(subcommand)]
        command: MilestoneCommand,
    },
    /// Manage an assigned WorkItem and review actual Task results.
    WorkItem {
        #[command(subcommand)]
        command: WorkItemCommand,
    },
    /// Read unacknowledged signals from a mailbox, optionally waiting for delivery.
    Inbox {
        /// Exact resource ID.
        id: String,
        /// Maximum number of signals to return.
        #[arg(long)]
        limit: Option<u32>,
        /// Wait for new signals for 1 to 10000 milliseconds.
        #[arg(long, value_parser = clap::value_parser!(u64).range(1..=10_000))]
        wait_ms: Option<u64>,
    },
    /// Acknowledge processed signals and return the mailbox reference.
    InboxAck {
        /// Mailbox ID from the inbox request.
        mailbox: String,
        /// Use the acked value from the page you read.
        #[arg(long, value_name = "N")]
        previous: u32,
        /// Confirm through the signal.seq of the last signal you processed, inclusive.
        #[arg(long, value_name = "N")]
        through: u32,
    },
    Submit {
        /// Tool name to submit.
        tool: String,
        /// Client-generated idempotency key for this request.
        #[arg(long)]
        key: String,
        /// Delegation ID that authorizes this request.
        #[arg(long, default_value = "owner-delegation")]
        delegation: String,
        /// JSON array of producing Task IDs and required output digests.
        #[arg(long, value_name = "FILE")]
        requires: Option<String>,
        /// Task request JSON from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    Wait {
        /// Exact resource ID.
        id: String,
        /// Seconds to wait for the Task, up to the daemon limit.
        #[arg(long, default_value_t = 30)]
        seconds: u64,
    },
    /// Show durable Task admission usage for this principal.
    TaskAdmission {
        /// Include this principal's retained Task preparation usage.
        #[arg(long)]
        include_preparations: bool,
    },
    /// Discard the exact prepared request in a JSON file or stdin.
    TaskDiscardPreparation {
        /// Prepared request JSON from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Read one page of a Task's execution history in revision order.
    TaskHistory {
        /// Task ID to inspect.
        id: String,
        /// Maximum revisions per page, from 1 to 128 (default 32).
        #[arg(long, value_name = "N", value_parser = clap::value_parser!(u32).range(1..=128))]
        limit: Option<u32>,
        /// Start after this revision. Use the previous page's next_after_version.
        #[arg(long, value_name = "REV")]
        after_version: Option<String>,
        /// Last revision to include. Reuse the first page's through_version to keep the upper bound fixed.
        #[arg(long, value_name = "REV")]
        through_version: Option<String>,
    },
    /// Read a Task's available result references and status.
    TaskResults {
        /// Exact resource ID.
        id: String,
    },
    /// Preview reclamation for exact Task references in a JSON file or stdin.
    TaskResultEvictionPlan {
        /// JSON eviction request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// List unpinned result candidates using a JSON query from a file or stdin.
    TaskResultEvictionCandidates {
        /// JSON eviction query from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Apply a result-eviction plan from a JSON file or stdin.
    TaskResultEvictionApply {
        /// JSON eviction plan from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Admit an explicitly delayed result-eviction plan from a file or stdin.
    TaskResultEvictionSchedule {
        /// JSON delayed eviction plan from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Show a result-eviction schedule and its current revision.
    TaskResultEvictionScheduleGet {
        /// Exact resource ID.
        id: String,
    },
    /// Cancel a result-eviction schedule using its exact pending revision.
    TaskResultEvictionScheduleCancel {
        /// Exact resource ID.
        id: String,
        /// Exact pending schedule revision.
        revision: String,
    },
    /// Verify and write stored bytes for an Artifact reference from a file or stdin.
    Artifact {
        /// JSON Artifact ResourceRef from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
        /// Read at most this many Artifact bytes (1 or more; default 8 MiB).
        #[arg(long, default_value_t = 8 * 1024 * 1024, value_parser = clap::builder::RangedU64ValueParser::<usize>::new().range(1..))]
        max_bytes: usize,
    },
    /// Write a verified file from an exact Volume revision to stdout.
    VolumeRead {
        /// Relative path within the authorized Volume.
        path: String,
        /// Volume ID.
        #[arg(long)]
        volume: String,
        /// Exact Volume revision that must still match when the file is read.
        #[arg(long)]
        revision: String,
        /// Delegation ID that authorizes this request.
        #[arg(long)]
        delegation: String,
        /// Maximum file size in bytes. Supports up to 393216 bytes.
        #[arg(long, default_value_t = 96 * 1024)]
        max_bytes: usize,
    },
    /// Stage, verify and publish a local file as an opaque Artifact.
    ArtifactUpload {
        /// Local regular file to stage and verify as the Artifact.
        source: PathBuf,
        /// Reuse the same key and source to resume a previous attempt.
        #[arg(long)]
        key: String,
        /// Media type recorded for the upload.
        #[arg(long, default_value = "application/octet-stream")]
        declared_media_type: String,
        /// Upload lifetime in seconds accepted by the ingress profile.
        #[arg(long, default_value_t = 600, value_parser = clap::value_parser!(u32).range(5..=3600))]
        ttl_seconds: u32,
        /// Exact upload Delegation ResourceRef JSON file.
        #[arg(long)]
        delegation_ref: Option<String>,
    },
    /// Prepare a bounded key for the supplied upload metadata.
    ArtifactPrepareUpload {
        /// JSON upload metadata from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Show upload staging, retained bytes and durable receipt capacity.
    ArtifactUploadCapacity,
    /// Register an Ed25519 public key for an existing publisher principal.
    ArtifactPublisherKeyRegister {
        /// Publisher principal ID.
        principal_id: String,
        /// Standard Base64 of exactly 32 raw public key bytes.
        #[arg(long)]
        public_key_base64: String,
    },
    /// Revoke a publisher key at its current resource revision.
    ArtifactPublisherKeyRevoke {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
        /// Human-readable reason recorded with this action.
        #[arg(long)]
        reason: String,
    },
    /// Prepare a Task to install an uploaded OCI declaration.
    ArtifactPrepareInstall {
        /// Client-generated idempotency key for this request.
        #[arg(long)]
        key: String,
        /// Delegation ID that authorizes this request.
        #[arg(long)]
        delegation: String,
        /// Optional RFC 3339 deadline for the prepared Task.
        #[arg(long)]
        deadline_at: Option<String>,
        /// JSON file containing key_ref and signature_base64.
        #[arg(long, value_name = "FILE")]
        signature: Option<PathBuf>,
        /// JSON Artifact ResourceRef from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Prepare a Task to stage an uploaded OCI declaration for an existing application.
    ArtifactPrepareRelease {
        /// JSON Application ResourceRef from a file.
        #[arg(long, value_name = "FILE")]
        application: String,
        /// Client-generated idempotency key for this request.
        #[arg(long)]
        key: String,
        /// Delegation ID that authorizes this request.
        #[arg(long)]
        delegation: String,
        /// Optional RFC 3339 deadline for the prepared Task.
        #[arg(long)]
        deadline_at: Option<String>,
        /// JSON file containing key_ref and signature_base64.
        #[arg(long, value_name = "FILE")]
        signature: Option<PathBuf>,
        /// JSON Artifact ResourceRef from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Prepare a single-copy local volume clone. Submit and approve it separately.
    VolumePrepareClone {
        /// Name of the cloned Volume.
        #[arg(long)]
        name: String,
        /// Client-generated idempotency key for this request.
        #[arg(long)]
        key: String,
        /// Delegation ID that authorizes this request.
        #[arg(long)]
        delegation: String,
        /// Optional RFC 3339 deadline for the prepared Task.
        #[arg(long)]
        deadline_at: Option<String>,
        /// JSON source Volume ResourceRef from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Prepare a Task to capture a local OCI image. Submit and approve it separately.
    ApplicationPrepareImageCapture {
        /// Full SHA-256 configuration digest of the local image.
        #[arg(long)]
        image_id: String,
        /// Identity of the configured local Docker Engine.
        #[arg(long)]
        engine_id: String,
        /// Maximum archive bytes for the approved Task, 1 to 134217728 (128 MiB); default 8 MiB.
        #[arg(long, value_parser = clap::value_parser!(u32).range(1..=128 * 1024 * 1024))]
        max_archive_bytes: Option<u32>,
        /// Client-generated idempotency key for this request.
        #[arg(long)]
        key: String,
        /// Delegation ID that authorizes this request.
        #[arg(long)]
        delegation: String,
        /// Optional RFC 3339 deadline for the prepared Task.
        #[arg(long)]
        deadline_at: Option<String>,
    },
    /// Prepare the Task to restore a signed release image. Submit and approve it separately.
    ApplicationPrepareImageRestore {
        /// Client-generated idempotency key for this request.
        #[arg(long)]
        key: String,
        /// Delegation ID that authorizes this request.
        #[arg(long)]
        delegation: String,
        /// Optional RFC 3339 deadline for the prepared Task.
        #[arg(long)]
        deadline_at: Option<String>,
        /// JSON with application_ref, release_ref, image_archive_ref, publisher_key_ref and expected_engine_id.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Prepare a read-only inspection of an unresolved image restore operation.
    ApplicationPrepareImageRestoreInspection {
        /// Client-generated idempotency key for this request.
        #[arg(long)]
        key: String,
        /// Delegation ID that authorizes this request.
        #[arg(long)]
        delegation: String,
        /// Optional RFC 3339 deadline for the prepared Task.
        #[arg(long)]
        deadline_at: Option<String>,
        /// JSON ResourceRef for the original Operation, from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Prepare removal of a verified stopped OCI container. Submit and approve separately.
    ApplicationPrepareStopContinuation {
        /// Client-generated idempotency key for this request.
        #[arg(long)]
        key: String,
        /// Delegation ID that authorizes this request.
        #[arg(long)]
        delegation: String,
        /// Optional RFC 3339 deadline for the prepared Task.
        #[arg(long)]
        deadline_at: Option<String>,
        /// JSON with application_ref, operation_ref and evidence_ref, from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// List the selected, staged, previous and retired releases of an application.
    ApplicationReleases {
        /// Exact resource ID.
        id: String,
        /// Continue after this release cursor.
        #[arg(long)]
        cursor: Option<String>,
        /// Maximum number of entries to return.
        #[arg(long)]
        limit: Option<u32>,
    },
    /// Repair the Artifact from a previously exported, verified JSON file.
    ArtifactRepair {
        /// Previously exported and verified Artifact JSON file.
        source: PathBuf,
        /// JSON Artifact ResourceRef from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
        /// Read at most this many Artifact bytes (1 or more; default 8 MiB).
        #[arg(long, default_value_t = 8 * 1024 * 1024, value_parser = clap::value_parser!(u64).range(1..))]
        max_bytes: u64,
    },
    /// Verify and record the availability of a settled Task's pinned results.
    TaskVerifyResults {
        /// Exact resource ID.
        id: String,
        /// Current task_revision returned by Task.Get.
        #[arg(long)]
        revision: String,
        /// Cap bytes read from SQLite (1 to 67108864; default 8 MiB).
        #[arg(long, value_parser = clap::value_parser!(u64).range(1..=64 * 1024 * 1024))]
        max_bytes: Option<u64>,
    },
    /// Release a settled read-only Task's verified unavailable results.
    TaskAbandonResults {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
        /// Human-readable reason recorded with this action.
        #[arg(long)]
        reason: String,
    },
    /// Release a damaged upload by its immutable Artifact reference.
    ArtifactAbandonUpload {
        /// Human-readable reason recorded with this action.
        #[arg(long)]
        reason: String,
        /// JSON Artifact ResourceRef from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Export a verified backup to a new directory under a private parent.
    BackupExport {
        /// Directory in a private parent for the new backup export.
        #[arg(long, value_name = "DIRECTORY")]
        output: PathBuf,
        /// JSON Backup ResourceRef from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
        /// Maximum total payload bytes to download.
        #[arg(long, default_value_t = DEFAULT_BACKUP_MAX_BYTES, value_parser = clap::value_parser!(u64).range(1..=MAX_BACKUP_BYTES))]
        max_bytes: u64,
        /// Keep and resume a private staged export for this output path and reference.
        #[arg(long)]
        resume: bool,
    },
    Agent {
        /// Client-generated idempotency key for this request.
        #[arg(long)]
        key: String,
        /// Delegation ID that authorizes this request.
        #[arg(long)]
        delegation: String,
    },
    /// Process one durable model turn with the local node inventory provider.
    ModelStep {
        /// Model Session ID.
        session: String,
        /// Client-generated idempotency key for this request.
        #[arg(long)]
        key: String,
        /// Existing private directory for a pending decision or failure report.
        #[arg(long)]
        decision_dir: Option<PathBuf>,
        /// Read the local inference JSON configuration file (use - for stdin).
        #[arg(long, value_name = "CONFIG_FILE")]
        local_model: Option<String>,
    },
    /// Serve opted-in sessions for a pinned model using a private journal.
    ModelWorker {
        /// Local file containing the exact ResourceRef returned by Model.Register.
        model: String,
        /// Existing private directory for pending worker decisions.
        #[arg(long)]
        decision_dir: PathBuf,
        /// Read the local inference JSON configuration file (use - for stdin).
        #[arg(long, value_name = "CONFIG_FILE")]
        local_model: Option<String>,
        /// Wait up to this many milliseconds for a pending decision.
        #[arg(long, default_value_t = 10_000, value_parser = clap::value_parser!(u64).range(1..=10_000))]
        wait_ms: u64,
        /// Process at most one model turn and print its receipt or an empty queue.
        #[arg(long)]
        once: bool,
    },
    /// Continue a Session on a model already authorized when the Session opened.
    SessionUseFallback {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
        /// JSON Model ResourceRef from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Pause a Session immediately or when its current Task settles.
    SessionPause {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
        /// Human-readable reason recorded with this action.
        #[arg(long)]
        reason: String,
    },
    /// Resume an operator-paused Session or recoverable model or tool content failure.
    SessionResume {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
    },
    /// Show model calls, lease-time charges, and provider-reported tokens for a Session.
    SessionModelUsage {
        /// Exact resource ID.
        id: String,
    },
    /// Wait for a Session to pause, finish, or advance past a selected revision.
    SessionWait {
        /// Exact resource ID.
        id: String,
        /// Return entries after this model version.
        #[arg(long)]
        after_version: Option<String>,
        /// Wait up to this many milliseconds for a model pause.
        #[arg(long, default_value_t = 5_000, value_parser = clap::value_parser!(u32).range(1..=10_000))]
        wait_ms: u32,
    },
    Node,
    /// Manage this Node's local signing credential.
    NodeCredential {
        #[command(subcommand)]
        command: NodeCredentialCommand,
    },
    /// Verify a peer Node's signature against an independently pinned credential.
    ClusterJoinChallenge {
        #[command(subcommand)]
        command: JoinChallengeCommand,
    },
    /// Manage the local opt-in Cluster controller and its Node key binding.
    ClusterController {
        #[command(subcommand)]
        command: ClusterControllerCommand,
    },
    /// Enroll or withdraw a locally recorded Cluster member.
    ClusterMember {
        #[command(subcommand)]
        command: ClusterMemberCommand,
    },
    /// Read the state of a specifically authorized enrolled block device.
    BlockDevice {
        /// Exact resource ID.
        id: String,
    },
    /// Retire an exact block enrollment revision as the local owner.
    BlockDeviceRetire {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
    },
    /// Show the local work admission mode and accepted work counts.
    NodeWorkAdmission,
    /// Change the exact local work admission revision as the local owner.
    NodeWorkAdmissionSet {
        /// Exact Node work admission revision.
        revision: String,
        /// Admission mode to apply, for example draining.
        #[arg(value_enum)]
        mode: WorkAdmissionCommandMode,
        /// Operator-visible reason for this admission change.
        reason: String,
    },
    /// Inspect exact queued work, holds and leases at the observed admission revision.
    NodeWorkAdmissionBlockers {
        /// Exact Node work admission revision.
        revision: String,
        /// Maximum number of blockers to return.
        #[arg(long)]
        limit: Option<u32>,
    },
    /// Observe Core work at a draining revision, optionally waiting for it to clear.
    NodeWorkAdmissionQuiescence {
        /// Exact Node work admission revision.
        revision: String,
        /// Maximum number of blockers to return.
        #[arg(long)]
        limit: Option<u32>,
        /// Wait up to this many milliseconds for quiescence.
        #[arg(long, value_parser = clap::value_parser!(u32).range(1..=10_000))]
        wait_ms: Option<u32>,
    },
    Validate {
        /// Contract kind to validate, for example dataset-record.
        contract: String,
        /// Contract document JSON from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
}
#[derive(Clone, Copy, ValueEnum)]
enum WorkAdmissionCommandMode {
    Open,
    Draining,
}

#[derive(Subcommand)]
enum NodeCredentialCommand {
    Get,
    /// Generate the first key or replace the exact current revision.
    Rotate {
        /// Expected current credential revision, omitted only for the first key.
        #[arg(long)]
        revision: Option<String>,
    },
    Revoke {
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
    },
    /// Sign a challenge JSON received from the controller.
    Prove {
        /// Node proof request JSON from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Verify the pinned controller before signing the offer as this Node.
    ProveFromCluster(ClusterOfferFiles),
    /// Sign the Node API and platform profile after verifying a Cluster offer.
    ProfileFromCluster(ClusterOfferFiles),
}

#[derive(Args)]
struct ClusterOfferFiles {
    /// Cluster offer JSON from a file or stdin.
    #[arg(default_value = "-")]
    file: String,
    /// Signed Cluster resource JSON from a file or stdin (-).
    #[arg(long)]
    cluster: String,
    /// Controller public credential JSON from a file or stdin (-).
    #[arg(long)]
    controller_key: String,
}

impl ClusterOfferFiles {
    fn read(
        &self,
    ) -> Result<
        (SignedClusterJoinOffer, ClusterController, NodeCredential),
        Box<dyn std::error::Error>,
    > {
        let paths = [&self.file, &self.cluster, &self.controller_key];
        if paths
            .into_iter()
            .filter(|value| value.as_str() == "-")
            .count()
            > 1
        {
            return Err("only one Cluster offer input can read standard input".into());
        }
        Ok((
            serde_json::from_value(input(&self.file)?)?,
            serde_json::from_value(input(&self.cluster)?)?,
            serde_json::from_value(input(&self.controller_key)?)?,
        ))
    }
}

#[derive(Subcommand)]
enum JoinChallengeCommand {
    /// Read the trusted public credential JSON and issue a scoped challenge.
    Prepare {
        /// JSON challenge preparation request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
        /// Seconds the challenge remains valid.
        #[arg(long, default_value_t = 60, value_parser = clap::value_parser!(u32).range(1..=120))]
        ttl_seconds: u32,
        /// Scope the challenge to this exact controller response JSON.
        #[arg(long, value_name = "CONTROLLER_JSON")]
        controller: Option<String>,
    },
    Get {
        /// Exact resource ID.
        id: String,
    },
    /// Verify a signed response against the original challenge JSON.
    Confirm {
        /// Challenge reference JSON from a file or stdin (-).
        #[arg(long)]
        challenge: String,
        /// JSON proof from a file or stdin (-).
        #[arg(long, default_value = "-")]
        proof: String,
    },
    /// Cancel the exact pending challenge from its original JSON.
    Cancel {
        /// JSON challenge cancellation request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Sign the exact pending challenge with the controller's current key.
    Attest {
        /// JSON peer attestation request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Validate both signatures and persist an authenticated join receipt.
    ConfirmOffer {
        /// Signed join offer JSON from a file or stdin (-).
        #[arg(long)]
        offer: String,
        /// JSON proof from a file or stdin (-).
        #[arg(long, default_value = "-")]
        proof: String,
    },
    /// Export both signatures and their historical credential bindings.
    Evidence {
        /// JSON challenge evidence request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
}

#[derive(Subcommand)]
enum ClusterControllerCommand {
    Get,
    /// Initialize with the current local Node credential JSON.
    Initialize {
        /// JSON controller initialization request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Replace the binding using its current response and the new Node credential.
    Rebind {
        /// Controller ID authorized for this action.
        #[arg(long)]
        controller: String,
        /// Node credential JSON from a file or stdin (-).
        #[arg(long, default_value = "-")]
        credential: String,
    },
}

#[derive(Subcommand)]
enum ClusterMemberCommand {
    /// Enroll using the active controller and an authenticated confirmation receipt.
    Enroll {
        /// Controller ID authorized for this action.
        #[arg(long)]
        controller: String,
        /// Authenticated confirmation receipt JSON from a file or stdin (-).
        #[arg(long, default_value = "-")]
        confirmation: String,
    },
    Get {
        /// Exact resource ID.
        id: String,
    },
    /// List visible membership records with an optional page position.
    List {
        /// Return entries after this ID.
        #[arg(long)]
        after_id: Option<String>,
        /// Maximum number of entries to return.
        #[arg(long, value_parser = clap::value_parser!(u32).range(1..=32))]
        limit: Option<u32>,
    },
    /// Withdraw the exact joining Member revision.
    Withdraw {
        /// JSON member withdrawal request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Export the retained signature and join evidence for the exact Member revision.
    CompatibilityEvidence {
        /// JSON member compatibility request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Verify and record the signed API and platform observation.
    RecordCompatibility {
        /// Member ID authorized for this action.
        #[arg(long)]
        member: String,
        /// Controller ID authorized for this action.
        #[arg(long)]
        controller: String,
        /// Authenticated confirmation receipt JSON from a file or stdin (-).
        #[arg(long)]
        confirmation: String,
        /// Node API and platform profile JSON from a file or stdin (-).
        #[arg(long, default_value = "-")]
        profile: String,
    },
}

#[derive(Subcommand)]
enum SecretCommand {
    /// Import UTF-8 bytes from a private file or piped standard input.
    Put {
        /// Secret name to import or replace.
        name: String,
        /// Secret value bytes from a private file or stdin (-).
        #[arg(long, default_value = "-")]
        value_file: PathBuf,
    },
    /// Replace one exact active Secret revision.
    Rotate {
        /// Exact resource ID.
        id: String,
        /// Reject the rotation unless the Secret is still at this revision.
        #[arg(long)]
        revision: String,
        /// Secret value bytes from a private file or stdin (-).
        #[arg(long, default_value = "-")]
        value_file: PathBuf,
    },
    /// Revoke one exact Secret revision.
    Revoke {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
    },
}

#[derive(Subcommand)]
enum ProjectCommand {
    /// Create a Project using a JSON declaration from a file or stdin.
    Create {
        /// JSON project creation request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    Get {
        /// Exact resource ID.
        id: String,
    },
    /// List projects for which you have active membership and an exact read grant.
    List {
        /// Return entries after this ID.
        #[arg(long)]
        after_id: Option<String>,
        /// Maximum number of entries to return.
        #[arg(long)]
        limit: Option<u32>,
    },
    /// Set a member's role by revision. Supply a null role to remove a member.
    SetMember {
        /// JSON project membership request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
}

#[derive(Subcommand)]
enum MilestoneCommand {
    /// Create a milestone from a JSON declaration on stdin or in a file.
    Create {
        /// JSON milestone creation request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    Get {
        /// Exact resource ID.
        id: String,
    },
    List {
        /// Exact Project ID.
        project_id: String,
        /// Return entries after this ID.
        #[arg(long)]
        after_id: Option<String>,
        /// Maximum number of entries to return.
        #[arg(long)]
        limit: Option<u32>,
    },
    /// Accept the milestone once all grouped WorkItems are closed.
    Close {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
    },
    /// End the milestone without accepting its WorkItems.
    Abandon {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
        /// Human-readable reason recorded with this action.
        #[arg(long)]
        reason: String,
    },
}

#[derive(Subcommand)]
enum WorkItemCommand {
    /// Create an assigned WorkItem using a JSON declaration from a file or stdin.
    Create {
        /// JSON WorkItem creation request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    Get {
        /// Exact resource ID.
        id: String,
    },
    /// Read a fixed ascending page of immutable WorkItem revisions.
    History {
        /// Exact resource ID.
        id: String,
        /// Continue after this history cursor.
        #[arg(long)]
        cursor: Option<String>,
        /// Maximum number of entries to return.
        #[arg(long)]
        limit: Option<u32>,
    },
    /// Read a historical revision from its exact JSON reference on stdin or in a file.
    Revision {
        /// JSON WorkItem revision request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// List the direct children of this work item.
    Children {
        /// Exact resource ID.
        id: String,
        /// Return entries after this ID.
        #[arg(long)]
        after_id: Option<String>,
        /// Maximum number of entries to return.
        #[arg(long)]
        limit: Option<u32>,
    },
    /// List work assigned to you using a JSON Project query on stdin or in a file.
    Assigned {
        /// JSON query for assigned WorkItems from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    List {
        /// Exact Project ID.
        project_id: String,
        /// Return entries after this ID.
        #[arg(long)]
        after_id: Option<String>,
        /// Maximum number of entries to return.
        #[arg(long)]
        limit: Option<u32>,
    },
    /// Submit exact Task and Artifact references from a JSON file or stdin.
    SubmitEvidence {
        /// JSON WorkItem evidence request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    Review {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
        /// Review decision to record.
        #[arg(value_enum)]
        decision: ReviewDecision,
        /// Exact review Signal reference from a JSON file or stdin.
        #[arg(long)]
        request_signal: Option<String>,
    },
    /// Send the current pending WorkItem reference from a JSON file or stdin.
    RequestReview {
        /// Review mailbox that should receive the request.
        mailbox: String,
        /// Client-generated idempotency key for this request.
        #[arg(long)]
        key: String,
        /// JSON review request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    /// Fetch a committed reply for an exact review Signal reference.
    ReviewReceipt {
        /// JSON review receipt request from a file or stdin.
        #[arg(default_value = "-")]
        file: String,
    },
    Close {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
    },
    /// Assign an unsubmitted work item to a scoped contributor.
    Reassign {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
        /// Principal to receive the WorkItem.
        assignee: String,
    },
    /// Change the priority of a ready work item at its current revision.
    Reprioritize {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
        /// New WorkItem priority.
        #[arg(value_enum)]
        priority: PriorityInput,
    },
    /// End open work with a recorded reason.
    Abandon {
        /// Exact resource ID.
        id: String,
        /// Reject the change unless the resource is still at this revision.
        #[arg(long)]
        revision: String,
        /// Human-readable reason recorded with this action.
        #[arg(long)]
        reason: String,
    },
}

#[derive(Clone, Copy, ValueEnum)]
enum ReviewDecision {
    Accept,
    Reject,
}

#[derive(Clone, Copy, ValueEnum)]
enum PriorityInput {
    Low,
    Normal,
    High,
    Urgent,
}

impl From<PriorityInput> for WorkItemPriority {
    fn from(priority: PriorityInput) -> Self {
        match priority {
            PriorityInput::Low => Self::Low,
            PriorityInput::Normal => Self::Normal,
            PriorityInput::High => Self::High,
            PriorityInput::Urgent => Self::Urgent,
        }
    }
}

fn input(path: &str) -> Result<Value, Box<dyn std::error::Error>> {
    if path == "-" {
        read_json(std::io::stdin(), "JSON input from stdin")
    } else {
        let file = fs::OpenOptions::new()
            .read(true)
            .custom_flags(rustix::fs::OFlags::NONBLOCK.bits() as i32)
            .open(path)
            .map_err(|e| format!("cannot read JSON input {path:?}: {e}"))?;
        let metadata = file
            .metadata()
            .map_err(|e| format!("cannot read JSON input {path:?}: {e}"))?;
        if !metadata.is_file() {
            return Err(format!("JSON input must be a regular file: {path:?}").into());
        }
        read_json(file, &format!("JSON input {path:?}"))
    }
}

fn read_json(reader: impl Read, source: &str) -> Result<Value, Box<dyn std::error::Error>> {
    let mut bytes = vec![];
    reader
        .take(psios_api::MAX_FRAME as u64 + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() > psios_api::MAX_FRAME {
        return Err(format!(
            "InvalidArgument: input exceeds frame limit: {source} has at least {} bytes (limit {})",
            bytes.len(),
            psios_api::MAX_FRAME
        )
        .into());
    }
    parse(&bytes).map_err(|e| format!("{e} in {source}").into())
}

fn secret_input(path: &Path) -> Result<Zeroizing<String>, Box<dyn std::error::Error>> {
    let limit = MAX_SECRET_BYTES as u64 + 1;
    let mut bytes = Zeroizing::new(Vec::new());
    if path == Path::new("-") {
        let input = std::io::stdin();
        if input.is_terminal() {
            return Err("secret input requires a pipe or a private value file".into());
        }
        input.take(limit).read_to_end(&mut bytes)?;
    } else {
        use rustix::fs::OFlags;
        let file = fs::OpenOptions::new()
            .read(true)
            .custom_flags((OFlags::NOFOLLOW | OFlags::NONBLOCK).bits() as i32)
            .open(path)
            .map_err(|e| format!("cannot read secret value file {path:?}: {e}"))?;
        let metadata = file
            .metadata()
            .map_err(|e| format!("cannot read secret value file {path:?}: {e}"))?;
        if !metadata.is_file()
            || metadata.uid() != rustix::process::geteuid().as_raw()
            || metadata.mode() & 0o077 != 0
        {
            return Err(format!(
                "expected a private regular secret value file owned by the caller: {path:?}"
            )
            .into());
        }
        // The opened descriptor is a regular file, so its length is exact and lets the
        // rejection name the real size instead of the read bound.
        let size = metadata.len();
        if !(1..=MAX_SECRET_BYTES as u64).contains(&size) {
            return Err(format!(
                "secret value file {path:?} is {size} bytes, outside the 1..={MAX_SECRET_BYTES}-byte limit"
            )
            .into());
        }
        file.take(limit).read_to_end(&mut bytes)?;
    }
    if !(1..=MAX_SECRET_BYTES).contains(&bytes.len()) {
        // stdin is read only up to the limit plus one byte, so an over-limit read is a lower bound.
        let size = bytes.len();
        let qualifier = if size > MAX_SECRET_BYTES {
            "at least "
        } else {
            ""
        };
        return Err(format!(
            "secret input is {qualifier}{size} bytes, outside the 1..={MAX_SECRET_BYTES}-byte limit"
        )
        .into());
    }
    let value = std::str::from_utf8(&bytes).map_err(|_| "secret input must be valid UTF-8")?;
    Ok(Zeroizing::new(value.to_owned()))
}

/// Open an artifact payload without blocking on a FIFO that has no writer and
/// reject anything whose opened descriptor is not a regular file. The metadata
/// comes from the descriptor itself, so a path swapped after the open cannot
/// turn a directory or device into an accepted payload.
fn artifact_source(path: &Path) -> Result<fs::File, Box<dyn std::error::Error>> {
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(rustix::fs::OFlags::NONBLOCK.bits() as i32)
        .open(path)
        .map_err(|e| format!("cannot read artifact source {path:?}: {e}"))?;
    let metadata = file
        .metadata()
        .map_err(|e| format!("cannot read artifact source {path:?}: {e}"))?;
    if !metadata.is_file() {
        return Err(format!("artifact source must be a regular file: {path:?}").into());
    }
    Ok(file)
}

fn detached_signature(path: &Path) -> Result<OciPublisherSignature, Box<dyn std::error::Error>> {
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(rustix::fs::OFlags::NONBLOCK.bits() as i32)
        .open(path)
        .map_err(|e| format!("cannot read publisher signature file {path:?}: {e}"))?;
    let metadata = file
        .metadata()
        .map_err(|e| format!("cannot read publisher signature file {path:?}: {e}"))?;
    if !metadata.is_file() {
        return Err(format!("expected a regular publisher signature file: {path:?}").into());
    }
    serde_json::from_value(read_json(
        file,
        &format!("publisher signature file {path:?}"),
    )?)
    .map_err(|_| "expected publisher signature fields key_ref and signature_base64".into())
}

fn model_provider(
    path: Option<&str>,
    expected_model: Option<&ResourceRef>,
) -> Result<Box<dyn SessionModel>, Box<dyn std::error::Error>> {
    if let Some(path) = path {
        let model: LocalInventoryModel = serde_json::from_value(input(path)?)?;
        model.validate()?;
        if expected_model.is_some_and(|reference| model.model_ref != *reference) {
            return Err(
                "local inference configuration must name the worker's Model revision".into(),
            );
        }
        Ok(Box::new(model))
    } else {
        Ok(Box::new(psios_api::NodeSurvey))
    }
}

fn model_worker(
    client: &Client,
    model: &ResourceRef,
    provider: &dyn SessionModel,
    dir: &Path,
    wait: Duration,
    once: bool,
) -> Result<(), Box<dyn std::error::Error>> {
    let stop = Arc::new(AtomicBool::new(false));
    signal_hook::flag::register(signal_hook::consts::SIGTERM, stop.clone())?;
    signal_hook::flag::register(signal_hook::consts::SIGINT, stop.clone())?;
    while !stop.load(Ordering::Acquire) {
        let key = psios_api::id("provider");
        let result = client.model_next_durable(model, &key, provider, dir, wait);
        if once {
            emit!("{}", result?.unwrap_or_else(|| json!({"available":false})))?;
            break;
        }
        match result {
            Ok(Some(receipt)) => emit!("{receipt}")?,
            Ok(None) => {}
            Err(e)
                if e.retryable
                    || matches!(
                        e.code.as_str(),
                        "Fenced" | "OutcomeUnknown" | "DependencyUnavailable" | "DeadlineExceeded"
                    ) =>
            {
                // Same contract as `main`: a retry note that cannot reach stderr must not turn
                // an already handled, retryable error into a panic (exit 101) inside the loop.
                let _ = writeln!(std::io::stderr(), "model worker: {}", e.code);
                std::thread::sleep(Duration::from_secs(1));
            }
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

fn run() -> Result<(), Box<dyn std::error::Error>> {
    let o = match Opts::try_parse() {
        Ok(o) => o,
        // Help and version text is a result written to stdout; a failed write must not be
        // reported as success like clap's default `exit(0)` would.
        Err(e)
            if matches!(
                e.kind(),
                clap::error::ErrorKind::DisplayHelp | clap::error::ErrorKind::DisplayVersion
            ) =>
        {
            e.print()
                .map_err(|err| format!("cannot write result to stdout: {err}"))?;
            return Ok(());
        }
        Err(e) => e.exit(),
    };
    match &o.cmd {
        Cmd::Validate { contract, file } => {
            psios_api::contract(contract, &input(file)?)?;
            emit!("valid")?;
            return Ok(());
        }
        Cmd::NativeStatus => {
            emit!(
                "{}",
                serde_json::to_string_pretty(&psios_core::native_status()?)?
            )?;
            return Ok(());
        }
        // Report an out-of-range bound before resolving credentials so a pure
        // argument error is never masked by a missing or invalid token file.
        Cmd::VolumeRead { max_bytes, .. } => validate_max_bytes(*max_bytes)?,
        _ => {}
    }
    // An explicit --state names a directory, not a config file. Without this check a regular
    // file (or a file used as a parent) surfaces as a missing witness credential or as
    // api.sock "Not a directory", neither of which names the option the operator set.
    if let Some(state) = o.state.as_deref() {
        let invalid = || {
            psios_core::err(
                "InvalidArgument",
                format!("--state must be a directory: {state:?}"),
            )
        };
        match fs::metadata(state) {
            Ok(metadata) if !metadata.is_dir() => return Err(invalid().into()),
            Ok(_) => {}
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) if error.kind() == std::io::ErrorKind::NotADirectory => {
                return Err(invalid().into());
            }
            Err(error) => {
                return Err(psios_core::err(
                    "StorageUnavailable",
                    format!("cannot inspect state directory {state:?}: {error}"),
                )
                .into());
            }
        }
    }
    // A caller that supplies a standalone socket is independent of the installed site.
    let cfg = if o.socket.is_some() && o.config.is_none() && o.state.is_none() {
        Config::default()
    } else {
        Config::resolve(o.config.as_deref(), o.state.as_deref())?
    };
    let socket = o.socket.unwrap_or(cfg.socket);
    let token_file = o
        .token_file
        .or_else(|| {
            cfg.owner_client
                .as_ref()
                .map(|local| local.credential_file.clone())
        })
        .unwrap_or_else(|| cfg.witness_dir.join("owner.token"));
    let f = fs::OpenOptions::new()
        .read(true)
        .custom_flags((rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK).bits() as i32)
        .open(&token_file)
        .map_err(|e| format!("cannot read credential file {token_file:?}: {e}"))?;
    let m = f
        .metadata()
        .map_err(|e| format!("cannot read credential file {token_file:?}: {e}"))?;
    if !m.is_file() || m.mode() & 0o077 != 0 || m.len() > 128 {
        return Err(format!("expected a private credential file: {token_file:?}").into());
    }
    let mut token = String::new();
    f.take(129)
        .read_to_string(&mut token)
        .map_err(|e| format!("cannot read credential file {token_file:?}: {e}"))?;
    let c = Client::new(socket, token.trim()).with_service_uid(
        o.service_uid
            .or(cfg.owner_client.map(|local| local.service_uid))
            .unwrap_or_else(|| rustix::process::geteuid().as_raw()),
    );
    let v = match o.cmd {
        Cmd::Shell {
            cancel_pending_tasks,
            send_chat,
            review_work_items,
            manage_agent_sessions,
            files_volume,
            files_delegation,
            files_preview,
            files_download,
            files_edit,
            resolver_delegation,
            pci_delegation,
            usb_delegation,
            flatpak_delegation,
            flatpak_context_delegation,
            flatpak_runtime_delegation,
            application_actions_delegation,
        } => {
            return shell::run(
                c,
                shell::Options {
                    cancel_pending_tasks,
                    send_chat,
                    review_work_items,
                    manage_agent_sessions,
                    files: files_volume
                        .zip(files_delegation)
                        .map(|(volume, delegation)| shell::VolumeAccess {
                            volume,
                            delegation,
                            preview: files_preview,
                            download: files_download,
                            edit: files_edit,
                        }),
                    resolver_delegation,
                    pci_delegation,
                    usb_delegation,
                    flatpak_delegation,
                    flatpak_context_delegation,
                    flatpak_runtime_delegation,
                    application_actions_delegation,
                },
            );
        }
        Cmd::ModelStep {
            session,
            key,
            decision_dir,
            local_model,
        } => {
            let provider = model_provider(local_model.as_deref(), None)?;
            match decision_dir {
                Some(dir) => c.model_turn_durable(&session, &key, &*provider, &dir)?,
                None => c.model_turn(&session, &key, &*provider)?,
            }
        }
        Cmd::ModelWorker {
            model,
            decision_dir,
            local_model,
            wait_ms,
            once,
        } => {
            let reference = serde_json::from_value(input(&model)?)?;
            let provider = model_provider(local_model.as_deref(), Some(&reference))?;
            return model_worker(
                &c,
                &reference,
                &*provider,
                &decision_dir,
                Duration::from_millis(wait_ms),
                once,
            );
        }
        Cmd::Node => c.call("Node.Get", json!({}))?,
        Cmd::NodeCredential { command } => match command {
            NodeCredentialCommand::Get => serde_json::to_value(c.node_credential()?)?,
            NodeCredentialCommand::Rotate { revision } => {
                serde_json::to_value(c.rotate_node_credential(revision.as_deref())?)?
            }
            NodeCredentialCommand::Revoke { revision } => {
                serde_json::to_value(c.revoke_node_credential(&revision)?)?
            }
            NodeCredentialCommand::Prove { file } => {
                let challenge: NodeJoinChallengeInput = serde_json::from_value(input(&file)?)?;
                serde_json::to_value(c.prove_node_credential(&challenge)?)?
            }
            NodeCredentialCommand::ProveFromCluster(files) => {
                let (offer, cluster, controller) = files.read()?;
                serde_json::to_value(c.prove_cluster_join_offer(&offer, &cluster, &controller)?)?
            }
            NodeCredentialCommand::ProfileFromCluster(files) => {
                let (offer, cluster, controller) = files.read()?;
                serde_json::to_value(c.profile_for_cluster(&offer, &cluster, &controller)?)?
            }
        },
        Cmd::ClusterController { command } => serde_json::to_value(match command {
            ClusterControllerCommand::Get => c.cluster_controller()?,
            ClusterControllerCommand::Initialize { file } => {
                let credential: NodeCredential = serde_json::from_value(input(&file)?)?;
                c.initialize_cluster_controller(&credential.reference)?
            }
            ClusterControllerCommand::Rebind {
                controller,
                credential,
            } => {
                if controller == "-" && credential == "-" {
                    return Err("controller and credential cannot both read standard input".into());
                }
                let controller: ResourceRef =
                    serde_json::from_value(input(&controller)?["reference"].clone())?;
                let credential: NodeCredential = serde_json::from_value(input(&credential)?)?;
                c.rebind_cluster_controller(&controller, &credential.reference)?
            }
        })?,
        Cmd::ClusterMember { command } => match command {
            ClusterMemberCommand::Enroll {
                controller,
                confirmation,
            } => {
                if controller == "-" && confirmation == "-" {
                    return Err(
                        "controller and confirmation cannot both read standard input".into(),
                    );
                }
                let controller: ResourceRef =
                    serde_json::from_value(input(&controller)?["reference"].clone())?;
                let confirmation: ResourceRef =
                    serde_json::from_value(input(&confirmation)?["reference"].clone())?;
                serde_json::to_value(c.enroll_cluster_member(&controller, &confirmation)?)?
            }
            ClusterMemberCommand::Get { id } => serde_json::to_value(c.cluster_member(&id)?)?,
            ClusterMemberCommand::List { after_id, limit } => {
                serde_json::to_value(c.cluster_members(after_id.as_deref(), limit)?)?
            }
            ClusterMemberCommand::Withdraw { file } => {
                let member: ResourceRef =
                    serde_json::from_value(input(&file)?["reference"].clone())?;
                serde_json::to_value(c.withdraw_cluster_member(&member)?)?
            }
            ClusterMemberCommand::CompatibilityEvidence { file } => {
                let member: ResourceRef =
                    serde_json::from_value(input(&file)?["reference"].clone())?;
                serde_json::to_value(c.cluster_member_compatibility_evidence(&member)?)?
            }
            ClusterMemberCommand::RecordCompatibility {
                member,
                controller,
                confirmation,
                profile,
            } => {
                let paths = [&member, &controller, &confirmation, &profile];
                if paths
                    .into_iter()
                    .filter(|value| value.as_str() == "-")
                    .count()
                    > 1
                {
                    return Err("only one compatibility input can read standard input".into());
                }
                let reference = |file: &str| -> Result<ResourceRef, Box<dyn std::error::Error>> {
                    Ok(serde_json::from_value(input(file)?["reference"].clone())?)
                };
                let signed: SignedNodeClusterProfile = serde_json::from_value(input(&profile)?)?;
                serde_json::to_value(c.record_cluster_member_compatibility(
                    &reference(&member)?,
                    &reference(&controller)?,
                    &reference(&confirmation)?,
                    &signed,
                )?)?
            }
        },
        Cmd::ClusterJoinChallenge { command } => match command {
            JoinChallengeCommand::Prepare {
                file,
                ttl_seconds,
                controller,
            } => {
                if controller.as_deref() == Some("-") && file == "-" {
                    return Err(
                        "controller and peer credential cannot both read standard input".into(),
                    );
                }
                let credential: NodeCredential = serde_json::from_value(input(&file)?)?;
                let challenge = match controller {
                    Some(controller) => {
                        let controller: ResourceRef =
                            serde_json::from_value(input(&controller)?["reference"].clone())?;
                        c.prepare_cluster_scoped_join_challenge(
                            &controller,
                            &credential,
                            ttl_seconds,
                        )?
                    }
                    None => c.prepare_node_join_challenge(&credential, ttl_seconds)?,
                };
                serde_json::to_value(challenge)?
            }
            JoinChallengeCommand::Get { id } => serde_json::to_value(c.node_join_challenge(&id)?)?,
            JoinChallengeCommand::Confirm { challenge, proof } => {
                if challenge == "-" && proof == "-" {
                    return Err("challenge and proof cannot both read standard input".into());
                }
                let challenge: ResourceRef =
                    serde_json::from_value(input(&challenge)?["reference"].clone())?;
                let signed: SignedNodeJoinProof = serde_json::from_value(input(&proof)?)?;
                serde_json::to_value(c.confirm_node_join_challenge(&challenge, &signed)?)?
            }
            JoinChallengeCommand::Cancel { file } => {
                let challenge: ResourceRef =
                    serde_json::from_value(input(&file)?["reference"].clone())?;
                serde_json::to_value(c.cancel_node_join_challenge(&challenge)?)?
            }
            JoinChallengeCommand::Attest { file } => {
                let challenge: ResourceRef =
                    serde_json::from_value(input(&file)?["reference"].clone())?;
                serde_json::to_value(c.attest_cluster_join_challenge(&challenge)?)?
            }
            JoinChallengeCommand::ConfirmOffer { offer, proof } => {
                if offer == "-" && proof == "-" {
                    return Err("offer and proof cannot both read standard input".into());
                }
                let offer: SignedClusterJoinOffer = serde_json::from_value(input(&offer)?)?;
                let signed: SignedNodeJoinProof = serde_json::from_value(input(&proof)?)?;
                serde_json::to_value(c.confirm_cluster_join_offer(&offer, &signed)?)?
            }
            JoinChallengeCommand::Evidence { file } => {
                let challenge: ResourceRef =
                    serde_json::from_value(input(&file)?["reference"].clone())?;
                serde_json::to_value(c.export_cluster_join_evidence(&challenge)?)?
            }
        },
        Cmd::BlockDevice { id } => c.block_device(&id)?,
        Cmd::BlockDeviceRetire { id, revision } => c.retire_block_device(&id, &revision)?,
        Cmd::NodeWorkAdmission => serde_json::to_value(c.node_work_admission()?)?,
        Cmd::NodeWorkAdmissionSet {
            revision,
            mode,
            reason,
        } => {
            let mode = match mode {
                WorkAdmissionCommandMode::Open => WorkAdmissionMode::Open,
                WorkAdmissionCommandMode::Draining => WorkAdmissionMode::Draining,
            };
            serde_json::to_value(c.set_node_work_admission(&revision, mode, &reason)?)?
        }
        Cmd::NodeWorkAdmissionBlockers { revision, limit } => {
            serde_json::to_value(c.node_work_admission_blockers(&revision, limit)?)?
        }
        Cmd::NodeWorkAdmissionQuiescence {
            revision,
            limit,
            wait_ms,
        } => serde_json::to_value(match wait_ms {
            Some(timeout) => c.wait_node_work_quiescence(&revision, limit, timeout)?,
            None => c.node_work_quiescence(&revision, limit)?,
        })?,
        Cmd::Whoami => c.call("Principal.WhoAmI", json!({}))?,
        Cmd::Capabilities => c.call("Capability.Discover", json!({}))?,
        Cmd::Status { delegation } => c.call(
            "Tool.Call",
            json!({"tool": "system.status", "input": {}, "delegation_id": delegation}),
        )?,
        Cmd::FlatpakRuntime {
            reference,
            expected_commit,
            delegation,
            key,
        } => serde_json::to_value(c.observe_flatpak_runtime(
            &FlatpakContextQuery {
                reference,
                expected_commit,
            },
            &key.unwrap_or_else(|| psios_api::id("flatpak-runtime")),
            &delegation,
        )?)?,
        Cmd::Call { method, file } => c.call(&method, input(&file)?)?,
        Cmd::Secret {
            idempotency_key,
            command,
        } => serde_json::to_value(match command {
            SecretCommand::Put { name, value_file } => c.put_secret_with_key(
                &name,
                &secret_input(&value_file)?,
                idempotency_key.as_deref(),
            )?,
            SecretCommand::Rotate {
                id,
                revision,
                value_file,
            } => c.rotate_secret_with_key(
                &id,
                &revision,
                &secret_input(&value_file)?,
                idempotency_key.as_deref(),
            )?,
            SecretCommand::Revoke { id, revision } => {
                c.revoke_secret_with_key(&id, &revision, idempotency_key.as_deref())?
            }
        })?,
        Cmd::ScheduleRenew { file } => c.renew_schedule(&serde_json::from_value(input(&file)?)?)?,
        Cmd::Get { id } => c.call("Resource.Get", json!({"id": id}))?,
        Cmd::ConversationExport {
            id,
            delegation,
            output,
        } => conversation::export(&c, id, delegation, &output)?,
        Cmd::List {
            kind,
            id,
            cursor,
            limit,
        } => c.resource_snapshot(kind.as_deref(), id.as_deref(), cursor.as_deref(), limit)?,
        Cmd::Watch { cursor, wait_ms } => c.watch_resources(&cursor, None, wait_ms)?,
        Cmd::EventOffset { consumer } => c.event_offset(&consumer)?,
        Cmd::EventAck {
            consumer,
            cursor,
            previous,
            expected_revision,
        } => match expected_revision {
            Some(revision) => c.acknowledge_events_checked(
                &consumer,
                &cursor,
                previous.as_deref().ok_or("missing previous event cursor")?,
                &revision,
            )?,
            None => c.acknowledge_events(&consumer, &cursor, previous.as_deref())?,
        },
        Cmd::EventOffsets {
            owner,
            after,
            limit,
        } => c.event_offsets(owner.as_deref(), after.as_deref(), limit)?,
        Cmd::EventOffsetDelete {
            consumer,
            expected_revision,
            owner,
        } => c.delete_event_offset(&consumer, &expected_revision, owner.as_deref())?,
        Cmd::NetworkLink { id } => c.network_link(&id)?,
        Cmd::NetworkTrialConfirmation {
            operation,
            revision,
        } => c.network_trial_confirmation(&operation, &revision)?,
        Cmd::NetworkTrialConfirm {
            operation,
            revision,
            file,
        } => {
            let challenge = input(&file)?;
            let token = challenge["confirmation_token"]
                .as_str()
                .ok_or("missing network confirmation token")?;
            c.confirm_network_trial(&operation, &revision, token)?
        }
        Cmd::NetworkTrialRollback {
            operation,
            revision,
        } => c.rollback_network_trial(&operation, &revision)?,
        Cmd::Project { command } => {
            let record = match command {
                ProjectCommand::Create { file } => {
                    c.create_project(&serde_json::from_value(input(&file)?)?)?
                }
                ProjectCommand::Get { id } => c.project(&id)?,
                ProjectCommand::List { after_id, limit } => {
                    let page = c.projects(after_id.as_deref(), limit)?;
                    emit!("{}", serde_json::to_string_pretty(&page)?)?;
                    return Ok(());
                }
                ProjectCommand::SetMember { file } => {
                    c.set_project_member(&serde_json::from_value(input(&file)?)?)?
                }
            };
            serde_json::to_value(record)?
        }
        Cmd::Milestone { command } => {
            let record = match command {
                MilestoneCommand::Create { file } => {
                    c.create_milestone(&serde_json::from_value(input(&file)?)?)?
                }
                MilestoneCommand::Get { id } => c.milestone(&id)?,
                MilestoneCommand::List {
                    project_id,
                    after_id,
                    limit,
                } => {
                    let page = c.milestones(&project_id, after_id.as_deref(), limit)?;
                    emit!("{}", serde_json::to_string_pretty(&page)?)?;
                    return Ok(());
                }
                MilestoneCommand::Close { id, revision } => c.close_milestone(&id, &revision)?,
                MilestoneCommand::Abandon {
                    id,
                    revision,
                    reason,
                } => c.abandon_milestone(&id, &revision, &reason)?,
            };
            serde_json::to_value(record)?
        }
        Cmd::WorkItem { command } => {
            let record = match command {
                WorkItemCommand::Create { file } => {
                    c.create_work_item(&serde_json::from_value(input(&file)?)?)?
                }
                WorkItemCommand::Get { id } => c.work_item(&id)?,
                WorkItemCommand::History { id, cursor, limit } => {
                    let page = c.work_item_history(&id, cursor.as_deref(), limit)?;
                    emit!("{}", serde_json::to_string_pretty(&page)?)?;
                    return Ok(());
                }
                WorkItemCommand::Revision { file } => {
                    c.work_item_revision(&serde_json::from_value(input(&file)?)?)?
                }
                WorkItemCommand::Children {
                    id,
                    after_id,
                    limit,
                } => {
                    let page = c.work_item_children(&id, after_id.as_deref(), limit)?;
                    emit!("{}", serde_json::to_string_pretty(&page)?)?;
                    return Ok(());
                }
                WorkItemCommand::Assigned { file } => {
                    let page = c.assigned_work(&serde_json::from_value(input(&file)?)?)?;
                    emit!("{}", serde_json::to_string_pretty(&page)?)?;
                    return Ok(());
                }
                WorkItemCommand::List {
                    project_id,
                    after_id,
                    limit,
                } => {
                    let page = c.work_items(&project_id, after_id.as_deref(), limit)?;
                    emit!("{}", serde_json::to_string_pretty(&page)?)?;
                    return Ok(());
                }
                WorkItemCommand::SubmitEvidence { file } => {
                    c.submit_work_item_evidence(&serde_json::from_value(input(&file)?)?)?
                }
                WorkItemCommand::Review {
                    id,
                    revision,
                    decision,
                    request_signal,
                } => {
                    let accept = matches!(decision, ReviewDecision::Accept);
                    if let Some(file) = request_signal {
                        let signal = serde_json::from_value(input(&file)?)?;
                        let reply =
                            c.review_work_item_from_signal(&id, &revision, accept, &signal)?;
                        emit!("{}", serde_json::to_string_pretty(&reply)?)?;
                        return Ok(());
                    }
                    c.review_work_item(&id, &revision, accept)?
                }
                WorkItemCommand::RequestReview { mailbox, key, file } => {
                    let reply = c.request_work_item_review(
                        &mailbox,
                        &key,
                        &serde_json::from_value(input(&file)?)?,
                    )?;
                    emit!("{}", serde_json::to_string_pretty(&reply)?)?;
                    return Ok(());
                }
                WorkItemCommand::ReviewReceipt { file } => {
                    let reply =
                        c.work_item_review_receipt(&serde_json::from_value(input(&file)?)?)?;
                    emit!("{}", serde_json::to_string_pretty(&reply)?)?;
                    return Ok(());
                }
                WorkItemCommand::Close { id, revision } => c.close_work_item(&id, &revision)?,
                WorkItemCommand::Reassign {
                    id,
                    revision,
                    assignee,
                } => c.reassign_work_item(&id, &revision, &assignee)?,
                WorkItemCommand::Reprioritize {
                    id,
                    revision,
                    priority,
                } => c.reprioritize_work_item(&id, &revision, priority.into())?,
                WorkItemCommand::Abandon {
                    id,
                    revision,
                    reason,
                } => c.abandon_work_item(&id, &revision, &reason)?,
            };
            serde_json::to_value(record)?
        }
        Cmd::Inbox { id, limit, wait_ms } => match wait_ms {
            Some(timeout_ms) => c.call(
                "Mailbox.Wait",
                json!({"id":id,"limit":limit,"timeout_ms":timeout_ms}),
            )?,
            None => c.call("Mailbox.Read", json!({"id":id,"limit":limit}))?,
        },
        Cmd::InboxAck {
            mailbox,
            previous,
            through,
        } => c.call(
            "Mailbox.Ack",
            json!({"id": mailbox, "previous": previous, "through": through}),
        )?,
        Cmd::Submit {
            tool,
            key,
            delegation,
            requires,
            file,
        } => {
            if requires.as_deref() == Some("-") && file == "-" {
                return Err("task request and requirements cannot both read standard input".into());
            }
            let requirements: Vec<TaskOutputRequirement> = match requires {
                Some(path) => serde_json::from_value(input(&path)?)?,
                None => Vec::new(),
            };
            c.submit_with_requirements(&tool, input(&file)?, &key, &delegation, &requirements)?
        }
        Cmd::Wait { id, seconds } => c.wait(&id, Duration::from_secs(seconds))?,
        Cmd::TaskAdmission {
            include_preparations,
        } => {
            if include_preparations {
                c.task_admission_with_preparations()?
            } else {
                c.task_admission()?
            }
        }
        Cmd::TaskDiscardPreparation { file } => c.discard_task_preparation(input(&file)?)?,
        Cmd::SessionUseFallback { id, revision, file } => {
            c.use_session_fallback(&id, &revision, &serde_json::from_value(input(&file)?)?)?
        }
        Cmd::SessionPause {
            id,
            revision,
            reason,
        } => c.pause_session(&id, &revision, &reason)?,
        Cmd::SessionResume { id, revision } => c.resume_session(&id, &revision)?,
        Cmd::SessionModelUsage { id } => serde_json::to_value(c.session_model_usage(&id)?)?,
        Cmd::SessionWait {
            id,
            after_version,
            wait_ms,
        } => c.wait_session(&id, after_version.as_deref(), wait_ms)?,
        Cmd::TaskHistory {
            id,
            limit,
            after_version,
            through_version,
        } => c.call(
            "Task.History",
            json!({
                "id": id,
                "limit": limit,
                "after_version": after_version,
                "through_version": through_version,
            }),
        )?,
        Cmd::TaskResults { id } => c.task_results(&id)?,
        Cmd::TaskResultEvictionPlan { file } => serde_json::to_value(
            c.prepare_result_eviction_batch(&serde_json::from_value(input(&file)?)?)?,
        )?,
        Cmd::TaskResultEvictionCandidates { file } => serde_json::to_value(
            c.result_eviction_candidates(&serde_json::from_value(input(&file)?)?)?,
        )?,
        Cmd::TaskResultEvictionApply { file } => {
            let plan = input(&file)?;
            let token = plan["plan_token"]
                .as_str()
                .ok_or("missing eviction plan token")?;
            serde_json::to_value(c.apply_result_eviction_batch(token)?)?
        }
        Cmd::TaskResultEvictionSchedule { file } => {
            let plan = input(&file)?;
            let token = plan["plan_token"]
                .as_str()
                .ok_or("missing eviction plan token")?;
            serde_json::to_value(c.schedule_result_eviction_batch(token)?)?
        }
        Cmd::TaskResultEvictionScheduleGet { id } => {
            serde_json::to_value(c.get_result_eviction_schedule(&id)?)?
        }
        Cmd::TaskResultEvictionScheduleCancel { id, revision } => {
            serde_json::to_value(c.cancel_result_eviction_schedule(&id, &revision)?)?
        }
        Cmd::Artifact { file, max_bytes } => {
            let reference = serde_json::from_value(input(&file)?)?;
            emit_result_bytes(&c.artifact_bytes(&reference, max_bytes)?)?;
            return Ok(());
        }
        Cmd::VolumeRead {
            path,
            volume,
            revision,
            delegation,
            max_bytes,
        } => {
            let bytes = c.volume_file_bytes(&volume, &revision, &path, &delegation, max_bytes)?;
            emit_result_bytes(&bytes)?;
            return Ok(());
        }
        Cmd::ArtifactUpload {
            source,
            key,
            declared_media_type,
            ttl_seconds,
            delegation_ref,
        } => {
            let mut source = artifact_source(&source)?;
            let receipt = if let Some(path) = delegation_ref {
                let reference = serde_json::from_value(input(&path)?)?;
                c.upload_artifact_with_delegation(
                    &key,
                    &declared_media_type,
                    ttl_seconds,
                    &reference,
                    &mut source,
                )?
            } else {
                c.upload_artifact(&key, &declared_media_type, ttl_seconds, &mut source)?
            };
            serde_json::to_value(receipt)?
        }
        Cmd::ArtifactUploadCapacity => serde_json::to_value(c.artifact_upload_capacity()?)?,
        Cmd::ArtifactPrepareUpload { file } => serde_json::to_value(
            c.prepare_artifact_stage(&serde_json::from_value(input(&file)?)?)?,
        )?,
        Cmd::ArtifactPublisherKeyRegister {
            principal_id,
            public_key_base64,
        } => serde_json::to_value(
            c.register_artifact_publisher_key(&principal_id, &public_key_base64)?,
        )?,
        Cmd::ArtifactPublisherKeyRevoke {
            id,
            revision,
            reason,
        } => serde_json::to_value(c.revoke_artifact_publisher_key(&id, &revision, &reason)?)?,
        Cmd::ArtifactPrepareInstall {
            key,
            delegation,
            deadline_at,
            signature,
            file,
        } => {
            let signature = signature.as_deref().map(detached_signature).transpose()?;
            c.prepare_artifact_install(
                &serde_json::from_value(input(&file)?)?,
                &key,
                &delegation,
                deadline_at.as_deref(),
                signature.as_ref(),
            )?
        }
        Cmd::ArtifactPrepareRelease {
            application,
            key,
            delegation,
            deadline_at,
            signature,
            file,
        } => {
            let signature = signature.as_deref().map(detached_signature).transpose()?;
            c.prepare_artifact_release_with_signature(
                &serde_json::from_value(input(&application)?)?,
                &serde_json::from_value(input(&file)?)?,
                &key,
                &delegation,
                deadline_at.as_deref(),
                signature.as_ref(),
            )?
        }
        Cmd::VolumePrepareClone {
            name,
            key,
            delegation,
            deadline_at,
            file,
        } => c.prepare_volume_clone(
            &serde_json::from_value(input(&file)?)?,
            &name,
            &key,
            &delegation,
            deadline_at.as_deref(),
        )?,
        Cmd::ApplicationPrepareImageCapture {
            image_id,
            engine_id,
            max_archive_bytes,
            key,
            delegation,
            deadline_at,
        } => c.prepare_oci_image_capture(
            &OciImageCaptureRequest {
                image_id,
                expected_engine_id: engine_id,
                max_archive_bytes,
            },
            &key,
            &delegation,
            deadline_at.as_deref(),
        )?,
        Cmd::ApplicationPrepareImageRestore {
            key,
            delegation,
            deadline_at,
            file,
        } => c.prepare_release_image_restore(
            &serde_json::from_value(input(&file)?)?,
            &key,
            &delegation,
            deadline_at.as_deref(),
        )?,
        Cmd::ApplicationPrepareImageRestoreInspection {
            key,
            delegation,
            deadline_at,
            file,
        } => c.prepare_release_image_restore_inspection(
            &serde_json::from_value(input(&file)?)?,
            &key,
            &delegation,
            deadline_at.as_deref(),
        )?,
        Cmd::ApplicationPrepareStopContinuation {
            key,
            delegation,
            deadline_at,
            file,
        } => c.prepare_oci_stop_continuation(
            &serde_json::from_value(input(&file)?)?,
            &key,
            &delegation,
            deadline_at.as_deref(),
        )?,
        Cmd::ApplicationReleases { id, cursor, limit } => {
            c.application_releases(&id, cursor.as_deref(), limit)?
        }
        Cmd::ArtifactRepair {
            source,
            file,
            max_bytes,
        } => {
            let reference = serde_json::from_value(input(&file)?)?;
            let mut source = artifact_source(&source)?;
            serde_json::to_value(c.repair_artifact(&reference, &mut source, max_bytes)?)?
        }
        Cmd::TaskVerifyResults {
            id,
            revision,
            max_bytes,
        } => c.verify_task_results(&id, &revision, max_bytes)?,
        Cmd::TaskAbandonResults {
            id,
            revision,
            reason,
        } => c.abandon_task_results(&id, &revision, &reason)?,
        Cmd::ArtifactAbandonUpload { reason, file } => {
            c.abandon_uploaded_artifact(&serde_json::from_value(input(&file)?)?, &reason)?
        }
        Cmd::BackupExport {
            output,
            file,
            max_bytes,
            resume,
        } => {
            let reference = serde_json::from_value(input(&file)?)?;
            if resume {
                psios_core::resume_backup_with_limit(&c, &reference, &output, max_bytes)?
            } else {
                psios_core::download_backup_with_limit(&c, &reference, &output, max_bytes)?
            }
        }
        Cmd::Agent { key, delegation } => c.execute_agent(&StatusProvider, &key, &delegation)?,
        Cmd::Validate { .. } | Cmd::NativeStatus => unreachable!(),
    };
    emit!("{}", serde_json::to_string_pretty(&v)?)?;
    Ok(())
}
fn main() {
    if let Err(e) = run() {
        // A shape error from a deserialized input is an InvalidArgument per the API error
        // contract, but a bare serde_json::Error displays without the required `<Code>:`
        // prefix. Name the class here so every input site shares one contract.
        let message = match e.downcast_ref::<serde_json::Error>() {
            Some(serde) => format!("InvalidArgument: invalid JSON structure: {serde}"),
            None => format!("{e}"),
        };
        // A diagnostic that cannot be written must not turn a handled error into a panic
        // (exit 101). Ignore the stderr write result and keep the normal exit code 1.
        let _ = writeln!(std::io::stderr(), "{message}");
        std::process::exit(1)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn detached_signatures_require_bounded_regular_json() {
        let file = tempfile::NamedTempFile::new().unwrap();
        let key = json!({"resource_id":"oci-key-test","version":"r1","digest":psios_api::sha256(b"test")});
        let valid = json!({"key_ref":key,"signature_base64":"opaque"});
        fs::write(file.path(), serde_json::to_vec(&valid).unwrap()).unwrap();
        let signature = detached_signature(file.path()).unwrap();
        assert_eq!(serde_json::to_value(signature).unwrap(), valid);

        fs::write(
            file.path(),
            format!(
                r#"{{"key_ref":{key},"signature_base64":"first","signature_base64":"second"}}"#
            ),
        )
        .unwrap();
        assert!(detached_signature(file.path()).is_err());

        file.as_file()
            .set_len(psios_api::MAX_FRAME as u64 + 1)
            .unwrap();
        let too_large = detached_signature(file.path()).unwrap_err().to_string();
        assert!(
            too_large.starts_with("InvalidArgument: input exceeds frame limit"),
            "{too_large}"
        );
        assert!(detached_signature(Path::new("/dev/null")).is_err());
    }
}

//! Local system API contracts, bounded framing and synchronous Rust client.
mod artifact;
mod backup;
mod client;
mod conversation;
mod device_inventory;
mod flatpak;
mod mcp;
mod model;
mod node_credentials;
mod project;
mod retention;
mod schedule;
mod volume_file;
mod work_admission;
mod work_admission_blockers;
pub use artifact::{
    ArtifactRepairReceipt, ArtifactStagePreparation, ArtifactUploadCapacity, ArtifactUploadReceipt,
    ArtifactUploadUsage, PreparedArtifactStage,
};
pub use backup::{BackupChunk, BackupMember, BackupMemberReceipt};
pub use conversation::{
    ConversationExportCursor, ConversationExportPage, ConversationExportRequest,
    MAX_LOCAL_CONVERSATION_MESSAGES,
};
pub use device_inventory::{
    BlockInventoryCursor, BlockInventoryQuery, DeviceInventoryCursor, DeviceInventoryQuery,
    MAX_BLOCK_INVENTORY_PAGE, MAX_DEVICE_INVENTORY_PAGE, MAX_FLATPAK_INVENTORY_ROWS,
    MAX_KERNEL_MODULE_INVENTORY_ROWS, MAX_PCI_INVENTORY_ROWS, MAX_USB_INVENTORY_ROWS,
    PciInventoryQuery,
};
pub use flatpak::{
    FlatpakContextQuery, FlatpakDeploymentRevision, FlatpakRuntimeObservation,
    FlatpakRuntimeTaskResult, FlatpakScope, MAX_FLATPAK_RUNTIME_RESULT_BYTES,
    NODE_FLATPAK_CONTEXT_TOOL, NODE_FLATPAK_RUNTIME_TOOL,
};
pub use mcp::{
    LocalReadBinding, LocalReadTool, LocalReadToolsRequest, MAX_LOCAL_READ_BINDINGS,
    MAX_VOLUME_FILE_CHUNK, MAX_VOLUME_FILE_OFFSET, MAX_VOLUME_FILES_PAGE,
    ResolveLocalReadToolsRequest, ResolvedLocalReadTool, VOLUME_FILES_RESULT_BYTES,
    VolumeFileChunkQuery, VolumeFilesQuery, valid_volume_entry_revision,
};
pub use model::*;
pub use node_credentials::{
    ClusterController, ClusterControllerState, ClusterJoinEvidence, ClusterJoinTranscript,
    ClusterMember, ClusterMemberPage, ClusterMemberState, NODE_JOIN_PROOF_DOMAIN, NodeCredential,
    NodeCredentialState, NodeJoinCancellation, NodeJoinChallenge, NodeJoinChallengeInput,
    NodeJoinChallengeState, NodeJoinConfirmation, NodeJoinProof, SignedClusterJoinOffer,
    SignedNodeJoinProof, valid_node_join_challenge,
};
mod node_profile;
pub use node_profile::{
    ClusterMemberCompatibility, ClusterMemberCompatibilityEvidence, NODE_CLUSTER_PROTOCOL,
    NodeClusterProfile, NodeClusterWorkAvailability, NodeCompatibilityVerdict, NodeSchedulingMode,
    SignedNodeClusterProfile,
};
pub use project::*;
pub use retention::*;
pub use schedule::ScheduleRenewalRequest;
pub use volume_file::{
    MAX_VOLUME_FILE_READ_BYTES, MAX_VOLUME_FILE_READ_CHUNK_BYTES, valid_volume_edit_text,
    validate_max_bytes,
};
mod secret;
pub use secret::MAX_SECRET_BYTES;
pub use work_admission::*;
pub use work_admission_blockers::*;
mod json;
pub use client::*;
pub use json::{canonical, contract, digest, parse, sha256};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fmt;

pub const VERSION: &str = "1.0.0";
pub const MAX_FRAME: usize = 512 * 1024;
pub const MAX_ARTIFACT_CHUNK: usize = 128 * 1024;
pub const MAX_AGENT_RESULT_BYTES: usize = 8 * 1024 * 1024;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct ResourceRef {
    pub resource_id: String,
    pub version: String,
    pub digest: String,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request<T = Value> {
    pub schema_version: String,
    pub request_id: String,
    pub method: String,
    pub token: String,
    pub params: T,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ApiError {
    pub schema_version: String,
    pub code: String,
    pub message: String,
    pub request_id: String,
    pub retryable: bool,
    pub retry_condition: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub operation_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub details: Option<Value>,
}
impl ApiError {
    pub fn new(code: &str, message: impl Into<String>) -> Self {
        let condition = match code {
            "OutcomeUnknown" | "RecoveryRequired" => "ReconcileOutcome",
            "Conflict" | "ApprovalInvalidated" | "PreconditionFailed" => "Replan",
            "QueueFull" => "SameRequestAfterBackoff",
            "CursorExpired" => "Resynchronize",
            "AuthenticationRequired" => "Reauthenticate",
            "DependencyUnavailable" | "ResultUnavailable" => "DependencyReady",
            _ => "Never",
        };
        Self {
            schema_version: VERSION.into(),
            code: code.into(),
            message: message.into(),
            request_id: "unassigned".into(),
            retryable: condition == "SameRequestAfterBackoff",
            retry_condition: condition.into(),
            operation_id: None,
            details: None,
        }
    }
}
impl fmt::Display for ApiError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}
impl std::error::Error for ApiError {}
pub type ApiResult<T> = Result<T, Box<ApiError>>;
pub fn invalid(msg: impl Into<String>) -> Box<ApiError> {
    Box::new(ApiError::new("InvalidArgument", msg))
}
pub fn id(prefix: &str) -> String {
    format!("{prefix}-{}", uuid::Uuid::new_v4())
}

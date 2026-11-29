use crate::{
    ApiError, ApiResult, Client, ClusterController, ClusterMember, NodeCredential, ResourceRef,
    SignedClusterJoinOffer, SignedNodeJoinProof, WorkAdmissionMode, canonical, invalid, sha256,
};
use serde::{Deserialize, Serialize};
use serde_json::json;

pub const NODE_CLUSTER_PROTOCOL: u32 = 1;

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub enum NodeSchedulingMode {
    Enabled,
    Cordoned,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct NodeClusterWorkAvailability {
    pub node_revision: ResourceRef,
    pub admission_revision: ResourceRef,
    pub scheduling: NodeSchedulingMode,
    pub admission: WorkAdmissionMode,
    pub ordinary_queue_has_capacity: bool,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct NodeClusterProfile {
    pub node_id: String,
    pub credential: ResourceRef,
    pub api_version: String,
    pub core_version: String,
    pub cluster_protocol: u32,
    pub platform: String,
    pub architecture: String,
    pub boot_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub work_availability: Option<NodeClusterWorkAvailability>,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SignedNodeClusterProfile {
    pub profile: NodeClusterProfile,
    pub proof: SignedNodeJoinProof,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub enum NodeCompatibilityVerdict {
    Compatible,
    Incompatible,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct ClusterMemberCompatibility {
    pub verdict: NodeCompatibilityVerdict,
    pub source_member: ResourceRef,
    pub confirmation: ResourceRef,
    pub confirmation_sequence: String,
    pub proof_digest: String,
    pub profile: NodeClusterProfile,
    pub observed_at: String,
}

fn token(value: &str) -> bool {
    (1..=48).contains(&value.len())
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b".-_+".contains(&byte))
}

impl NodeClusterProfile {
    /// Bind the version and platform observation to one authenticated controller offer.
    pub fn offer_nonce(&self, offer: &SignedClusterJoinOffer) -> ApiResult<String> {
        let boot_id = uuid::Uuid::parse_str(&self.boot_id)
            .ok()
            .is_some_and(|value| !value.is_nil() && value.to_string() == self.boot_id);
        if !boot_id
            || self.cluster_protocol == 0
            || self
                .work_availability
                .as_ref()
                .is_some_and(|work| work.node_revision.resource_id != self.node_id)
            || ![
                &self.api_version,
                &self.core_version,
                &self.platform,
                &self.architecture,
            ]
            .into_iter()
            .all(|value| token(value))
        {
            return Err(invalid("invalid Node capability profile"));
        }
        let value = json!({"domain":"psios/cluster-node-profile/1","offer":offer,"profile":self});
        sha256(&canonical(&value))
            .strip_prefix("sha256:")
            .map(str::to_owned)
            .ok_or_else(|| {
                ApiError::new("InternalError", "invalid Node capability profile digest").into()
            })
    }
}

impl SignedNodeClusterProfile {
    pub fn verify(
        &self,
        offer: &SignedClusterJoinOffer,
        cluster: &ClusterController,
        controller: &NodeCredential,
        peer: &NodeCredential,
    ) -> ApiResult<()> {
        offer.verify(cluster, controller, peer)?;
        if self.profile.node_id != peer.node_id || self.profile.credential != peer.reference {
            return Err(ApiError::new(
                "PreconditionFailed",
                "capability profile names another Node credential",
            )
            .into());
        }
        self.proof
            .verify(peer, &cluster.cluster_id, &self.profile.offer_nonce(offer)?)
    }
}

impl Client {
    pub fn profile_for_cluster(
        &self,
        offer: &SignedClusterJoinOffer,
        cluster: &ClusterController,
        controller: &NodeCredential,
    ) -> ApiResult<SignedNodeClusterProfile> {
        serde_json::from_value(self.call(
            "Node.Credential.ProfileForCluster",
            json!({"offer":offer,"cluster":cluster,"controller":controller}),
        )?)
        .map_err(|_| invalid("invalid signed Node capability profile"))
    }

    pub fn record_cluster_member_compatibility(
        &self,
        member: &ResourceRef,
        controller: &ResourceRef,
        confirmation: &ResourceRef,
        signed: &SignedNodeClusterProfile,
    ) -> ApiResult<ClusterMember> {
        serde_json::from_value(self.call(
            "Cluster.Member.RecordCompatibility",
            json!({
                "member":member,"controller":controller,"confirmation":confirmation,"signed":signed
            }),
        )?)
        .map_err(|_| invalid("invalid Cluster Member compatibility response"))
    }
}

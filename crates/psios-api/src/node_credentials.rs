use crate::{ApiError, ApiResult, Client, ResourceRef, canonical, invalid, sha256};
use base64::{Engine, engine::general_purpose::STANDARD};
use ring::signature::{ED25519, UnparsedPublicKey};
use serde::{Deserialize, Serialize};
use serde_json::json;

pub const NODE_JOIN_PROOF_DOMAIN: &str = "psios/node-join-proof/1";

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub enum NodeCredentialState {
    Active,
    Revoked,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct NodeCredential {
    pub reference: ResourceRef,
    pub node_id: String,
    pub generation: u64,
    pub algorithm: String,
    pub public_key: String,
    pub lifecycle: NodeCredentialState,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct NodeJoinProof {
    pub domain: String,
    pub node_id: String,
    pub credential: ResourceRef,
    pub audience: String,
    pub challenge: String,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SignedNodeJoinProof {
    pub reference: ResourceRef,
    pub proof: NodeJoinProof,
    pub signature: String,
}

/// The fields a peer signs after receiving a controller's challenge.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct NodeJoinChallengeInput {
    pub credential: ResourceRef,
    pub audience: String,
    pub challenge: String,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub enum NodeJoinChallengeState {
    Pending,
    Expired,
    Consumed,
    Cancelled,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct NodeJoinConfirmation {
    pub challenge_ref: ResourceRef,
    pub proof_digest: String,
    pub confirmed_at: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub offer_digest: Option<String>,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct NodeJoinCancellation {
    pub challenge_ref: ResourceRef,
    pub cancelled_at: String,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct NodeJoinChallenge {
    pub reference: ResourceRef,
    pub lifecycle: NodeJoinChallengeState,
    pub peer_node_id: String,
    #[serde(flatten)]
    pub signing_request: NodeJoinChallengeInput,
    pub expires_at: String,
    pub confirmation: Option<NodeJoinConfirmation>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cancellation: Option<NodeJoinCancellation>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub controller: Option<ResourceRef>,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub enum ClusterControllerState {
    Active,
    RebindRequired,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct ClusterController {
    pub reference: ResourceRef,
    pub cluster_id: String,
    pub controller_node: String,
    pub credential: ResourceRef,
    pub mode: String,
    pub lifecycle: ClusterControllerState,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub enum ClusterMemberState {
    Joining,
    Left,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct ClusterMember {
    pub reference: ResourceRef,
    pub cluster_id: String,
    pub controller_node: String,
    pub node_id: String,
    pub credential: ResourceRef,
    pub confirmation: ResourceRef,
    pub offer_digest: String,
    pub proof_digest: String,
    pub lifecycle: ClusterMemberState,
    pub enrolled_at: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub withdrawn_from: Option<ResourceRef>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub left_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub compatibility: Option<crate::ClusterMemberCompatibility>,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct ClusterMemberPage {
    pub items: Vec<ClusterMember>,
    pub next_after_id: Option<String>,
}

/// A cluster-scoped challenge signed by the local controller's bound Node credential.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SignedClusterJoinOffer {
    pub challenge: NodeJoinChallenge,
    pub controller_proof: SignedNodeJoinProof,
}

/// The two public signatures and historical credential bindings for an authenticated join.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ClusterJoinTranscript {
    pub cluster: ClusterController,
    pub controller: NodeCredential,
    pub peer: NodeCredential,
    pub offer: SignedClusterJoinOffer,
    pub peer_proof: SignedNodeJoinProof,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ClusterJoinEvidence {
    pub reference: ResourceRef,
    pub confirmation: NodeJoinConfirmation,
    pub transcript: ClusterJoinTranscript,
}

impl ClusterJoinEvidence {
    /// Verify both signatures against an independently trusted receipt and historical pins.
    pub fn verify(
        &self,
        expected: &ResourceRef,
        cluster: &ClusterController,
        controller: &NodeCredential,
        peer: &NodeCredential,
    ) -> ApiResult<()> {
        let transcript = &self.transcript;
        if transcript.cluster != *cluster
            || transcript.controller != *controller
            || transcript.peer != *peer
        {
            return Err(ApiError::new(
                "PreconditionFailed",
                "join evidence does not match the trusted historical pins",
            )
            .into());
        }
        let original = &transcript.offer.challenge.reference;
        let offer_digest = sha256(&canonical(&json!(transcript.offer)));
        let proof_digest = sha256(&canonical(&json!(transcript.peer_proof)));
        if self.reference != *expected
            || self.reference.resource_id != original.resource_id
            || self.reference.version == original.version
            || self.confirmation.challenge_ref != *original
            || self.confirmation.offer_digest.as_deref() != Some(offer_digest.as_str())
            || self.confirmation.proof_digest != proof_digest
        {
            return Err(ApiError::new(
                "IntegrityMismatch",
                "join evidence disagrees with the confirmation receipt",
            )
            .into());
        }
        transcript.offer.verify(cluster, controller, peer)?;
        transcript.peer_proof.verify(
            peer,
            &cluster.cluster_id,
            &transcript.offer.peer_proof_nonce()?,
        )
    }
}

impl NodeJoinChallenge {
    /// A domain-separated digest of the pending offer, carried as the controller proof nonce.
    pub fn controller_offer_nonce(&self) -> ApiResult<String> {
        let Some(controller) = &self.controller else {
            return Err(invalid(
                "a Cluster join offer requires a controller binding",
            ));
        };
        if self.lifecycle != NodeJoinChallengeState::Pending
            || self.confirmation.is_some()
            || self.cancellation.is_some()
            || !valid_node_join_challenge(&self.signing_request.challenge)
        {
            return Err(invalid("expected an unconsumed Cluster join challenge"));
        }
        let message = json!({
            "domain": "psios/cluster-join-offer/1",
            "challenge_ref": self.reference,
            "controller_ref": controller,
            "peer_node_id": self.peer_node_id,
            "credential": self.signing_request.credential,
            "cluster_id": self.signing_request.audience,
            "challenge": self.signing_request.challenge,
            "expires_at": self.expires_at
        });
        sha256(&canonical(&message))
            .strip_prefix("sha256:")
            .map(str::to_owned)
            .ok_or_else(|| {
                ApiError::new("InternalError", "invalid Cluster join offer digest").into()
            })
    }
}

impl SignedClusterJoinOffer {
    /// Bind the peer proof to the exact invitation and controller signature.
    pub fn peer_proof_nonce(&self) -> ApiResult<String> {
        let message = json!({"domain":"psios/cluster-join-response/1","offer":self});
        sha256(&canonical(&message))
            .strip_prefix("sha256:")
            .map(str::to_owned)
            .ok_or_else(|| {
                ApiError::new("InternalError", "invalid Cluster join response digest").into()
            })
    }

    /// Check the independently pinned Cluster and controller key before signing as the local Node.
    pub fn verify(
        &self,
        cluster: &ClusterController,
        controller: &NodeCredential,
        local: &NodeCredential,
    ) -> ApiResult<()> {
        let offer = &self.challenge;
        if cluster.mode != "SingleController"
            || cluster.lifecycle != ClusterControllerState::Active
            || cluster.reference.resource_id != cluster.cluster_id
            || offer.controller.as_ref() != Some(&cluster.reference)
            || offer.signing_request.audience != cluster.cluster_id
            || cluster.controller_node != controller.node_id
            || cluster.credential != controller.reference
            || local.lifecycle != NodeCredentialState::Active
            || offer.peer_node_id != local.node_id
            || offer.signing_request.credential != local.reference
            || controller.node_id == local.node_id
        {
            return Err(ApiError::new(
                "PreconditionFailed",
                "Cluster join offer does not match the pinned identities",
            )
            .into());
        }
        self.controller_proof
            .verify(controller, &local.node_id, &offer.controller_offer_nonce()?)
    }
}

impl Client {
    pub fn export_cluster_join_evidence(
        &self,
        challenge: &ResourceRef,
    ) -> ApiResult<ClusterJoinEvidence> {
        serde_json::from_value(self.call(
            "Cluster.JoinChallenge.ExportEvidence",
            json!({"challenge":challenge}),
        )?)
        .map_err(|_| invalid("invalid Cluster join evidence response"))
    }

    pub fn enroll_cluster_member(
        &self,
        controller: &ResourceRef,
        confirmation: &ResourceRef,
    ) -> ApiResult<ClusterMember> {
        serde_json::from_value(self.call(
            "Cluster.Member.Enroll",
            json!({"controller":controller,"confirmation":confirmation}),
        )?)
        .map_err(|_| invalid("invalid Cluster Member enrollment response"))
    }

    pub fn cluster_member(&self, id: &str) -> ApiResult<ClusterMember> {
        serde_json::from_value(self.call("Cluster.Member.Get", json!({"id":id}))?)
            .map_err(|_| invalid("invalid Cluster Member response"))
    }

    pub fn cluster_members(
        &self,
        after_id: Option<&str>,
        limit: Option<u32>,
    ) -> ApiResult<ClusterMemberPage> {
        serde_json::from_value(self.call(
            "Cluster.Member.List",
            json!({"after_id":after_id,"limit":limit}),
        )?)
        .map_err(|_| invalid("invalid Cluster Member page"))
    }

    pub fn withdraw_cluster_member(&self, member: &ResourceRef) -> ApiResult<ClusterMember> {
        serde_json::from_value(self.call("Cluster.Member.Withdraw", json!({"member":member}))?)
            .map_err(|_| invalid("invalid Cluster Member withdrawal response"))
    }

    pub fn cluster_controller(&self) -> ApiResult<ClusterController> {
        serde_json::from_value(self.call("Cluster.Controller.Get", json!({}))?)
            .map_err(|_| invalid("invalid Cluster controller response"))
    }

    pub fn initialize_cluster_controller(
        &self,
        credential: &ResourceRef,
    ) -> ApiResult<ClusterController> {
        serde_json::from_value(self.call(
            "Cluster.Controller.Initialize",
            json!({"credential":credential}),
        )?)
        .map_err(|_| invalid("invalid Cluster controller response"))
    }

    pub fn rebind_cluster_controller(
        &self,
        controller: &ResourceRef,
        credential: &ResourceRef,
    ) -> ApiResult<ClusterController> {
        serde_json::from_value(self.call(
            "Cluster.Controller.RebindCredential",
            json!({"controller":controller,"credential":credential}),
        )?)
        .map_err(|_| invalid("invalid Cluster controller response"))
    }

    pub fn node_credential(&self) -> ApiResult<NodeCredential> {
        serde_json::from_value(self.call("Node.Credential.Get", json!({}))?)
            .map_err(|_| invalid("invalid Node credential response"))
    }

    /// Use no revision for initial enrollment and the exact current revision for rotation.
    pub fn rotate_node_credential(&self, revision: Option<&str>) -> ApiResult<NodeCredential> {
        serde_json::from_value(self.call(
            "Node.Credential.Rotate",
            json!({"expected_version":revision}),
        )?)
        .map_err(|_| invalid("invalid Node credential response"))
    }

    pub fn revoke_node_credential(&self, revision: &str) -> ApiResult<NodeCredential> {
        serde_json::from_value(self.call(
            "Node.Credential.Revoke",
            json!({"expected_version":revision}),
        )?)
        .map_err(|_| invalid("invalid Node credential response"))
    }

    pub fn prove_node_credential(
        &self,
        challenge: &NodeJoinChallengeInput,
    ) -> ApiResult<SignedNodeJoinProof> {
        serde_json::from_value(self.call_params("Node.Credential.Prove", challenge)?)
            .map_err(|_| invalid("invalid signed Node proof response"))
    }

    /// Issue a challenge for the active public credential obtained through a trusted channel.
    pub fn prepare_node_join_challenge(
        &self,
        credential: &NodeCredential,
        ttl_seconds: u32,
    ) -> ApiResult<NodeJoinChallenge> {
        serde_json::from_value(self.call(
            "Cluster.JoinChallenge.Prepare",
            json!({"credential":credential,"ttl_seconds":ttl_seconds}),
        )?)
        .map_err(|_| invalid("invalid Node join challenge response"))
    }

    pub fn node_join_challenge(&self, id: &str) -> ApiResult<NodeJoinChallenge> {
        serde_json::from_value(self.call("Cluster.JoinChallenge.Get", json!({"id":id}))?)
            .map_err(|_| invalid("invalid Node join challenge response"))
    }

    /// Scope a challenge to the exact active credential binding of a local Cluster controller.
    pub fn prepare_cluster_scoped_join_challenge(
        &self,
        controller: &ResourceRef,
        credential: &NodeCredential,
        ttl_seconds: u32,
    ) -> ApiResult<NodeJoinChallenge> {
        serde_json::from_value(self.call(
            "Cluster.JoinChallenge.Prepare",
            json!({"controller":controller,"credential":credential,"ttl_seconds":ttl_seconds}),
        )?)
        .map_err(|_| invalid("invalid scoped Node join challenge response"))
    }

    pub fn confirm_node_join_challenge(
        &self,
        challenge: &ResourceRef,
        signed: &SignedNodeJoinProof,
    ) -> ApiResult<NodeJoinChallenge> {
        serde_json::from_value(self.call(
            "Cluster.JoinChallenge.Confirm",
            json!({"challenge":challenge,"signed":signed}),
        )?)
        .map_err(|_| invalid("invalid Node join confirmation response"))
    }

    pub fn cancel_node_join_challenge(
        &self,
        challenge: &ResourceRef,
    ) -> ApiResult<NodeJoinChallenge> {
        serde_json::from_value(self.call(
            "Cluster.JoinChallenge.Cancel",
            json!({"challenge":challenge}),
        )?)
        .map_err(|_| invalid("invalid Node join cancellation response"))
    }

    pub fn attest_cluster_join_challenge(
        &self,
        challenge: &ResourceRef,
    ) -> ApiResult<SignedClusterJoinOffer> {
        serde_json::from_value(self.call(
            "Cluster.JoinChallenge.Attest",
            json!({"challenge":challenge}),
        )?)
        .map_err(|_| invalid("invalid signed Cluster join offer response"))
    }

    pub fn prove_cluster_join_offer(
        &self,
        offer: &SignedClusterJoinOffer,
        cluster: &ClusterController,
        controller: &NodeCredential,
    ) -> ApiResult<SignedNodeJoinProof> {
        serde_json::from_value(self.call(
            "Node.Credential.ProveForCluster",
            json!({"offer":offer,"cluster":cluster,"controller":controller}),
        )?)
        .map_err(|_| invalid("invalid signed Node proof response"))
    }

    pub fn confirm_cluster_join_offer(
        &self,
        offer: &SignedClusterJoinOffer,
        peer_proof: &SignedNodeJoinProof,
    ) -> ApiResult<NodeJoinChallenge> {
        serde_json::from_value(self.call(
            "Cluster.JoinChallenge.Confirm",
            json!({
                "challenge":offer.challenge.reference,"signed":peer_proof,"offer":offer
            }),
        )?)
        .map_err(|_| invalid("invalid authenticated Cluster join confirmation response"))
    }
}

pub fn valid_node_join_challenge(challenge: &str) -> bool {
    challenge.len() == 64
        && challenge
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn canonical_bytes(encoded: &str, length: usize) -> ApiResult<Vec<u8>> {
    if encoded.len() != length.div_ceil(3) * 4 {
        return Err(ApiError::new("InvalidArgument", "invalid Node proof base64 length").into());
    }
    STANDARD
        .decode(encoded)
        .ok()
        .filter(|bytes| bytes.len() == length && STANDARD.encode(bytes) == encoded)
        .ok_or_else(|| {
            ApiError::new("InvalidArgument", "invalid Node proof base64 encoding").into()
        })
}

impl SignedNodeJoinProof {
    /// The caller supplies its independently trusted active credential and its one-time challenge.
    pub fn verify(
        &self,
        trusted: &NodeCredential,
        audience: &str,
        challenge: &str,
    ) -> ApiResult<()> {
        if !valid_node_join_challenge(challenge) || audience.is_empty() {
            return Err(ApiError::new(
                "InvalidArgument",
                "invalid Node proof challenge or audience",
            )
            .into());
        }
        if trusted.algorithm != "Ed25519"
            || trusted.lifecycle != NodeCredentialState::Active
            || trusted.generation == 0
            || self.reference != trusted.reference
            || self.proof.credential != trusted.reference
            || self.proof.node_id != trusted.node_id
            || self.proof.domain != NODE_JOIN_PROOF_DOMAIN
            || self.proof.audience != audience
            || self.proof.challenge != challenge
        {
            return Err(ApiError::new(
                "PreconditionFailed",
                "Node proof does not match the trusted challenge and credential",
            )
            .into());
        }
        let key = canonical_bytes(&trusted.public_key, 32)?;
        let signature = canonical_bytes(&self.signature, 64)?;
        let proof = serde_json::to_value(&self.proof)
            .map_err(|_| ApiError::new("InvalidArgument", "invalid Node proof payload"))?;
        UnparsedPublicKey::new(&ED25519, key)
            .verify(&canonical(&proof), &signature)
            .map_err(|_| ApiError::new("IntegrityMismatch", "invalid Node proof signature").into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ring::signature::{Ed25519KeyPair, KeyPair};

    #[test]
    fn verifies_only_the_pinned_node_active_reference_and_challenge() {
        let key = Ed25519KeyPair::from_seed_unchecked(&[41; 32]).unwrap();
        let reference = ResourceRef {
            resource_id: "node-credential-qa".into(),
            version: "r1".into(),
            digest: format!("sha256:{}", "0".repeat(64)),
        };
        let mut credential = NodeCredential {
            reference: reference.clone(),
            node_id: "node-qa".into(),
            generation: 1,
            algorithm: "Ed25519".into(),
            public_key: STANDARD.encode(key.public_key().as_ref()),
            lifecycle: NodeCredentialState::Active,
        };
        let challenge = "a1".repeat(32);
        let proof = NodeJoinProof {
            domain: NODE_JOIN_PROOF_DOMAIN.into(),
            node_id: credential.node_id.clone(),
            credential: reference.clone(),
            audience: "cluster-qa".into(),
            challenge: challenge.clone(),
        };
        let mut signed = SignedNodeJoinProof {
            reference,
            signature: STANDARD.encode(
                key.sign(&canonical(&serde_json::to_value(&proof).unwrap()))
                    .as_ref(),
            ),
            proof,
        };
        signed
            .verify(&credential, "cluster-qa", &challenge)
            .unwrap();
        assert_eq!(
            signed
                .verify(&credential, "wrong-cluster", &challenge)
                .unwrap_err()
                .code,
            "PreconditionFailed"
        );
        assert_eq!(
            signed
                .verify(&credential, "cluster-qa", &"f".repeat(64))
                .unwrap_err()
                .code,
            "PreconditionFailed"
        );
        credential.lifecycle = NodeCredentialState::Revoked;
        assert_eq!(
            signed
                .verify(&credential, "cluster-qa", &challenge)
                .unwrap_err()
                .code,
            "PreconditionFailed"
        );
        credential.lifecycle = NodeCredentialState::Active;
        signed.signature = STANDARD.encode([0u8; 64]);
        assert_eq!(
            signed
                .verify(&credential, "cluster-qa", &challenge)
                .unwrap_err()
                .code,
            "IntegrityMismatch"
        );
    }
}

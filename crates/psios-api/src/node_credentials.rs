use crate::{ApiError, ApiResult, ResourceRef, canonical};
use base64::{Engine, engine::general_purpose::STANDARD};
use ring::signature::{ED25519, UnparsedPublicKey};
use serde::{Deserialize, Serialize};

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

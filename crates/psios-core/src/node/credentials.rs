//! A separately generated signing key for the existing local Node authority.
use crate::{
    Result,
    db::{Db, Doc},
    decode, err, label, policy, require,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use psios_api::{
    ClusterController, NODE_CLUSTER_PROTOCOL, NODE_JOIN_PROOF_DOMAIN, NodeClusterProfile,
    NodeClusterWorkAvailability, NodeCredential, NodeJoinProof, ResourceRef,
    SignedClusterJoinOffer, SignedNodeClusterProfile, SignedNodeJoinProof, canonical,
    valid_node_join_challenge,
};
use ring::{
    rand::{SecureRandom, SystemRandom},
    signature::{Ed25519KeyPair, KeyPair},
};
use serde::Deserialize;
use serde_json::{Value, json};
use zeroize::Zeroizing;

pub(crate) const FORMAT: u32 = super::flatpak::FORMAT + 1;
const PURPOSE: &str = policy::secrets::NODE_CREDENTIAL_USE;
pub(crate) const ID_PREFIX: &str = "node-credential-";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Empty {}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Rotate {
    expected_version: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Revoke {
    expected_version: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Prove {
    credential: ResourceRef,
    audience: String,
    challenge: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ClusterOffer {
    offer: SignedClusterJoinOffer,
    cluster: ClusterController,
    controller: NodeCredential,
}

fn current(db: &Db<'_>) -> Result<(String, String, Option<Doc>)> {
    let node = db.meta("authority")?;
    db.of(&node, "Node")?;
    let id = format!("{ID_PREFIX}{node}");
    let credential = db.find(&id)?;
    if let Some(secret) = &credential {
        verify_record(secret, &node)?;
    }
    Ok((node, id, credential))
}

pub(crate) fn verify_record(secret: &Doc, node: &str) -> Result<()> {
    let key_is_canonical = secret.body["public_key"].as_str().is_some_and(|key| {
        key.len() == 44
            && STANDARD
                .decode(key)
                .ok()
                .is_some_and(|bytes| bytes.len() == 32 && STANDARD.encode(bytes) == key)
    });
    require(
        secret.id.strip_prefix(ID_PREFIX) == Some(node)
            && secret.kind == "Secret"
            && secret.owner == policy::SYSTEM
            && secret.spec["use"] == PURPOSE
            && secret.spec["node_id"] == node
            && secret.spec["algorithm"] == "Ed25519"
            && secret.body["use"] == PURPOSE
            && secret.body["node_id"] == node
            && secret.body["algorithm"] == "Ed25519"
            && matches!(
                secret.body["lifecycle"].as_str(),
                Some("Active" | "Revoked")
            )
            && secret.body["key_version"]
                .as_u64()
                .is_some_and(|version| version > 0)
            && key_is_canonical,
        "RecoveryRequired",
        "node credential does not belong to this authority",
    )
}

pub(crate) fn verified_key(secret: &Doc, material: &[u8]) -> Result<Ed25519KeyPair> {
    require(
        material.len() == 44,
        "RecoveryRequired",
        "invalid node credential vault material",
    )?;
    let seed = Zeroizing::new(
        STANDARD
            .decode(material)
            .map_err(|_| err("RecoveryRequired", "invalid node credential vault material"))?,
    );
    let pair = Ed25519KeyPair::from_seed_unchecked(&seed)
        .map_err(|_| err("RecoveryRequired", "invalid node credential seed"))?;
    require(
        secret.body["public_key"] == STANDARD.encode(pair.public_key().as_ref()),
        "RecoveryRequired",
        "node credential public key disagrees with the vault",
    )?;
    Ok(pair)
}

pub(crate) fn public(credential: &Doc) -> Value {
    json!({"reference":credential.reference(),"node_id":credential.body["node_id"],
        "generation":credential.body["key_version"],"algorithm":credential.body["algorithm"],
        "public_key":credential.body["public_key"],"lifecycle":credential.body["lifecycle"]})
}

pub(crate) fn get(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let _: Empty = decode(params)?;
    let (_, _, credential) = current(db)?;
    let credential =
        credential.ok_or_else(|| err("NotFound", "node credential is not enrolled"))?;
    Ok(public(&credential))
}

pub(crate) fn rotate(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: Rotate = decode(params)?;
    let (node, id, prior) = current(db)?;
    require(
        prior.as_ref().map(Doc::version) == request.expected_version,
        "PreconditionFailed",
        "node credential revision changed",
    )?;
    let generation = prior
        .as_ref()
        .map_or(0, |secret| secret.body["key_version"].as_u64().unwrap());
    let generation = generation
        .checked_add(1)
        .ok_or_else(|| err("QuotaExceeded", "node credential generation exhausted"))?;
    let mut seed = Zeroizing::new([0u8; 32]);
    SystemRandom::new()
        .fill(seed.as_mut())
        .map_err(|_| err("InternalError", "entropy unavailable"))?;
    let pair = Ed25519KeyPair::from_seed_unchecked(seed.as_ref())
        .map_err(|_| err("InternalError", "node credential generation failed"))?;
    let spec = json!({"node_id":node,"use":PURPOSE,"algorithm":"Ed25519"});
    let mut body = spec.clone();
    body["lifecycle"] = json!("Active");
    body["key_version"] = json!(generation);
    body["public_key"] = json!(STANDARD.encode(pair.public_key().as_ref()));
    let credential = if let Some(prior) = prior {
        db.update(&prior, spec, body)?
    } else {
        db.create("Secret", &id, policy::SYSTEM, spec, body)?
    };
    let material = Zeroizing::new(STANDARD.encode(seed.as_ref()));
    policy::secrets::seal_node_credential(db, &credential, &material)?;
    Ok(public(&credential))
}

pub(crate) fn revoke(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: Revoke = decode(params)?;
    let (_, _, credential) = current(db)?;
    let credential =
        credential.ok_or_else(|| err("NotFound", "node credential is not enrolled"))?;
    credential.cas(&request.expected_version)?;
    require(
        credential.body["lifecycle"] == "Active",
        "PreconditionFailed",
        "node credential is already revoked",
    )?;
    let removed =
        db.c.execute("DELETE FROM secrets WHERE id=?1", [&credential.id])?;
    require(
        removed == 1,
        "RecoveryRequired",
        "active node credential has no vault payload",
    )?;
    let mut body = credential.body.clone();
    body["lifecycle"] = json!("Revoked");
    Ok(public(&db.status(&credential, body)?))
}

pub(crate) fn prove(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: Prove = decode(params)?;
    label(&request.audience)?;
    require(
        valid_node_join_challenge(&request.challenge),
        "InvalidArgument",
        "node challenge must contain 32 bytes in lowercase hexadecimal",
    )?;
    let (node, _, credential) = current(db)?;
    let credential =
        credential.ok_or_else(|| err("NotFound", "node credential is not enrolled"))?;
    let reference = credential.reference();
    let current_reference: ResourceRef = decode(&reference)?;
    require(
        request.credential == current_reference && credential.body["lifecycle"] == "Active",
        "PreconditionFailed",
        "node credential is no longer current and active",
    )?;
    let material = policy::secrets::node_credential_material(db, &credential)?;
    let pair = verified_key(&credential, &material)?;
    let proof = NodeJoinProof {
        domain: NODE_JOIN_PROOF_DOMAIN.to_owned(),
        node_id: node,
        credential: current_reference.clone(),
        audience: request.audience,
        challenge: request.challenge,
    };
    let signature = pair.sign(&canonical(&serde_json::to_value(&proof)?));
    Ok(serde_json::to_value(SignedNodeJoinProof {
        reference: current_reference,
        proof,
        signature: STANDARD.encode(signature.as_ref()),
    })?)
}

fn verified_offer(
    db: &Db<'_>,
    actor: &str,
    params: &Value,
) -> Result<(ClusterOffer, NodeCredential)> {
    policy::admin(actor)?;
    let request: ClusterOffer = decode(params)?;
    let local: NodeCredential = decode(&get(db, actor, &json!({}))?)?;
    request
        .offer
        .verify(&request.cluster, &request.controller, &local)?;
    Ok((request, local))
}

pub(crate) fn prove_for_cluster(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    let (request, _) = verified_offer(db, actor, params)?;
    let nonce = request.offer.peer_proof_nonce()?;
    let mut signing = request.offer.challenge.signing_request;
    signing.challenge = nonce;
    prove(db, actor, &serde_json::to_value(signing)?)
}

pub(crate) fn profile_for_cluster(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    let (request, local) = verified_offer(db, actor, params)?;
    let boot_id = crate::linux_clock::boot_id()?;
    let node = db.of(&local.node_id, "Node")?;
    require(
        node.owner == policy::SYSTEM && node.body["boot_id"] == boot_id,
        "RecoveryRequired",
        "local Node state belongs to a different boot",
    )?;
    let (admission, mode) = super::work_admission::current(db)?;
    let work_availability = NodeClusterWorkAvailability {
        node_revision: decode(&node.reference())?,
        admission_revision: decode(&admission.reference())?,
        scheduling: decode(&node.body["scheduling"])
            .map_err(|_| err("RecoveryRequired", "invalid local Node scheduling mode"))?,
        admission: mode.mode,
        ordinary_queue_has_capacity: crate::broker::admission::ordinary_queue_has_capacity(db)?,
    };
    let profile = NodeClusterProfile {
        node_id: local.node_id,
        credential: local.reference,
        api_version: psios_api::VERSION.to_owned(),
        core_version: env!("CARGO_PKG_VERSION").to_owned(),
        cluster_protocol: NODE_CLUSTER_PROTOCOL,
        platform: std::env::consts::OS.to_owned(),
        architecture: std::env::consts::ARCH.to_owned(),
        boot_id,
        work_availability: Some(work_availability),
    };
    let nonce = profile.offer_nonce(&request.offer)?;
    let mut signing = request.offer.challenge.signing_request;
    signing.challenge = nonce;
    let proof = decode(&prove(db, actor, &serde_json::to_value(signing)?)?)?;
    Ok(serde_json::to_value(SignedNodeClusterProfile {
        profile,
        proof,
    })?)
}

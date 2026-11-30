//! Local controller-side verification of a prospective Node's pinned credential.
pub(crate) mod controller;
pub(crate) mod member;
pub(crate) mod profile;
pub(crate) mod verify;

use crate::{
    Result, after,
    db::{Db, Doc},
    decode, err, label, now, policy, require,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use psios_api::{
    ClusterJoinEvidence, ClusterJoinTranscript, NodeCredential, NodeCredentialState,
    NodeJoinChallenge, ResourceRef, SignedClusterJoinOffer, SignedNodeJoinProof, canonical, sha256,
};
use ring::rand::{SecureRandom, SystemRandom};
use rusqlite::params;
use serde::Deserialize;
use serde_json::{Value, json};

pub(crate) const JOIN_FORMAT: u32 = crate::mcp_tasks::FLATPAK_RUNTIME_BINDING_FORMAT + 1;
pub(crate) const CANCEL_FORMAT: u32 = JOIN_FORMAT + 1;
pub(crate) const CONTROLLER_FORMAT: u32 = CANCEL_FORMAT + 1;
pub(crate) const OFFER_RECEIPT_FORMAT: u32 = CONTROLLER_FORMAT + 1;
pub(crate) const MEMBER_FORMAT: u32 = OFFER_RECEIPT_FORMAT + 1;
pub(crate) const TRANSCRIPT_FORMAT: u32 = MEMBER_FORMAT + 1;
pub(crate) const PROFILE_FORMAT: u32 = TRANSCRIPT_FORMAT + 1;
pub(crate) const WORK_AVAILABILITY_FORMAT: u32 = PROFILE_FORMAT + 1;
pub(crate) const COMPATIBILITY_EVIDENCE_FORMAT: u32 = WORK_AVAILABILITY_FORMAT + 1;
pub(crate) const JOIN_CHALLENGE_KIND: &str = "NodeJoinChallenge";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Prepare {
    credential: NodeCredential,
    ttl_seconds: u32,
    controller: Option<ResourceRef>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Confirm {
    challenge: ResourceRef,
    signed: SignedNodeJoinProof,
    offer: Option<SignedClusterJoinOffer>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ExactChallenge {
    challenge: ResourceRef,
}

fn valid_pin(credential: &NodeCredential, local: &str) -> Result<()> {
    label(&credential.node_id)?;
    let canonical_node = credential
        .node_id
        .strip_prefix("node-")
        .and_then(|value| uuid::Uuid::parse_str(value).ok())
        .is_some_and(|uuid| !uuid.is_nil() && format!("node-{uuid}") == credential.node_id);
    let reference = &credential.reference;
    let valid_version = reference
        .version
        .strip_prefix('r')
        .and_then(|value| value.parse::<u64>().ok())
        .is_some_and(|version| version > 0 && format!("r{version}") == reference.version);
    let valid_digest = reference
        .digest
        .strip_prefix("sha256:")
        .is_some_and(psios_api::valid_node_join_challenge);
    let valid_key = credential.public_key.len() == 44
        && STANDARD
            .decode(&credential.public_key)
            .ok()
            .is_some_and(|bytes| {
                bytes.len() == 32 && STANDARD.encode(bytes) == credential.public_key
            });
    require(
        canonical_node
            && credential.node_id != local
            && credential.algorithm == "Ed25519"
            && credential.lifecycle == NodeCredentialState::Active
            && credential.generation > 0
            && reference.resource_id == format!("node-credential-{}", credential.node_id)
            && valid_version
            && valid_digest
            && valid_key,
        "InvalidArgument",
        "expected an independently pinned active credential of another Node",
    )
}

fn live(db: &Db<'_>, record: &Doc, clock: &policy::deadline::Clock) -> Result<bool> {
    let deadline = record.body["deadline_boot_ms"]
        .as_i64()
        .ok_or_else(|| err("RecoveryRequired", "invalid Node join challenge deadline"))?;
    Ok(record.body["boot_id"] == clock.boot.boot_id
        && record.body["time_namespace"] == clock.time_ns
        && record.body["incarnation"] == db.incarnation
        && deadline > clock.boot.millis)
}

fn validate_record(record: &Doc) -> Result<()> {
    require(
        record.body["challenge_digest"] == sha256(&canonical(&record.spec))
            && matches!(
                record.body["lifecycle"].as_str(),
                Some("Pending" | "Consumed" | "Cancelled")
            ),
        "RecoveryRequired",
        "invalid stored Node join challenge",
    )
}

fn public(record: &Doc, expired: bool) -> Value {
    let lifecycle = if expired {
        json!("Expired")
    } else {
        record.body["lifecycle"].clone()
    };
    let mut response = json!({"reference":record.reference(),"lifecycle":lifecycle,"peer_node_id":record.spec["credential"]["node_id"],
        "credential":record.spec["credential"]["reference"],"audience":record.spec["audience"],
        "challenge":record.spec["challenge"],"expires_at":record.spec["expires_at"],
        "confirmation":record.body.get("confirmation")});
    if let Some(cancellation) = record.body.get("cancellation") {
        response["cancellation"] = cancellation.clone();
    }
    if let Some(controller) = record.spec.get("controller") {
        response["controller"] = controller.clone();
    }
    response
}

pub(crate) fn prepare(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: Prepare = decode(params)?;
    require(
        (1..=120).contains(&request.ttl_seconds),
        "InvalidArgument",
        "Node join challenge lifetime must be 1–120 seconds",
    )?;
    let local = db.meta("authority")?;
    db.of(&local, "Node")?;
    valid_pin(&request.credential, &local)?;
    let audience = match &request.controller {
        Some(reference) => controller::scope(db, actor, reference)?.0.cluster_id,
        None => local,
    };
    let clock = policy::deadline::Clock::sample()?;
    let (active, same_peer): (u32, u32) = db.c.query_row(
        "SELECT count(*), coalesce(sum((spec->'credential'->>'node_id')=?1),0) FROM current
         WHERE kind=?2 AND body->>'lifecycle'='Pending' AND body->>'boot_id'=?3
           AND body->>'time_namespace'=?4 AND body->>'incarnation'=?5 AND body->>'deadline_boot_ms'>?6",
        params![request.credential.node_id, JOIN_CHALLENGE_KIND, clock.boot.boot_id, clock.time_ns,
            db.incarnation, clock.boot.millis],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    require(
        same_peer == 0,
        "Conflict",
        "a current challenge exists for this Node",
    )?;
    require(
        active < 32,
        "QuotaExceeded",
        "too many pending Node join challenges",
    )?;
    let mut nonce = [0u8; 32];
    SystemRandom::new()
        .fill(&mut nonce)
        .map_err(|_| err("InternalError", "entropy unavailable"))?;
    let challenge = nonce
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>();
    let deadline = clock
        .boot
        .millis
        .saturating_add(i64::from(request.ttl_seconds) * 1_000);
    let id = psios_api::id("node-join-challenge");
    let mut spec = json!({"credential":request.credential,"audience":audience,
        "challenge":challenge,"expires_at":after(i64::from(request.ttl_seconds))});
    if let Some(reference) = request.controller {
        spec["controller"] = serde_json::to_value(reference)?;
    }
    let challenge_digest = sha256(&canonical(&spec));
    let record = db.create(JOIN_CHALLENGE_KIND, &id, actor, spec,
        json!({"lifecycle":"Pending","boot_id":clock.boot.boot_id,"time_namespace":clock.time_ns,
            "incarnation":db.incarnation,"deadline_boot_ms":deadline,"challenge_digest":challenge_digest}))?;
    Ok(public(&record, false))
}

pub(crate) fn get(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: crate::ById = decode(params)?;
    let record = db.of(&request.id, JOIN_CHALLENGE_KIND)?;
    validate_record(&record)?;
    let expired = record.body["lifecycle"] == "Pending"
        && !live(db, &record, &policy::deadline::Clock::sample()?)?;
    Ok(public(&record, expired))
}

pub(crate) fn confirm(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: Confirm = decode(params)?;
    let record = db.of(&request.challenge.resource_id, JOIN_CHALLENGE_KIND)?;
    validate_record(&record)?;
    require(
        record.body["lifecycle"] != "Cancelled",
        "PreconditionFailed",
        "Node join challenge was cancelled",
    )?;
    let expected = serde_json::to_value(&request.challenge)?;
    let proof_digest = sha256(&canonical(&serde_json::to_value(&request.signed)?));
    let offer_digest = request
        .offer
        .as_ref()
        .map(|offer| sha256(&canonical(&json!(offer))));
    if record.body["lifecycle"] == "Consumed" {
        require(
            record.body["confirmation"]["challenge_ref"] == expected
                && record.body["confirmation"]["proof_digest"] == proof_digest
                && record.body["confirmation"]["offer_digest"] == json!(offer_digest),
            "PreconditionFailed",
            "Node join challenge was already consumed",
        )?;
        return Ok(public(&record, false));
    }
    require(
        record.reference() == expected,
        "PreconditionFailed",
        "Node join challenge revision changed",
    )?;
    require(
        live(db, &record, &policy::deadline::Clock::sample()?)?,
        "DeadlineExceeded",
        "Node join challenge expired",
    )?;
    let credential = decode(&record.spec["credential"])?;
    let audience = record.spec["audience"]
        .as_str()
        .ok_or_else(|| err("RecoveryRequired", "Node join challenge has no audience"))?;
    let scope = record
        .spec
        .get("controller")
        .map(|reference| controller::scope(db, actor, &decode(reference)?))
        .transpose()?;
    let scoped_audience = match &scope {
        Some((controller, _)) => controller.cluster_id.clone(),
        None => db.meta("authority")?,
    };
    require(
        audience == scoped_audience,
        "RecoveryRequired",
        "Node join challenge belongs to another authority",
    )?;
    let nonce = if let Some(offer) = &request.offer {
        let (controller, key) = scope.as_ref().ok_or_else(|| {
            err(
                "PreconditionFailed",
                "an authenticated offer requires a Cluster-scoped challenge",
            )
        })?;
        let pending: NodeJoinChallenge = decode(&public(&record, false))?;
        require(
            offer.challenge == pending,
            "PreconditionFailed",
            "signed offer names another challenge",
        )?;
        offer.verify(controller, key, &credential)?;
        offer.peer_proof_nonce()?
    } else {
        record.spec["challenge"]
            .as_str()
            .ok_or_else(|| err("RecoveryRequired", "Node join challenge has no nonce"))?
            .to_owned()
    };
    request.signed.verify(&credential, audience, &nonce)?;
    let mut body = record.body.clone();
    body["lifecycle"] = json!("Consumed");
    body["confirmation"] =
        json!({"challenge_ref":expected,"proof_digest":proof_digest,"confirmed_at":now()});
    if let Some((offer, digest)) = request.offer.zip(offer_digest) {
        let (cluster, controller) = scope.ok_or_else(|| {
            err(
                "RecoveryRequired",
                "authenticated offer has no Cluster binding",
            )
        })?;
        body["confirmation"]["offer_digest"] = json!(digest);
        body["authenticated_transcript"] = serde_json::to_value(ClusterJoinTranscript {
            cluster,
            controller,
            peer: credential,
            offer,
            peer_proof: request.signed,
        })?;
    }
    Ok(public(&db.status(&record, body)?, false))
}

fn stored_evidence(record: &Doc) -> Result<Option<ClusterJoinEvidence>> {
    let Some(transcript) = record.body.get("authenticated_transcript") else {
        return Ok(None);
    };
    let decode_evidence = || -> Result<ClusterJoinEvidence> {
        Ok(ClusterJoinEvidence {
            reference: decode(&record.reference())?,
            confirmation: decode(&record.body["confirmation"])?,
            transcript: decode(transcript)?,
        })
    };
    let evidence = decode_evidence()
        .map_err(|_| err("RecoveryRequired", "invalid stored Cluster join transcript"))?;
    require(
        serde_json::to_value(&evidence.transcript.peer)? == record.spec["credential"]
            && serde_json::to_value(&evidence.transcript.cluster.reference)?
                == record.spec["controller"],
        "RecoveryRequired",
        "stored Cluster join transcript disagrees with the challenge pin",
    )?;
    Ok(Some(evidence))
}

pub(crate) fn export_evidence(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: ExactChallenge = decode(params)?;
    let record = db.of(&request.challenge.resource_id, JOIN_CHALLENGE_KIND)?;
    validate_record(&record)?;
    require(
        record.body["lifecycle"] == "Consumed"
            && record.reference() == serde_json::to_value(&request.challenge)?,
        "PreconditionFailed",
        "expected the exact consumed Cluster challenge revision",
    )?;
    let evidence = stored_evidence(&record)?.ok_or_else(|| {
        err(
            "UnsupportedCapability",
            "a full transcript is unavailable for this confirmation",
        )
    })?;
    let transcript = &evidence.transcript;
    evidence
        .verify(
            &request.challenge,
            &transcript.cluster,
            &transcript.controller,
            &transcript.peer,
        )
        .map_err(|_| {
            err(
                "RecoveryRequired",
                "stored Cluster join transcript failed verification",
            )
        })?;
    Ok(serde_json::to_value(evidence)?)
}

pub(crate) fn cancel(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: ExactChallenge = decode(params)?;
    let record = db.of(&request.challenge.resource_id, JOIN_CHALLENGE_KIND)?;
    validate_record(&record)?;
    let expected = serde_json::to_value(&request.challenge)?;
    if record.body["lifecycle"] == "Cancelled" {
        require(
            record.body["cancellation"]["challenge_ref"] == expected,
            "PreconditionFailed",
            "Node join challenge revision changed",
        )?;
        return Ok(public(&record, false));
    }
    require(
        record.body["lifecycle"] == "Pending" && record.reference() == expected,
        "PreconditionFailed",
        "expected the original pending Node join challenge revision",
    )?;
    require(
        live(db, &record, &policy::deadline::Clock::sample()?)?,
        "DeadlineExceeded",
        "Node join challenge expired",
    )?;
    let mut body = record.body.clone();
    body["lifecycle"] = json!("Cancelled");
    body["cancellation"] = json!({"challenge_ref":expected,"cancelled_at":now()});
    Ok(public(&db.status(&record, body)?, false))
}

pub(crate) fn attest(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: ExactChallenge = decode(params)?;
    let record = db.of(&request.challenge.resource_id, JOIN_CHALLENGE_KIND)?;
    validate_record(&record)?;
    require(
        record.body["lifecycle"] == "Pending"
            && record.reference() == serde_json::to_value(request.challenge)?,
        "PreconditionFailed",
        "expected the original pending Cluster join challenge revision",
    )?;
    require(
        live(db, &record, &policy::deadline::Clock::sample()?)?,
        "DeadlineExceeded",
        "Node join challenge expired",
    )?;
    let challenge: NodeJoinChallenge = decode(&public(&record, false))?;
    let reference = challenge.controller.as_ref().ok_or_else(|| {
        err(
            "InvalidArgument",
            "attestation requires a Cluster-scoped challenge",
        )
    })?;
    let (controller, credential) = controller::scope(db, actor, reference)?;
    require(
        challenge.signing_request.audience == controller.cluster_id,
        "RecoveryRequired",
        "Node join challenge belongs to another Cluster",
    )?;
    let signed = crate::node::credentials::prove(
        db,
        actor,
        &json!({
            "credential":credential.reference,
            "audience":challenge.peer_node_id,
            "challenge":challenge.controller_offer_nonce()?
        }),
    )?;
    Ok(serde_json::to_value(SignedClusterJoinOffer {
        challenge,
        controller_proof: decode(&signed)?,
    })?)
}

//! Verify and record a signed platform observation before Member readiness.
use super::{JOIN_CHALLENGE_KIND, controller, live, member, stored_evidence, validate_record};
use crate::{Result, db::Db, decode, err, now, policy, require};
use psios_api::{
    ClusterMember, ClusterMemberCompatibilityEvidence, NODE_CLUSTER_PROTOCOL, ResourceRef,
    SignedNodeClusterProfile,
};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RecordCompatibility {
    member: ResourceRef,
    controller: ResourceRef,
    confirmation: ResourceRef,
    signed: SignedNodeClusterProfile,
}

pub(crate) fn record(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: RecordCompatibility = decode(params)?;
    let (cluster, controller_key) = controller::scope(db, actor, &request.controller)?;
    let member = member::member(db, &request.member.resource_id)?;
    require(
        member.body["lifecycle"] == "Joining" && member.body["cluster_id"] == cluster.cluster_id,
        "PreconditionFailed",
        "expected a Joining Member of the current Cluster",
    )?;
    let expected = serde_json::to_value(&request.member)?;
    let confirmation_ref = serde_json::to_value(&request.confirmation)?;
    let digest = request.signed.digest();
    let prior = &member.body["compatibility"];
    if prior["source_member"] == expected
        && prior["confirmation"] == confirmation_ref
        && prior["proof_digest"] == digest
    {
        return Ok(member::public(&member));
    }
    require(
        member.reference() == expected,
        "PreconditionFailed",
        "Member revision changed",
    )?;

    let confirmed = db.of(&request.confirmation.resource_id, JOIN_CHALLENGE_KIND)?;
    validate_record(&confirmed)?;
    require(
        confirmed.reference() == confirmation_ref
            && confirmed.body["lifecycle"] == "Consumed"
            && confirmed.spec["controller"] == serde_json::to_value(request.controller)?,
        "PreconditionFailed",
        "expected an authenticated confirmation under the current Cluster binding",
    )?;
    require(
        live(db, &confirmed, &policy::deadline::Clock::sample()?)?,
        "DeadlineExceeded",
        "Node compatibility observation expired",
    )?;
    let evidence = stored_evidence(&confirmed)?.ok_or_else(|| {
        err(
            "UnsupportedCapability",
            "compatibility requires a full signed transcript",
        )
    })?;
    let transcript = &evidence.transcript;
    require(
        member.body["node_id"] == transcript.peer.node_id
            && member.body["credential"] == serde_json::to_value(&transcript.peer.reference)?,
        "PreconditionFailed",
        "confirmation belongs to another Member credential",
    )?;
    evidence.verify(
        &request.confirmation,
        &cluster,
        &controller_key,
        &transcript.peer,
    )?;
    request.signed.verify(
        &transcript.offer,
        &cluster,
        &controller_key,
        &transcript.peer,
    )?;

    let sequence: i64 = db.c.query_row(
        "SELECT seq FROM current WHERE id=?1",
        [&confirmed.id],
        |row| row.get(0),
    )?;
    if !prior.is_null() {
        let previous = prior["confirmation_sequence"]
            .as_str()
            .and_then(|value| value.parse::<i64>().ok())
            .ok_or_else(|| {
                err(
                    "RecoveryRequired",
                    "invalid Member compatibility observation sequence",
                )
            })?;
        require(
            sequence > previous,
            "PreconditionFailed",
            "a newer Member compatibility observation already exists",
        )?;
    }
    let node = request.signed.profile;
    let compatible = node.api_version == psios_api::VERSION
        && node.cluster_protocol == NODE_CLUSTER_PROTOCOL
        && node.platform == "linux"
        && node.architecture == std::env::consts::ARCH;
    let verdict = if compatible {
        "Compatible"
    } else {
        "Incompatible"
    };
    let mut body = member.body.clone();
    body["compatibility_proof"] = serde_json::to_value(&request.signed.proof)?;
    body["compatibility"] = json!({"verdict":verdict,"source_member":expected,
        "confirmation":confirmation_ref,"confirmation_sequence":sequence.to_string(),
        "proof_digest":digest,"profile":node,"observed_at":now()});
    Ok(member::public(&db.status(&member, body)?))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ExactMember {
    member: ResourceRef,
}

pub(crate) fn export(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: ExactMember = decode(params)?;
    let record = member::member(db, &request.member.resource_id)?;
    require(
        record.reference() == serde_json::to_value(&request.member)?,
        "PreconditionFailed",
        "Member revision changed",
    )?;
    let corrupt = || {
        err(
            "RecoveryRequired",
            "stored Member compatibility evidence failed verification",
        )
    };
    let view: ClusterMember = decode(&member::public(&record)).map_err(|_| corrupt())?;
    let compatibility = view.compatibility.clone().ok_or_else(|| {
        err(
            "NotFound",
            "Member does not have a compatibility observation",
        )
    })?;
    let proof = record.body.get("compatibility_proof").ok_or_else(|| {
        err(
            "UnsupportedCapability",
            "this historical compatibility observation did not retain a signature",
        )
    })?;
    let confirmed = db
        .of(&compatibility.confirmation.resource_id, JOIN_CHALLENGE_KIND)
        .map_err(|_| corrupt())?;
    validate_record(&confirmed).map_err(|_| corrupt())?;
    require(
        confirmed.reference() == serde_json::to_value(&compatibility.confirmation)?
            && confirmed.body["lifecycle"] == "Consumed",
        "RecoveryRequired",
        "compatibility receipt does not match the stored authoritative revision",
    )?;
    let join = stored_evidence(&confirmed)?.ok_or_else(corrupt)?;
    let evidence = ClusterMemberCompatibilityEvidence {
        member: request.member,
        compatibility,
        proof: decode(proof).map_err(|_| corrupt())?,
        join,
    };
    let transcript = &evidence.join.transcript;
    evidence
        .verify(
            &view,
            &transcript.cluster,
            &transcript.controller,
            &transcript.peer,
        )
        .map_err(|_| corrupt())?;
    Ok(serde_json::to_value(evidence)?)
}

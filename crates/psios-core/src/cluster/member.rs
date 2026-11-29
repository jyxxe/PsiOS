//! Enrollment records for peers with a confirmed authenticated Cluster offer.
use super::{JOIN_CHALLENGE_KIND, controller, live, validate_record};
use crate::{
    Result,
    db::{Db, Doc},
    decode, now, policy, require,
};
use psios_api::{NodeCredential, ResourceRef, valid_node_join_challenge};
use rusqlite::{OptionalExtension, params};
use serde::Deserialize;
use serde_json::{Value, json};

pub(crate) const KIND: &str = "Member";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Enroll {
    controller: ResourceRef,
    confirmation: ResourceRef,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Withdraw {
    member: ResourceRef,
}

fn valid_receipt_digest(value: &Value) -> bool {
    value
        .as_str()
        .and_then(|value| value.strip_prefix("sha256:"))
        .is_some_and(valid_node_join_challenge)
}

fn member(db: &Db<'_>, id: &str) -> Result<Doc> {
    let record = db.of(id, KIND)?;
    require(
        record.owner == policy::SYSTEM
            && matches!(record.body["lifecycle"].as_str(), Some("Joining" | "Left"))
            && record.body["controller_node"] == db.meta("authority")?,
        "RecoveryRequired",
        "stored Cluster Member does not match the local authority",
    )?;
    Ok(record)
}

fn public(record: &Doc) -> Value {
    let mut value = record.body.clone();
    value["reference"] = record.reference();
    value
}

pub(crate) fn enroll(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: Enroll = decode(params)?;
    let (cluster, _) = controller::scope(db, actor, &request.controller)?;
    let confirmation = db.of(&request.confirmation.resource_id, JOIN_CHALLENGE_KIND)?;
    validate_record(&confirmation)?;
    let expected = serde_json::to_value(&request.confirmation)?;
    let receipt = &confirmation.body["confirmation"];
    require(
        confirmation.reference() == expected
            && confirmation.body["lifecycle"] == "Consumed"
            && confirmation.spec["controller"] == serde_json::to_value(request.controller)?
            && confirmation.spec["audience"] == cluster.cluster_id
            && valid_receipt_digest(&receipt["offer_digest"])
            && valid_receipt_digest(&receipt["proof_digest"]),
        "PreconditionFailed",
        "expected a confirmed authenticated offer from the active Cluster controller",
    )?;
    let prior: Option<String> =
        db.c.query_row(
            "SELECT id FROM current WHERE kind=?1 AND body->>'cluster_id'=?2
          AND (body->'confirmation'->>'resource_id')=?3 LIMIT 1",
            params![KIND, cluster.cluster_id, request.confirmation.resource_id],
            |row| row.get(0),
        )
        .optional()?;
    if let Some(id) = prior {
        let original = member(db, &id)?;
        require(
            original.body["confirmation"] == expected,
            "RecoveryRequired",
            "Member confirmation revision disagrees",
        )?;
        return Ok(public(&original));
    }
    require(
        live(db, &confirmation, &policy::deadline::Clock::sample()?)?,
        "DeadlineExceeded",
        "Node join enrollment expired",
    )?;
    let peer: NodeCredential = decode(&confirmation.spec["credential"])?;
    let (joining, same_node): (u32, u32) = db.c.query_row(
        "SELECT count(*), coalesce(sum((body->>'node_id')=?1),0) FROM current
         WHERE kind=?2 AND body->>'cluster_id'=?3 AND body->>'lifecycle'='Joining'",
        params![peer.node_id, KIND, cluster.cluster_id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    require(
        same_node == 0,
        "Conflict",
        "this Node already has a pending membership",
    )?;
    require(
        joining < 128,
        "QuotaExceeded",
        "too many pending Cluster memberships",
    )?;
    let id = psios_api::id("cluster-member");
    let body = json!({"cluster_id":cluster.cluster_id,"controller_node":cluster.controller_node,
        "node_id":peer.node_id,"credential":peer.reference,"confirmation":expected,
        "offer_digest":receipt["offer_digest"],"proof_digest":receipt["proof_digest"],
        "lifecycle":"Joining","enrolled_at":now()});
    Ok(public(&db.create(
        KIND,
        &id,
        policy::SYSTEM,
        json!({}),
        body,
    )?))
}

pub(crate) fn get(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: crate::ById = decode(params)?;
    Ok(public(&member(db, &request.id)?))
}

pub(crate) fn withdraw(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: Withdraw = decode(params)?;
    let record = member(db, &request.member.resource_id)?;
    let expected = serde_json::to_value(request.member)?;
    if record.body["lifecycle"] == "Left" {
        require(
            record.body["withdrawn_from"] == expected,
            "PreconditionFailed",
            "Member revision changed",
        )?;
        return Ok(public(&record));
    }
    require(
        record.reference() == expected,
        "PreconditionFailed",
        "Member revision changed",
    )?;
    let mut body = record.body.clone();
    body["lifecycle"] = json!("Left");
    body["withdrawn_from"] = expected;
    body["left_at"] = json!(now());
    Ok(public(&db.status(&record, body)?))
}

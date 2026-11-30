//! Opt-in single-controller identity anchored to the existing local Node key.
use crate::{
    Result,
    db::{Db, Doc},
    decode, err,
    node::credentials,
    policy, require,
};
use psios_api::{ClusterController, NodeCredential, NodeCredentialState, ResourceRef};
use serde::Deserialize;
use serde_json::{Value, json};

pub(crate) const KIND: &str = "Cluster";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Initialize {
    credential: ResourceRef,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Rebind {
    controller: ResourceRef,
    credential: ResourceRef,
}

fn configured(db: &Db<'_>) -> Result<Option<Doc>> {
    let mut statement =
        db.c.prepare("SELECT id FROM current WHERE kind=?1 ORDER BY id LIMIT 2")?;
    let mut ids = statement.query_map([KIND], |row| row.get::<_, String>(0))?;
    let Some(id) = ids.next().transpose()? else {
        return Ok(None);
    };
    require(
        ids.next().transpose()?.is_none(),
        "RecoveryRequired",
        "multiple local Cluster controllers",
    )?;
    let record = db.of(&id, KIND)?;
    require(
        record.owner == policy::SYSTEM
            && record.body["mode"] == "SingleController"
            && record.body["controller_node"] == db.meta("authority")?,
        "RecoveryRequired",
        "stored Cluster controller does not match the local authority",
    )?;
    Ok(Some(record))
}

fn local_key(db: &Db<'_>, actor: &str) -> Result<Option<NodeCredential>> {
    match credentials::get(db, actor, &json!({})) {
        Ok(value) => Ok(Some(decode(&value)?)),
        Err(error) if error.0.code == "NotFound" => Ok(None),
        Err(error) => Err(error),
    }
}

fn active_key(db: &Db<'_>, actor: &str, expected: &ResourceRef) -> Result<NodeCredential> {
    local_key(db, actor)?
        .filter(|credential| {
            credential.lifecycle == NodeCredentialState::Active && credential.reference == *expected
        })
        .ok_or_else(|| {
            err(
                "PreconditionFailed",
                "expected the current active local Node credential",
            )
        })
}

pub(super) fn public(record: &Doc, active: bool) -> Value {
    json!({"reference":record.reference(),"cluster_id":record.id,"mode":record.body["mode"],
        "controller_node":record.body["controller_node"],"credential":record.body["credential"],
        "lifecycle":if active {"Active"} else {"RebindRequired"}})
}

pub(crate) fn get(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let _: crate::Empty = decode(params)?;
    let record = configured(db)?
        .ok_or_else(|| err("NotFound", "local Cluster controller is not configured"))?;
    let pinned: ResourceRef = decode(&record.body["credential"])?;
    let active = local_key(db, actor)?.is_some_and(|credential| {
        credential.lifecycle == NodeCredentialState::Active && credential.reference == pinned
    });
    Ok(public(&record, active))
}

pub(crate) fn initialize(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: Initialize = decode(params)?;
    require(
        configured(db)?.is_none(),
        "Conflict",
        "a local Cluster controller is already configured",
    )?;
    let credential = active_key(db, actor, &request.credential)?;
    let id = psios_api::id("cluster");
    let body = json!({"mode":"SingleController","controller_node":credential.node_id,"credential":credential.reference});
    Ok(public(
        &db.create(KIND, &id, policy::SYSTEM, json!({}), body)?,
        true,
    ))
}

pub(crate) fn rebind(db: &Db<'_>, actor: &str, params: &Value) -> Result<Value> {
    policy::admin(actor)?;
    let request: Rebind = decode(params)?;
    let record = exact_controller(db, &request.controller)?;
    let credential = active_key(db, actor, &request.credential)?;
    let current = serde_json::to_value(&credential.reference)?;
    require(
        record.body["credential"] != current,
        "Conflict",
        "the current Node credential is already bound",
    )?;
    let mut body = record.body.clone();
    body["credential"] = current;
    Ok(public(&db.status(&record, body)?, true))
}

fn exact_controller(db: &Db<'_>, expected: &ResourceRef) -> Result<Doc> {
    let record = configured(db)?
        .ok_or_else(|| err("NotFound", "local Cluster controller is not configured"))?;
    require(
        record.reference() == serde_json::to_value(expected)?,
        "PreconditionFailed",
        "local Cluster revision changed",
    )?;
    Ok(record)
}

pub(super) fn scope(
    db: &Db<'_>,
    actor: &str,
    expected: &ResourceRef,
) -> Result<(ClusterController, NodeCredential)> {
    let record = exact_controller(db, expected)?;
    let pinned = decode(&record.body["credential"])?;
    let credential = active_key(db, actor, &pinned)?;
    Ok((decode(&public(&record, true))?, credential))
}

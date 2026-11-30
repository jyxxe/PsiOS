//! Inspect retained Cluster evidence without relying on the current signing key.
use super::{JOIN_CHALLENGE_KIND, controller, member, profile, stored_evidence, validate_record};
use crate::{
    Result,
    db::{Doc, row},
    decode, err,
    node::credentials,
    policy, require,
};
use psios_api::{ClusterJoinEvidence, NodeCredential, ResourceRef};
use rusqlite::{Connection, OptionalExtension, params};

fn historical(conn: &Connection, reference: &ResourceRef, kind: &str) -> Result<Doc> {
    let revision = reference
        .version
        .strip_prefix('r')
        .and_then(|value| value.parse::<i64>().ok())
        .filter(|value| *value > 0 && format!("r{value}") == reference.version)
        .ok_or_else(|| {
            err(
                "RecoveryRequired",
                "invalid historical Cluster reference revision",
            )
        })?;
    let record = conn
        .query_row(
            "SELECT * FROM versions WHERE id=?1 AND rev=?2 AND kind=?3",
            params![reference.resource_id, revision, kind],
            row,
        )
        .optional()?
        .ok_or_else(|| {
            err(
                "RecoveryRequired",
                "missing historical Cluster evidence record",
            )
        })?;
    require(
        record.reference() == serde_json::to_value(reference)?,
        "RecoveryRequired",
        "historical Cluster reference digest changed",
    )?;
    Ok(record)
}

fn verify_controller_history(
    conn: &Connection,
    authority: &str,
    evidence: &ClusterJoinEvidence,
) -> Result<()> {
    let transcript = &evidence.transcript;
    let cluster = historical(conn, &transcript.cluster.reference, controller::KIND)?;
    let key = historical(conn, &transcript.controller.reference, "Secret")?;
    require(
        cluster.owner == policy::SYSTEM
            && cluster.body["controller_node"] == authority
            && key.owner == policy::SYSTEM
            && key.body["use"] == policy::secrets::NODE_CREDENTIAL_USE
            && key.body["node_id"] == authority
            && serde_json::to_value(&transcript.cluster)? == controller::public(&cluster, true)
            && serde_json::to_value(&transcript.controller)? == credentials::public(&key),
        "RecoveryRequired",
        "stored Cluster transcript disagrees with its historical controller",
    )
}

pub(crate) fn retained(conn: &Connection) -> Result<()> {
    let authority: String =
        conn.query_row("SELECT value FROM meta WHERE key='authority'", [], |row| {
            row.get(0)
        })?;
    let mut transcripts = conn.prepare(
        "SELECT * FROM current WHERE kind=?1 AND body->'authenticated_transcript' IS NOT NULL",
    )?;
    let mut rows = transcripts.query([JOIN_CHALLENGE_KIND])?;
    while let Some(entry) = rows.next()? {
        let record = row(entry)?;
        validate_record(&record)?;
        require(
            record.body["lifecycle"] == "Consumed",
            "RecoveryRequired",
            "Cluster transcript is not confirmed",
        )?;
        let evidence = stored_evidence(&record)?
            .ok_or_else(|| err("RecoveryRequired", "missing stored Cluster join transcript"))?;
        verify_controller_history(conn, &authority, &evidence)?;
        let transcript = &evidence.transcript;
        evidence
            .verify(
                &evidence.reference,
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
    }

    let mut members = conn.prepare("SELECT * FROM current WHERE kind=?1")?;
    let mut rows = members.query([member::KIND])?;
    while let Some(entry) = rows.next()? {
        let member = row(entry)?;
        let confirmation: ResourceRef = decode(&member.body["confirmation"]).map_err(|_| {
            err(
                "RecoveryRequired",
                "invalid stored Member confirmation reference",
            )
        })?;
        let confirmed = historical(conn, &confirmation, JOIN_CHALLENGE_KIND)?;
        validate_record(&confirmed)?;
        let peer: NodeCredential = decode(&confirmed.spec["credential"])
            .map_err(|_| err("RecoveryRequired", "invalid stored Member credential"))?;
        let cluster_ref: ResourceRef = decode(&confirmed.spec["controller"]).map_err(|_| {
            err(
                "RecoveryRequired",
                "invalid stored Member Cluster reference",
            )
        })?;
        let cluster = historical(conn, &cluster_ref, controller::KIND)?;
        let receipt = &confirmed.body["confirmation"];
        require(
            member.owner == policy::SYSTEM
                && member.body["controller_node"] == authority
                && cluster.owner == policy::SYSTEM
                && cluster.body["controller_node"] == authority
                && matches!(member.body["lifecycle"].as_str(), Some("Joining" | "Left"))
                && confirmed.body["lifecycle"] == "Consumed"
                && member::valid_receipt_digest(&receipt["offer_digest"])
                && member::valid_receipt_digest(&receipt["proof_digest"])
                && member.body["cluster_id"] == cluster.id
                && member.body["cluster_id"] == confirmed.spec["audience"]
                && member.body["node_id"] == peer.node_id
                && member.body["credential"] == serde_json::to_value(peer.reference)?
                && member.body["offer_digest"] == receipt["offer_digest"]
                && member.body["proof_digest"] == receipt["proof_digest"],
            "RecoveryRequired",
            "stored Member disagrees with the original confirmed proof",
        )?;
        if member.body.get("compatibility_proof").is_some() {
            let reference = profile::confirmation(&member)?;
            let confirmed = historical(conn, &reference, JOIN_CHALLENGE_KIND)?;
            let evidence = profile::verify_retained(&member, &confirmed)?;
            verify_controller_history(conn, &authority, &evidence.join)?;
            let source = historical(conn, &evidence.compatibility.source_member, member::KIND)?;
            let sequence: i64 = conn.query_row(
                "SELECT seq FROM versions WHERE id=?1 AND rev=?2",
                params![confirmed.id, confirmed.rev],
                |row| row.get(0),
            )?;
            require(
                source.owner == policy::SYSTEM
                    && source.rev < member.rev
                    && source.body["lifecycle"] == "Joining"
                    && source.body["cluster_id"] == member.body["cluster_id"]
                    && source.body["credential"] == member.body["credential"]
                    && source.body["confirmation"] == member.body["confirmation"]
                    && evidence.compatibility.confirmation_sequence == sequence.to_string(),
                "RecoveryRequired",
                "stored compatibility disagrees with its historical Member revision or receipt sequence",
            )?;
        }
    }
    Ok(())
}

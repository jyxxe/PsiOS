use psios_api::contract;
use serde_json::json;

#[test]
fn dataset_record_rejects_mismatched_vector_dimension() {
    let value = json!({
        "schema_version": "1.0.0",
        "dataset_id": "d",
        "record": {
            "uid": "u",
            "content": "c",
            "tag": [],
            "score": null,
            "vector": [1.0, 2.0, 3.0]
        },
        "metadata": {
            "record_version": "1",
            "content_version": "1",
            "content_digest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "embedding_profile": {
                "profile_ref": "r",
                "model_id": "m",
                "model_version": "1",
                "dimensions": "2",
                "distance": "Cosine",
                "normalization": "None",
                "source_content_version": "1"
            }
        }
    });
    assert!(contract("dataset-record", &value).is_err());
}

#[test]
fn dataset_record_rejects_stale_score() {
    let value = json!({
        "schema_version": "1.0.0",
        "dataset_id": "d",
        "record": {
            "uid": "u",
            "content": "c",
            "tag": [],
            "score": 1.0
        },
        "metadata": {
            "record_version": "1",
            "content_version": "2",
            "content_digest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "score_profile_ref": "r",
            "score_source_content_version": "1"
        }
    });
    assert!(contract("dataset-record", &value).is_err());
}

#[test]
fn application_manifest_rejects_duplicate_capability() {
    let value = json!({
        "schema_version": "1.0.0",
        "application_id": "a",
        "release_id": "r",
        "release_version": "1",
        "artifact_ref": "ar",
        "publisher_identity_ref": "pr",
        "runtime_profile_ref": "rr",
        "release_spec_ref": "sr",
        "package_format": "OCI",
        "required_capability_refs": [],
        "volume_requirements": [],
        "network_policy_ref": "n",
        "health_check_ref": "h",
        "migration_plan_ref": "m",
        "rollback_policy_ref": "b",
        "compatibility_claims": [
            {"capability":"Recognized","result":"NotRun","profile_ref":"p","evidence_refs":[],"limitations":[]},
            {"capability":"Recognized","result":"NotRun","profile_ref":"p","evidence_refs":[],"limitations":[]}
        ]
    });
    assert!(contract("application-manifest", &value).is_err());
}

#[test]
fn counter_overflow_rejected() {
    use std::fs;
    use std::path::Path;
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../docs/v1/examples/positive/resource-envelope.json");
    let mut value: serde_json::Value =
        serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
    value["status"]["observed_generation"] = "18446744073709551616".into();
    assert!(contract("resource-envelope", &value).is_err());
}

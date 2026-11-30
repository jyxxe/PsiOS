use psios_api::{contract, parse};
use serde_json::{Value, json};
use std::{fs, path::Path};

fn fixture(relative: &str) -> Value {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../docs/v1/examples")
        .join(relative);
    parse(&fs::read(&path).unwrap()).unwrap()
}

fn assert_invalid(name: &str, value: &Value, expected_message: &str) {
    let error = contract(name, value).expect_err("expected contract validation failure");
    assert_eq!(error.code, "InvalidArgument", "{error}");
    assert_eq!(error.message, expected_message, "{error}");
}

#[test]
fn dataset_record_rejects_mismatched_vector_dimension() {
    let mut value = fixture("positive/dataset-scored-vector.json");
    contract("dataset-record", &value).unwrap();
    value["metadata"]["embedding_profile"]["dimensions"] = json!("2");
    assert_invalid(
        "dataset-record",
        &value,
        "vector dimension differs from profile",
    );
}

#[test]
fn dataset_record_rejects_stale_vector() {
    let mut value = fixture("positive/dataset-scored-vector.json");
    contract("dataset-record", &value).unwrap();
    value["metadata"]["embedding_profile"]["source_content_version"] = json!("content-rev-0");
    assert_invalid(
        "dataset-record",
        &value,
        "vector is stale for current content",
    );
}

#[test]
fn dataset_record_rejects_stale_score() {
    let mut value = fixture("positive/dataset-scored-vector.json");
    contract("dataset-record", &value).unwrap();
    assert_eq!(value["record"]["score"], json!(0));
    value["metadata"]["score_source_content_version"] = json!("content-rev-0");
    assert_invalid(
        "dataset-record",
        &value,
        "score is stale for current content",
    );
}

#[test]
fn application_manifest_rejects_duplicate_capability() {
    let mut value = fixture("positive/application-manifest.json");
    contract("application-manifest", &value).unwrap();
    let claims = value["compatibility_claims"].as_array_mut().unwrap();
    let duplicate = claims[0].clone();
    claims.push(duplicate);
    assert_invalid(
        "application-manifest",
        &value,
        "duplicate compatibility capability evidence",
    );
}

#[test]
fn counter_u64_ceiling_enforced_across_u64_and_positive_u64_fields() {
    const U64_MAX: &str = "18446744073709551615";
    const U64_OVERFLOW: &str = "18446744073709551616";
    const U128_OVERFLOW: &str = "340282366920938463463374607431768211456";

    let mut envelope = fixture("positive/resource-envelope.json");
    envelope["metadata"]["spec_generation"] = json!(U64_MAX);
    envelope["status"]["observed_generation"] = json!(U64_MAX);
    contract("resource-envelope", &envelope).unwrap();
    for overflow in [U64_OVERFLOW, U128_OVERFLOW] {
        envelope["status"]["observed_generation"] = json!(overflow);
        assert_invalid(
            "resource-envelope",
            &envelope,
            "invalid resource-envelope at /status/observed_generation",
        );
    }

    let mut volume = fixture("positive/volume.json");
    volume["capacity_bytes"] = json!(U64_MAX);
    contract("volume", &volume).unwrap();
    for overflow in [U64_OVERFLOW, U128_OVERFLOW] {
        volume["capacity_bytes"] = json!(overflow);
        assert_invalid("volume", &volume, "invalid volume at /capacity_bytes");
    }

    let mut event = fixture("positive/event.json");
    event["source_seq"] = json!(U64_MAX);
    contract("event", &event).unwrap();
    event["source_seq"] = json!(U64_OVERFLOW);
    assert_invalid("event", &event, "invalid event at /source_seq");

    let chat_overflow = fixture("negative/chat-counter-overflow.json");
    assert_invalid(
        "chat-accepted",
        &chat_overflow,
        "invalid chat-accepted at /writer_epoch",
    );
    let mut chat = fixture("positive/chat-accepted.json");
    chat["membership_revision"] = json!(U64_MAX);
    chat["durability_profile"]["rpo_seconds"] = json!(U64_MAX);
    contract("chat-accepted", &chat).unwrap();
    chat["membership_revision"] = json!(U64_OVERFLOW);
    assert_invalid(
        "chat-accepted",
        &chat,
        "invalid chat-accepted at /membership_revision",
    );
    let mut chat_rpo = fixture("positive/chat-accepted.json");
    chat_rpo["durability_profile"]["rpo_seconds"] = json!(U64_OVERFLOW);
    assert_invalid(
        "chat-accepted",
        &chat_rpo,
        "invalid chat-accepted at /durability_profile/rpo_seconds",
    );

    let mut release = fixture("positive/application-release-spec.json");
    release["resources"]["memory_max_bytes"] = json!(U64_MAX);
    contract("application-release-spec", &release).unwrap();
    for overflow in [U64_OVERFLOW, U128_OVERFLOW] {
        release["resources"]["memory_max_bytes"] = json!(overflow);
        assert_invalid(
            "application-release-spec",
            &release,
            "invalid application-release-spec at /resources/memory_max_bytes",
        );
    }

    let mut dataset = fixture("positive/dataset-scored-vector.json");
    dataset["metadata"]["embedding_profile"]["dimensions"] = json!(U64_OVERFLOW);
    assert_invalid(
        "dataset-record",
        &dataset,
        "invalid dataset-record at /metadata/embedding_profile/dimensions",
    );

    let mut opaque = fixture("positive/dataset-record.json");
    opaque["record"]["extra_data"] = json!({"capacity_bytes": U64_OVERFLOW});
    contract("dataset-record", &opaque).unwrap();
}

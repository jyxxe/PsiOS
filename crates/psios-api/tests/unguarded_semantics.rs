//! Regression guards for `contract()` semantic branches that have no published
//! negative fixture. Each test mutates a published positive example minimally
//! and pins the exact rejection, so removing or weakening the check fails CI.
use psios_api::{contract, parse};
use serde_json::{Value, json};
use std::{fs, path::Path};

fn fixture(path: &str) -> Value {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../docs/v1/examples")
        .join(path);
    parse(&fs::read(path).unwrap()).unwrap()
}

fn rejects(name: &str, value: &Value, message: &str) {
    let err = contract(name, value).expect_err("mutated published fixture must be rejected");
    assert_eq!(err.code, "InvalidArgument", "{name}: {err}");
    assert_eq!(err.message, message, "{name}: {err}");
}

#[test]
fn duplicate_condition_type_is_rejected() {
    let mut operation = fixture("positive/operation.json");
    let condition = operation["conditions"][0].clone();
    operation["conditions"]
        .as_array_mut()
        .unwrap()
        .push(condition);
    rejects("operation", &operation, "duplicate condition type");
}

#[test]
fn found_receipt_mismatch_is_rejected() {
    let mut lookup = fixture("positive/task-lookup.json");
    assert_eq!(lookup["status"], "Found");
    lookup["accepted"]["idempotency_key"] = json!("tampered-receipt");
    rejects(
        "task-lookup",
        &lookup,
        "submission receipt does not match lookup",
    );
}

#[test]
fn empty_permit_validity_interval_is_rejected() {
    let mut permit = fixture("positive/execution-permit.json");
    permit["not_after"] = permit["issued_at"].clone();
    rejects(
        "execution-permit",
        &permit,
        "empty execution permit validity interval",
    );
}

#[test]
fn unmutated_fixtures_remain_valid() {
    for (name, path) in [
        ("operation", "positive/operation.json"),
        ("task-lookup", "positive/task-lookup.json"),
        ("execution-permit", "positive/execution-permit.json"),
    ] {
        let value = fixture(path);
        contract(name, &value).unwrap_or_else(|e| panic!("{path} should remain valid: {e}"));
    }
}

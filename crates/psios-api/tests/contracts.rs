use psios_api::{canonical, contract, digest, parse, read_frame};
use serde_json::{Value, json};
use std::{
    fs,
    path::{Path, PathBuf},
};
fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../docs/v1/examples")
}
fn file(path: &Path) -> Value {
    parse(&fs::read(path).unwrap()).unwrap()
}
#[test]
fn published_contracts_and_negative_schema_and_digest_examples() {
    let manifest = file(&root().join("manifest.json"));
    for example in manifest["examples"].as_array().unwrap() {
        let name = example["schema"]
            .as_str()
            .unwrap()
            .trim_end_matches(".schema.json");
        let path = root().join(example["path"].as_str().unwrap());
        let result = parse(&fs::read(&path).unwrap()).and_then(|v| contract(name, &v));
        if example["expected"] == "Valid" {
            result.unwrap_or_else(|e| panic!("{name} {e}"))
        } else if matches!(example["validation"].as_str(), Some("Schema" | "Digest")) {
            assert!(result.is_err(), "{}", path.display())
        }
    }
}
#[test]
fn all_published_jcs_digests_match() {
    let vectors = file(&root().join("digest-vectors.json"));
    for v in vectors["vectors"].as_array().unwrap() {
        assert_eq!(
            String::from_utf8(canonical(&v["payload"])).unwrap(),
            v["canonical_utf8"]
        );
        assert_eq!(
            digest(
                v["contract"].as_str().unwrap(),
                v["digest_field"].as_str().unwrap(),
                &v["payload"]
            )
            .unwrap(),
            v["expected_digest"]
        );
    }
}
#[test]
fn jcs_uses_utf16_order_and_ecmascript_numbers() {
    let v = parse(br#"[333333333.33333329,1E30,4.50,2e-3,0.000000000000000000000000001,-0.0]"#)
        .unwrap();
    assert_eq!(
        canonical(&v),
        b"[333333333.3333333,1e+30,4.5,0.002,1e-27,0]"
    );
    assert_eq!(
        String::from_utf8(canonical(&json!({"\u{e000}": 1, "\u{10000}": 2}))).unwrap(),
        "{\"\u{10000}\":2,\"\u{e000}\":1}"
    );
}
#[test]
fn strict_input_and_bounded_framing() {
    for s in [
        r#"{"a":[{"x":1,"x":2}]}"#,
        r#""\uD800""#,
        "1e999",
        "9007199254740993",
        "{}[]",
    ] {
        assert!(parse(s.as_bytes()).is_err(), "{s}")
    }
    for f in [&[0, 0, 0, 0][..], &[255, 255, 255, 255], &[0, 0, 0, 4, 123]] {
        assert!(read_frame(&mut &f[..]).is_err())
    }
}

#[test]
fn published_semantic_negative_examples_are_rejected() {
    let manifest = file(&root().join("manifest.json"));
    let mut seen: Vec<String> = Vec::new();
    for example in manifest["examples"].as_array().unwrap() {
        if example["expected"] != "Invalid" || example["validation"] != "Semantic" {
            continue;
        }
        let name = example["schema"]
            .as_str()
            .unwrap()
            .trim_end_matches(".schema.json");
        let path = root().join(example["path"].as_str().unwrap());
        let result = parse(&fs::read(&path).unwrap()).and_then(|v| contract(name, &v));
        assert!(
            result.is_err(),
            "{} ({}) was accepted",
            path.display(),
            name
        );
        seen.push(path.file_name().unwrap().to_string_lossy().into_owned());
    }
    seen.sort();
    let expected: Vec<String> = [
        "chat-counter-overflow.json",
        "dispatch-mismatched-task.json",
        "resource-observed-future.json",
        "revocation-false-complete.json",
        "workflow-cycle.json",
        "workflow-duplicate-step.json",
    ]
    .iter()
    .map(|s| (*s).to_string())
    .collect();
    assert_eq!(
        seen, expected,
        "published Semantic negative fixtures changed; update this guard deliberately"
    );
}

fn workflow_node(step_id: &str, kind: &str, extra: Value) -> Value {
    let mut node = json!({
        "step_id": step_id,
        "kind": kind,
        "depends_on": [],
        "deadline_seconds": "600",
        "retry_policy": {
            "max_attempts": "1",
            "backoff_seconds": "0",
            "retry_unknown_effects": false
        },
        "failure_policy": "Stop"
    });
    for (key, value) in extra.as_object().unwrap() {
        node.as_object_mut()
            .unwrap()
            .insert(key.clone(), value.clone());
    }
    node
}

/// `Join.predecessors` and `Condition.default_activate` point at each other,
/// but neither `depends_on` has an edge. The Python validator accepts this
/// shape; the Rust contract must reach the same conclusion.
fn activation_reference_fixture(base_cycle: bool) -> Value {
    let mut definition = file(&root().join("positive/workflow-definition.json"));
    let schema_ref = definition["input_schema_ref"].clone();
    let join_depends_on = if base_cycle {
        json!(["condition"])
    } else {
        json!([])
    };
    let condition_depends_on = if base_cycle {
        json!(["join"])
    } else {
        json!([])
    };
    definition["nodes"] = json!([
        workflow_node(
            "join",
            "Join",
            json!({
                "depends_on": join_depends_on,
                "strategy": "AllSuccess",
                "nonselected_policy": "Exclude",
                "loser_policy": "NotApplicable",
                "predecessors": ["condition"],
                "aggregate_schema_ref": schema_ref
            })
        ),
        workflow_node(
            "condition",
            "Condition",
            json!({
                "depends_on": condition_depends_on,
                "expression": {"kind": "literal", "value": true},
                "branches": [{"value": true, "activate": ["join"]}],
                "default_activate": ["join"]
            })
        )
    ]);
    let d = digest("workflow-definition", "definition_digest", &definition).unwrap();
    definition["definition_digest"] = json!(d);
    definition
}

#[test]
fn activation_references_are_not_base_dependency_edges() {
    contract("workflow-definition", &activation_reference_fixture(false))
        .unwrap_or_else(|e| panic!("activation-only cross-references must be accepted: {e}"));

    let cyclic = activation_reference_fixture(true);
    let err = contract("workflow-definition", &cyclic).unwrap_err();
    assert!(
        format!("{err}").contains("cyclic base dependency graph"),
        "unexpected error for a genuine base-dependency cycle: {err}"
    );
}

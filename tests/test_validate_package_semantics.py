"""Guard validate_package.semantic_errors branches with minimal positive-fixture mutations."""
import copy
import importlib.util
import json
import pathlib
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
POSITIVE = REPO / "docs/v1/examples/positive"
VALIDATOR = REPO / "docs/v1/tools/validate_package.py"
DEPENDENCIES = all(importlib.util.find_spec(name) for name in ("jsonschema", "referencing"))


def fixture(name):
    return json.loads((POSITIVE / f"{name}.json").read_text(encoding="utf-8"))


@unittest.skipUnless(DEPENDENCIES, "documentation validation dependencies are not installed")
class SemanticErrorGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("validate_package_under_test", VALIDATOR)
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except SystemExit as error:
            raise unittest.SkipTest(str(error))
        cls.semantic_errors = staticmethod(module.semantic_errors)

    def errors(self, contract, value):
        return self.semantic_errors(contract, value)

    def assert_errors(self, contract, name, change, expected):
        value = fixture(name)
        change(value)
        self.assertEqual(self.errors(contract, value), expected)

    def test_public_positive_fixtures_have_no_semantic_errors(self):
        cases = [
            ("operation", "operation"),
            ("task", "task"),
            ("run", "run"),
            ("workflow-run", "workflow-run"),
            ("resource-envelope", "resource-envelope"),
            ("dataset-record", "dataset-record"),
            ("dataset-scored-vector", "dataset-record"),
            ("revocation-result", "revocation-result"),
            ("task-lookup", "task-lookup"),
            ("dispatch-intent", "dispatch-intent"),
            ("execution-permit", "execution-permit"),
            ("application-manifest", "application-manifest"),
            ("workflow-definition", "workflow-definition"),
        ]
        for name, contract in cases:
            with self.subTest(name=name):
                self.assertEqual(self.errors(contract, fixture(name)), [])

    def test_counter_overflow_names_the_json_pointer(self):
        overflow = str(2**64)
        self.assert_errors(
            "run", "run", lambda value: value.__setitem__("claim_epoch", overflow),
            ["/claim_epoch exceeds u64"])

        def nested(value):
            value["conditions"][0]["observed_generation"] = overflow

        self.assert_errors(
            "operation", "operation", nested,
            ["/conditions/0/observed_generation exceeds u64"])

    def test_resource_envelope_observed_generation(self):
        def observed_after_spec(value):
            value["status"]["observed_generation"] = "3"

        self.assert_errors(
            "resource-envelope", "resource-envelope", observed_after_spec,
            ["observed_generation exceeds spec_generation"])

    def test_condition_types_are_unique_in_one_view(self):
        for contract in ("operation", "task", "run", "workflow-run", "resource-envelope"):
            with self.subTest(contract=contract):
                value = fixture(contract)
                if contract == "resource-envelope":
                    conditions = value["status"]["conditions"]
                else:
                    conditions = value.setdefault("conditions", [])
                conditions.append({"type": "DuplicateCondition"})
                conditions.append({"type": "DuplicateCondition"})
                self.assertEqual(
                    self.errors(contract, value),
                    ["condition types must be unique in one view"])

    def test_dataset_vector_and_score_freshness(self):
        def wrong_dimensions(value):
            value["metadata"]["embedding_profile"]["dimensions"] = "2"

        self.assert_errors(
            "dataset-record", "dataset-scored-vector", wrong_dimensions,
            ["vector dimension differs from profile"])

        def stale_vector(value):
            value["metadata"]["embedding_profile"]["source_content_version"] = "content-rev-old"

        self.assert_errors(
            "dataset-record", "dataset-scored-vector", stale_vector,
            ["vector is stale for current content"])

        def stale_score(value):
            value["metadata"]["score_source_content_version"] = "content-rev-old"

        self.assert_errors(
            "dataset-record", "dataset-scored-vector", stale_score,
            ["score is stale for current content"])

    def test_revocation_requires_evidence_and_complete_targets(self):
        def no_evidence(value):
            value["targets"][0]["evidence_refs"] = []

        self.assert_errors(
            "revocation-result", "revocation-result", no_evidence,
            ["Enforced target lacks evidence references"])

        def incomplete_target(value):
            value["status"] = "Complete"

        self.assert_errors(
            "revocation-result", "revocation-result", incomplete_target,
            ["Complete includes a required target not Enforced"])

    def test_task_lookup_found_receipt_fields(self):
        for field in ("origin_ref", "idempotency_key", "request_digest"):
            with self.subTest(field=field):
                def change(value, field=field):
                    value["accepted"][field] = "tampered"

                self.assert_errors(
                    "task-lookup", "task-lookup", change,
                    [f"Found receipt differs at {field}"])

    def test_dispatch_origin_and_acceptance_consistency(self):
        def wrong_origin_type(value):
            value["submit_request"]["origin_ref"]["origin_type"] = "Operation"
            value["accepted"]["origin_ref"]["origin_type"] = "Operation"

        self.assert_errors(
            "dispatch-intent", "dispatch-intent", wrong_origin_type,
            ["workflow dispatch requires a WorkflowRun origin",
             "nested submit: request_digest does not match the complete business payload"])

        for field, message in (
            ("workflow_run_id", "dispatch origin differs at origin_id"),
            ("step_key", "dispatch origin differs at step_key"),
            ("attempt_generation", "dispatch origin differs at attempt_generation"),
        ):
            with self.subTest(field=field):
                def change(value, field=field):
                    value[field] = "different"

                self.assert_errors(
                    "dispatch-intent", "dispatch-intent", change, [message])

        for field in ("origin_ref", "idempotency_key", "request_digest"):
            with self.subTest(acceptance_field=field):
                def change(value, field=field):
                    value["accepted"][field] = "tampered"

                self.assert_errors(
                    "dispatch-intent", "dispatch-intent", change,
                    [f"dispatch acceptance differs at {field}"])

        def bad_digest(value):
            value["submit_request"]["request_digest"] = "sha256:tampered"
            value["accepted"]["request_digest"] = "sha256:tampered"

        self.assert_errors(
            "dispatch-intent", "dispatch-intent", bad_digest,
            ["nested submit: request_digest does not match the complete business payload"])

    def test_execution_permit_interval(self):
        def empty_interval(value):
            value["not_after"] = value["issued_at"]

        self.assert_errors(
            "execution-permit", "execution-permit", empty_interval,
            ["permit validity interval is empty or reversed"])

    def test_application_manifest_duplicate_capability(self):
        def duplicate(value):
            value["compatibility_claims"].append(copy.deepcopy(value["compatibility_claims"][0]))

        self.assert_errors(
            "application-manifest", "application-manifest", duplicate,
            ["duplicate compatibility capability evidence"])

    def test_workflow_definition_semantics(self):
        def duplicate_step(value):
            value["nodes"].append(copy.deepcopy(value["nodes"][0]))

        self.assert_errors(
            "workflow-definition", "workflow-definition", duplicate_step,
            ["duplicate step IDs"])

        def dangling(value):
            value["nodes"][0]["depends_on"] = ["missing"]

        self.assert_errors(
            "workflow-definition", "workflow-definition", dangling,
            ["dangling step reference missing"])

        def any_success(value):
            value["nodes"].append({
                "step_id": "join", "kind": "Join", "depends_on": [],
                "predecessors": [], "strategy": "AnySuccess", "loser_policy": "Cancel",
            })

        self.assert_errors(
            "workflow-definition", "workflow-definition", any_success,
            ["AnySuccess requires loser reconciliation policy"])

        def cycle(value):
            value["nodes"].extend([
                {"step_id": "cycle-a", "kind": "TaskStep", "depends_on": ["cycle-b"]},
                {"step_id": "cycle-b", "kind": "TaskStep", "depends_on": ["cycle-a"]},
            ])

        self.assert_errors(
            "workflow-definition", "workflow-definition", cycle,
            ["cyclic base dependency graph"])


if __name__ == "__main__":
    unittest.main()

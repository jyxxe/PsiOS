"""Application install argument refusals name the offending entry, key and limit."""
import os
import unittest

from support import Failure, Node
from test_artifact_install import TOOL, grant, prepare, publish_install


class ApplicationInstallDiagnostics(unittest.TestCase):
    def setUp(self):
        self.n = Node(os.getenv("PSIOS_TEST_BIN_DIR", "target/debug"))
        self.addCleanup(self.n.close)
        self.node_id = self.n.call("Node.Get", {})["reference"]["resource_id"]
        self.spec = {"name": "install-diagnostics", "image_id": "sha256:" + "a" * 64,
                     "argv": ["/probe"], "release_version": "1.0.0", "license_expression": "0BSD",
                     "cpu_millicores": 200, "memory_max_bytes": 32 * 1024 * 1024,
                     "pids_max": 8, "ephemeral_max_bytes": 1024 * 1024}

    def prepare(self, **overrides):
        n = self.n
        agent = n.call("Agent.Register", {"name": "install-diagnostics"})
        actor, token = agent["principal_id"], agent["token"]
        grant(n, actor, ["artifact.upload", "artifact.read"], [self.node_id])
        reference = publish_install(n, {**self.spec, **overrides}, token)
        permit = grant(n, actor, ["task.submit", "task.read", TOOL],
                       ["profile-local", reference["resource_id"]])
        return prepare(n, reference, permit, token)

    def refusal(self, **overrides):
        with self.assertRaises(Failure) as denied:
            self.prepare(**overrides)
        self.assertEqual(denied.exception.code, "InvalidArgument")
        return denied.exception.args[0]["message"]

    def test_empty_argv_names_entry_range(self):
        message = self.refusal(argv=[])
        self.assertIn("OCI argv must contain between 1 and 64 entries", message)

    def test_too_many_argv_entries_names_count_and_limit(self):
        message = self.refusal(argv=["/probe"] + ["arg"] * 64)
        self.assertIn("OCI argv has 65 entries, over the 64-entry limit", message)

    def test_relative_program_names_value_and_index(self):
        message = self.refusal(argv=["relative-command"])
        self.assertIn('OCI argv[0] must be an absolute path, got "relative-command"', message)

    def test_oversized_argument_names_index_and_length(self):
        payload = "z" * 4097
        message = self.refusal(argv=["/probe", payload])
        self.assertIn("OCI argv[1] is 4097 bytes, over the 4096-byte limit", message)
        self.assertNotIn("z" * 65, message)

    def test_long_relative_program_reports_length_without_echo(self):
        program = "x" * 4097
        message = self.refusal(argv=[program])
        self.assertIn("OCI argv[0] must be an absolute path, got a relative path of 4097 bytes", message)
        self.assertNotIn(program, message)

    def test_65_byte_relative_program_reports_length_without_echo(self):
        program = "q" * 65
        message = self.refusal(argv=[program])
        self.assertIn("OCI argv[0] must be an absolute path, got a relative path of 65 bytes", message)
        self.assertNotIn(program, message)

    def test_argument_with_nul_names_index(self):
        message = self.refusal(argv=["/probe", "x\0y"])
        self.assertIn("OCI argv[1] contains a NUL byte", message)

    def test_too_many_environment_entries_names_count_and_limit(self):
        message = self.refusal(environment={f"K{i}": "v" for i in range(33)})
        self.assertIn("OCI environment has 33 entries, over the 32-entry limit", message)

    def test_empty_environment_key_is_named(self):
        message = self.refusal(environment={"": "v"})
        self.assertIn("OCI environment key must not be empty", message)

    def test_long_environment_key_names_length(self):
        message = self.refusal(environment={"K" * 128: "v"})
        self.assertIn("is 128 bytes, must be under 128 bytes", message)

    def test_invalid_environment_key_names_rule(self):
        message = self.refusal(environment={"K=V": "v"})
        self.assertIn('"K=V"', message)
        self.assertIn("must contain only ASCII letters, digits and underscore", message)

    def test_oversized_environment_value_names_key_and_length(self):
        message = self.refusal(environment={"K": "v" * 1025})
        self.assertIn('OCI environment value for "K" is 1025 bytes, over the 1024-byte limit', message)

    def test_environment_value_with_nul_names_key(self):
        message = self.refusal(environment={"K": "v\0"})
        self.assertIn('OCI environment value for "K" contains a NUL byte', message)

    def test_label_refusals_name_field_and_rule(self):
        for field in ("name", "release_version", "license_expression"):
            message = self.refusal(**{field: ""})
            self.assertIn(f"OCI {field} must not be empty", message)
            message = self.refusal(**{field: "x" * 201})
            self.assertIn(f"OCI {field} is 201 bytes, over the 200-byte limit", message)
            message = self.refusal(**{field: "x\ny"})
            self.assertIn(f"OCI {field} contains a control character", message)

    def test_label_boundary_values_are_accepted(self):
        planned = self.prepare(name="n" * 200, release_version="v" * 200,
                              license_expression="L" * 200)
        self.assertEqual(planned["deployment"]["desired_state"], "Stopped")

    def test_label_length_counts_utf8_bytes(self):
        self.prepare(name="名" * 66)
        message = self.refusal(name="名" * 67)
        self.assertIn("OCI name is 201 bytes, over the 200-byte limit", message)

    def test_boundary_values_are_accepted(self):
        planned = self.prepare(
            argv=["/probe"] + ["arg"] * 62 + ["x" * 4096],
            environment={**{f"K{i}": "v" for i in range(31)}, "K" * 127: "v" * 1024},
        )
        self.assertEqual(planned["deployment"]["desired_state"], "Stopped")


if __name__ == "__main__":
    unittest.main()

"""Application install resource-bound refusals name the field, value, and range."""
import os
import unittest

from support import Failure, Node
from test_artifact_install import TOOL, grant, prepare, publish_install


class ApplicationResourceLimits(unittest.TestCase):
    def setUp(self):
        self.n = Node(os.getenv("PSIOS_TEST_BIN_DIR", "target/debug"))
        self.addCleanup(self.n.close)
        self.node_id = self.n.call("Node.Get", {})["reference"]["resource_id"]
        self.spec = {"name": "resource-limits", "image_id": "sha256:" + "a" * 64,
                     "argv": ["/probe"], "release_version": "1.0.0", "license_expression": "0BSD",
                     "cpu_millicores": 200, "memory_max_bytes": 32 * 1024 * 1024,
                     "pids_max": 8, "ephemeral_max_bytes": 1024 * 1024}

    def prepare(self, **overrides):
        n = self.n
        agent = n.call("Agent.Register", {"name": "resource-limits"})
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

    def test_cpu_millicores_names_value_and_range(self):
        message = self.refusal(cpu_millicores=9)
        self.assertIn("OCI cpu millicores 9 must be between 10 and 4000", message)

    def test_memory_limit_names_value_and_range(self):
        message = self.refusal(memory_max_bytes=15 * 1024 * 1024)
        self.assertIn(
            "OCI memory limit 15728640 bytes must be between 16777216 and 2147483648 bytes",
            message)

    def test_pid_limit_names_value_and_range(self):
        message = self.refusal(pids_max=257)
        self.assertIn("OCI pid limit 257 must be between 4 and 256", message)

    def test_ephemeral_limit_names_value_and_range(self):
        message = self.refusal(ephemeral_max_bytes=4095)
        self.assertIn(
            "OCI ephemeral storage limit 4095 bytes must be between 4096 and 67108864 bytes",
            message)

    def test_boundary_values_are_accepted(self):
        planned = self.prepare(cpu_millicores=10, memory_max_bytes=16 * 1024 * 1024,
                              pids_max=4, ephemeral_max_bytes=4096)
        self.assertEqual(planned["deployment"]["desired_state"], "Stopped")


if __name__ == "__main__":
    unittest.main()

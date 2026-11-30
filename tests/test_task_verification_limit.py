"""Task result verification refusals name the bytes needed and the configured limit."""
import unittest

from support import Failure, Node, target


class TaskVerificationLimit(unittest.TestCase):
    def setUp(self):
        self.n = Node("target/debug")
        self.addCleanup(self.n.close)
        volume = self.n.perform("volume.create", {"name": "verification-limit"})
        volume = self.n.perform("volume.write", {
            **target(volume), "name": "payload", "content": "x" * 4096,
        })["volume_ref"]
        task = self.n.wait(self.n.submit("volume.read", {
            **target(volume), "name": "payload",
        }))
        self.reference, = task["result"]["artifact_refs"]
        self.task = self.n.get(task["task_id"])["reference"]

    def test_limit_refusal_names_needed_bytes_and_limit(self):
        total = self.n.call("Artifact.ReadChunk", {
            "reference": self.reference, "offset": 0, "length": 1,
        })["total_bytes"]
        self.assertGreater(total, 1)
        with self.assertRaises(Failure) as denied:
            self.n.call("Task.VerifyResults", {**target(self.task), "max_bytes": 1})
        self.assertEqual(denied.exception.code, "QuotaExceeded")
        message = denied.exception.args[0]["message"]
        self.assertIn(f"task results need {total} bytes", message)
        self.assertIn("over the 1-byte verification limit", message)
        verified = self.n.call("Task.VerifyResults", target(self.task))
        self.assertEqual(verified["result"]["availability"], "Available")


if __name__ == "__main__":
    unittest.main()

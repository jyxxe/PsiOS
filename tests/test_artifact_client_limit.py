import json
import subprocess
import unittest

from support import Node, target


class ArtifactClientLimit(unittest.TestCase):
    """The client byte limit names the artifact, its size and the limit."""

    def test_byte_limit_names_the_artifact_size_and_limit(self):
        node = Node()
        self.addCleanup(node.close)
        volume = node.perform("volume.create", {"name": "artifact-client-limit"})
        volume = node.perform(
            "volume.write",
            {**target(volume), "name": "payload", "content": "x" * 512},
        )["volume_ref"]
        task = node.wait(
            node.submit("volume.read", {**target(volume), "name": "payload"})
        )
        self.assertEqual(task["lifecycle"], "Succeeded", task)
        reference = task["result"]["artifact_refs"][0]
        expected = json.dumps(
            node.call("Artifact.Read", {"reference": reference}),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        self.assertGreater(len(expected), 128)
        reference_file = node.base / "artifact.json"
        reference_file.write_text(json.dumps(reference))

        def artifact(limit):
            return subprocess.run(
                [
                    str(node.binaries / "psiosctl"),
                    "--config",
                    str(node.config),
                    "artifact",
                    "--max-bytes",
                    str(limit),
                    str(reference_file),
                ],
                capture_output=True,
            )

        refusal = artifact(128)
        self.assertEqual(refusal.returncode, 1, refusal.stderr)
        self.assertEqual(refusal.stdout, b"")
        message = refusal.stderr.decode()
        self.assertIn("QuotaExceeded", message)
        self.assertIn(reference["resource_id"], message)
        self.assertIn(str(len(expected)), message)
        self.assertIn("128", message)
        self.assertNotIn("exceeds client byte limit", message)

        allowed = artifact(len(expected))
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(allowed.stdout, expected)
        self.assertEqual(allowed.stderr, b"")


if __name__ == "__main__":
    unittest.main()

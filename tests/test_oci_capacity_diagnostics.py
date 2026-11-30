"""OCI archive capacity configuration refusals name the failing constraint and values."""
import json
import subprocess
import unittest

from support import Node

MIB = 1024 * 1024


class OciCapacityDiagnostics(unittest.TestCase):
    def setUp(self):
        self.n = Node()
        self.addCleanup(self.n.close)
        self.settings = json.loads(self.n.config.read_text())
        self.n.stop()

    def check(self, **overrides):
        profile = {"oci_capture_max_bytes": 64 * MIB,
                   "oci_capture_staging_max_bytes": 96 * MIB,
                   "oci_archive_storage": {"principal_bytes": 128 * MIB,
                                           "node_bytes": 256 * MIB}}
        self.n.config.write_text(json.dumps({**self.settings, **profile, **overrides}))
        return subprocess.run(self.n.daemon + ["check"], capture_output=True, text=True, timeout=15)

    def assertRefused(self, result, *parts):
        self.assertNotEqual(result.returncode, 0, result)
        for part in parts:
            self.assertIn(part, result.stderr)

    def test_capture_maximum_reports_actual_and_bound(self):
        self.assertRefused(self.check(oci_capture_max_bytes=129 * MIB),
                           "OCI capture maximum 135266304 bytes",
                           "between 1 and 134217728 bytes")

    def test_staging_lower_bound_reports_both_values(self):
        self.assertRefused(self.check(oci_capture_staging_max_bytes=63 * MIB),
                           "OCI staging capacity 66060288 bytes",
                           "maximum capture of 67108864 bytes")

    def test_staging_ceiling_reports_actual_and_limit(self):
        self.assertRefused(self.check(oci_capture_staging_max_bytes=513 * MIB),
                           "OCI staging capacity 537919488 bytes",
                           "over the 536870912-byte limit")

    def test_retained_principal_reports_both_values(self):
        self.assertRefused(self.check(oci_archive_storage={"principal_bytes": 63 * MIB,
                                                           "node_bytes": 256 * MIB}),
                           "OCI retained capacity: principal 66060288 bytes",
                           "maximum capture of 67108864 bytes")

    def test_retained_node_floor_reports_both_values(self):
        self.assertRefused(self.check(oci_archive_storage={"principal_bytes": 128 * MIB,
                                                           "node_bytes": 127 * MIB}),
                           "OCI retained capacity: node 133169152 bytes",
                           "principal capacity of 134217728 bytes")

    def test_retained_ceiling_reports_actual_and_limit(self):
        self.assertRefused(self.check(oci_archive_storage={"principal_bytes": 128 * MIB,
                                                           "node_bytes": 2049 * MIB}),
                           "OCI retained capacity: node 2148532224 bytes",
                           "over the 2147483648-byte limit")

    def test_valid_profile_passes(self):
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()

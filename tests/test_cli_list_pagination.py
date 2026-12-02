"""psiosctl list exposes the snapshot cursor so every page stays reachable."""
import json
import subprocess
import unittest

from support import Node


class CliListPagination(unittest.TestCase):
    def setUp(self):
        self.node = Node()
        self.addCleanup(self.node.close)

    def run_list(self, *args):
        return subprocess.run(
            [str(self.node.binaries / "psiosctl"), "--socket", str(self.node.socket),
             "--token-file", str(self.node.witness / "owner.token"), "list", *args],
            capture_output=True, text=True, timeout=20)

    def page(self, *args):
        result = self.run_list(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_every_page_is_reachable_through_the_returned_cursor(self):
        first = self.page()
        self.assertFalse(first["complete"])
        self.assertEqual(len(first["items"]), 32)
        self.assertTrue(first["next_cursor"])

        seen = []
        page = self.page("--limit", "7")
        while True:
            self.assertLessEqual(len(page["items"]), 7)
            if not page["complete"]:
                self.assertEqual(len(page["items"]), 7, "a truncated page must be full")
            seen.extend(item["resource_id"] for item in page["items"])
            if page["complete"]:
                break
            self.assertTrue(page["next_cursor"])
            page = self.page("--limit", "7", "--cursor", page["next_cursor"])
        self.assertGreater(len(seen), 32, "the fixture already exceeds one default page")
        self.assertEqual(len(seen), len(set(seen)), "pages must not overlap")

        complete = self.page("--limit", "128")
        self.assertEqual({item["resource_id"] for item in complete["items"]}, set(seen))

    def test_limit_out_of_range_is_rejected_before_connecting(self):
        for value in ("0", "129"):
            with self.subTest(limit=value):
                result = self.run_list("--limit", value)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(result.stdout)
                self.assertIn("1..=128", result.stderr)

    def test_cursor_cannot_be_reused_with_a_different_filter(self):
        first = self.page("--limit", "1")
        self.assertTrue(first["next_cursor"])
        result = self.run_list("--id", "local-owner", "--cursor", first["next_cursor"])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("CursorExpired", result.stderr)


if __name__ == "__main__":
    unittest.main()
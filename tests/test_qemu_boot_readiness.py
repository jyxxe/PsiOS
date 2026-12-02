"""Check the QEMU acceptance driver's SSH readiness polling without booting a VM."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import qemu_boot


class Clock:
    def __init__(self):
        self.elapsed = 0

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds


class QemuBootReadinessTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="psios-boot-readiness-")
        self.addCleanup(workspace.cleanup)
        self.instance = Path(workspace.name)
        self.vm = MagicMock()
        self.vm.__enter__.return_value = self.vm
        self.vm.poll.return_value = None
        self.vm.wait.return_value = 0
        self.clock = Clock()

        start = patch.object(qemu_boot.subprocess, "Popen", return_value=self.vm)
        clock = patch.object(qemu_boot, "time", self.clock)
        self.addCleanup(start.stop)
        self.addCleanup(clock.stop)
        start.start()
        clock.start()

    def ready(self, budget):
        return qemu_boot.boot(self.instance, self.instance / "fixture-key", 1,
                             readiness_timeout=budget)

    def timeout(self, args, *, timeout, **options):
        self.clock.sleep(timeout)
        raise subprocess.TimeoutExpired(args, timeout)

    def test_slow_probe_retries_while_the_guest_is_running(self):
        def ssh(args, **options):
            if self.clock.elapsed == 0:
                self.timeout(args, **options)
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.object(qemu_boot.subprocess, "run", side_effect=ssh) as calls:
            with self.ready(120) as run:
                self.assertTrue(callable(run))
        self.assertEqual(self.clock.elapsed, 42)
        self.assertEqual(calls.call_count, 3)
        self.assertIn("psios-provision/complete", calls.call_args_list[1].args[0][-1])
        self.assertIn("systemctl poweroff", calls.call_args_list[2].args[0][-1])

    def test_polling_spends_at_most_the_original_readiness_budget(self):
        with patch.object(qemu_boot.subprocess, "run", side_effect=self.timeout) as calls:
            with self.assertRaisesRegex(RuntimeError, "guest provisioning readiness timeout"):
                with self.ready(45):
                    self.fail("an unreachable guest cannot be ready")
        self.assertEqual([call.kwargs["timeout"] for call in calls.call_args_list], [40, 3])
        self.assertEqual(self.clock.elapsed, 45)
        self.vm.terminate.assert_called_once_with()

    def test_provisioning_failure_reports_the_guest_journal(self):
        replies = [subprocess.CompletedProcess(["ssh"], code, output, "") for code, output in (
            (1, ""), (0, ""), (0, "provision journal fixture"),
        )]
        with patch.object(qemu_boot.subprocess, "run", side_effect=replies) as calls:
            with self.assertRaisesRegex(RuntimeError, "provision journal fixture"):
                with self.ready(120):
                    self.fail("a failed guest cannot be ready")
        self.assertEqual(calls.call_count, 3)
        self.assertIn("journalctl", calls.call_args_list[-1].args[0][-1])

    def test_guest_exit_stops_polling_before_an_ssh_probe(self):
        self.vm.poll.return_value = 1
        with patch.object(qemu_boot.subprocess, "run") as ssh:
            with self.assertRaisesRegex(RuntimeError, "guest exited before provisioning"):
                with self.ready(120):
                    self.fail("an exited guest cannot be ready")
        ssh.assert_not_called()

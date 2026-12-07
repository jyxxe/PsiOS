"""The client follows the daemon's endpoint configuration and keeps explicit overrides."""
import json
import os
from pathlib import Path
import resource
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest

from support import Node


def recv_exactly(conn, size):
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            break
        data += chunk
    return data


def consume_request(listener):
    conn, _ = listener.accept()
    with conn:
        header = recv_exactly(conn, 4)
        if header:
            recv_exactly(conn, struct.unpack(">I", header)[0])


class CliPaths(unittest.TestCase):
    def error_contract_document(self, base):
        document = base / "error.json"
        document.write_text(json.dumps({
            "schema_version": "1.0.0", "code": "InvalidArgument", "message": "issue70",
            "request_id": "r-issue70", "retryable": False, "retry_condition": "Never"}) + "\n")
        return document

    def assert_stdout_failure_contract(self, result):
        self.assertEqual(result.returncode, 1, result)
        self.assertIn(b"cannot write result to stdout", result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result)
        for leak in (b"panicked", b"rustc", b"RUST_BACKTRACE", b"StorageFull", b"BrokenPipe"):
            self.assertNotIn(leak, result.stderr)

    def test_stdout_write_failure_reports_one_line_error_without_a_panic(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            command = [binaries / "psiosctl", "validate", "error",
                       self.error_contract_document(Path(temp))]
            with self.subTest(sink="/dev/full"):
                with open("/dev/full", "wb") as sink:
                    result = subprocess.run(command, stdout=sink,
                                            stderr=subprocess.PIPE, timeout=2)
                self.assert_stdout_failure_contract(result)
            with self.subTest(sink="closed pipe"):
                read, write = os.pipe()
                os.close(read)
                try:
                    result = subprocess.run(command, stdout=write,
                                            stderr=subprocess.PIPE, timeout=2)
                finally:
                    os.close(write)
                self.assert_stdout_failure_contract(result)

    def test_error_reporting_survives_an_unwritable_stderr(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            commands = (
                [binaries / "psiosctl", "validate", "bogus", str(base / "absent.json")],
                [binaries / "psiosd", "--state", str(base / "state"), "check"],
            )
            for command in commands:
                with self.subTest(binary=command[0].name, sink="/dev/full"):
                    with open("/dev/full", "wb") as sink:
                        result = subprocess.run(command, stdout=subprocess.PIPE,
                                                stderr=sink, timeout=2)
                    self.assertEqual(result.returncode, 1, result)
                    self.assertFalse(result.stdout, result)
                with self.subTest(binary=command[0].name, sink="closed pipe"):
                    read, write = os.pipe()
                    os.close(read)
                    try:
                        result = subprocess.run(command, stdout=subprocess.PIPE,
                                                stderr=write, timeout=2)
                    finally:
                        os.close(write)
                    self.assertEqual(result.returncode, 1, result)
                    self.assertFalse(result.stdout, result)

    def test_state_file_is_rejected_as_a_directory_before_credentials(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            state = base / "state-file"
            state.write_text("not a directory\n")
            for label, option in (("file", state), ("file parent", state / "child")):
                with self.subTest(state=label):
                    result = subprocess.run(
                        [binaries / "psiosctl", "--state", str(option),
                         "--token-file", str(base / "absent.token"), "list"],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=2)
                    self.assertEqual(result.returncode, 1, result)
                    self.assertFalse(result.stdout, result)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result)
                    self.assertIn(b"InvalidArgument: --state must be a directory: ", result.stderr)
                    self.assertIn(str(option).encode(), result.stderr)
                    self.assertNotIn(b"credential", result.stderr)
            directory = base / "state"
            directory.mkdir()
            accepted = subprocess.run(
                [binaries / "psiosctl", "--state", str(directory),
                 "--token-file", str(base / "absent.token"), "list"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=2)
            self.assertEqual(accepted.returncode, 1, accepted)
            self.assertIn(b"cannot read credential file", accepted.stderr)

    def test_successful_command_is_unaffected_by_an_unwritable_stderr(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp, open("/dev/full", "wb") as sink:
            result = subprocess.run(
                [binaries / "psiosctl", "validate", "error",
                 self.error_contract_document(Path(temp))],
                stdout=subprocess.PIPE, stderr=sink, timeout=2)
            self.assertEqual(result.returncode, 0, result)
            self.assertEqual(result.stdout, b"valid\n")

    def test_checkpoint_and_backup_directory_errors_name_the_path(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            missing = base / "missing"
            regular = base / "regular"
            regular.write_text("x")
            empty = base / "empty"
            empty.mkdir(mode=0o700)
            digest = "sha256:" + "a" * 64
            directories = ((missing, missing), (regular, regular),
                           (empty, empty / "manifest.json"))
            state = base / "state"
            subprocess.run([binaries / "psiosd", "--state", str(state), "init"],
                           capture_output=True, check=True, timeout=20)
            invocations = [(command, [binaries / "psiosd", command], directory, named)
                           for command in ("verify-checkpoint", "verify-backup")
                           for directory, named in directories]
            invocations += [("import-backup",
                             [binaries / "psiosd", "--state", str(state), "import-backup"],
                             directory, named) for directory, named in directories]
            for command, prefix, directory, named in invocations:
                with self.subTest(command=command, directory=directory.name):
                    result = subprocess.run(
                        [*prefix, "--directory", str(directory),
                         "--manifest-digest", digest],
                        capture_output=True, timeout=20)
                    self.assertEqual(result.returncode, 1, result)
                    self.assertFalse(result.stdout, result)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertIn(b"InvalidArgument:", result.stderr)
                    self.assertIn(str(named).encode(), result.stderr)
                    self.assertNotIn(b"StorageUnavailable", result.stderr)

    def test_model_worker_retry_does_not_panic_when_stderr_is_unwritable(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            decision = base / "decision"
            decision.mkdir()
            os.chmod(decision, 0o700)
            token = base / "owner.token"
            token.write_text("token\n")
            os.chmod(token, 0o600)
            model = base / "model.json"
            model.write_text(json.dumps({
                "resource_id": "model-stderr", "version": "r1",
                "digest": "sha256:" + "0" * 64}))
            socket_path = base / "api.sock"
            served = []
            stop = threading.Event()

            def serve():
                server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                server.bind(str(socket_path))
                server.listen(8)
                server.settimeout(0.2)
                try:
                    while not stop.is_set():
                        try:
                            conn, _ = server.accept()
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        served.append(1)
                        # Consume one request frame, then drop the connection so the worker
                        # sees a retryable DependencyUnavailable and enters its retry branch.
                        try:
                            conn.settimeout(1.0)
                            header = conn.recv(4)
                            if len(header) == 4:
                                remaining = int.from_bytes(header, "big")
                                while remaining > 0:
                                    chunk = conn.recv(min(remaining, 65536))
                                    if not chunk:
                                        break
                                    remaining -= len(chunk)
                        except OSError:
                            pass
                        finally:
                            conn.close()
                finally:
                    server.close()

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            process = None
            try:
                time.sleep(0.05)
                command = [str(binaries / "psiosctl"), "--socket", str(socket_path),
                           "--token-file", str(token), "model-worker", str(model),
                           "--decision-dir", str(decision), "--wait-ms", "1000"]
                with open("/dev/full", "wb") as sink:
                    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=sink)
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline and process.poll() is None:
                    time.sleep(0.05)
                self.assertIsNone(
                    process.poll(),
                    f"model worker exited {process.returncode} instead of retrying")
                self.assertGreaterEqual(len(served), 1)
            finally:
                if process is not None and process.poll() is None:
                    process.terminate()
                if process is not None:
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
                stop.set()
                worker.join(timeout=3)

    def test_stdout_still_receives_the_whole_result_when_the_sink_is_writable(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            result = subprocess.run(
                [binaries / "psiosctl", "validate", "error", self.error_contract_document(Path(temp))],
                capture_output=True, timeout=2)
            self.assertEqual(result.returncode, 0, result)
            self.assertEqual(result.stdout, b"valid\n")
            self.assertEqual(result.stderr, b"")

    def test_psiosd_stdout_write_failure_reports_one_line_error_without_a_panic(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            with self.subTest(sink="/dev/full", command="init"):
                command = [binaries / "psiosd", "--state", base / "full", "init"]
                with open("/dev/full", "wb") as sink:
                    result = subprocess.run(command, stdout=sink,
                                            stderr=subprocess.PIPE, timeout=10)
                self.assert_stdout_failure_contract(result)
            with self.subTest(sink="closed pipe", command="init"):
                read, write = os.pipe()
                os.close(read)
                try:
                    result = subprocess.run(
                        [binaries / "psiosd", "--state", base / "pipe", "init"],
                        stdout=write, stderr=subprocess.PIPE, timeout=10)
                finally:
                    os.close(write)
                self.assert_stdout_failure_contract(result)
            state = base / "json"
            subprocess.run([binaries / "psiosd", "--state", state, "init"],
                           check=True, capture_output=True, timeout=10)
            with self.subTest(sink="/dev/full", command="verify"):
                with open("/dev/full", "wb") as sink:
                    result = subprocess.run(
                        [binaries / "psiosd", "--state", state, "verify", "--scratch-dir", base],
                        stdout=sink, stderr=subprocess.PIPE, timeout=20)
                self.assert_stdout_failure_contract(result)

    def test_psiosd_stdout_still_receives_the_whole_result_when_the_sink_is_writable(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "state"
            initialized = subprocess.run(
                [binaries / "psiosd", "--state", state, "init"],
                capture_output=True, timeout=10)
            self.assertEqual(initialized.returncode, 0, initialized.stderr)
            self.assertTrue(initialized.stdout.startswith(b"Initialized "), initialized.stdout)
            self.assertTrue(initialized.stdout.endswith(b"\n"), initialized.stdout)
            self.assertEqual(initialized.stderr, b"")
            checked = subprocess.run(
                [binaries / "psiosd", "--state", state, "check"],
                capture_output=True, timeout=10)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertEqual(checked.stdout, b"State version and witness verified\n")
            self.assertEqual(checked.stderr, b"")

    def test_psiosd_state_directory_failures_name_the_path(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            with self.subTest(case="state parent missing"):
                state = base / "missing" / "nova-state"
                result = subprocess.run(
                    [binaries / "psiosd", "--state", state, "init"],
                    capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 1, result)
                self.assertEqual(result.stdout, b"", result)
                self.assertEqual(len(result.stderr.splitlines()), 1, result)
                self.assertIn(os.fsencode(state), result.stderr)
                self.assertNotIn(b"panicked", result.stderr)
            with self.subTest(case="witness directory is not private"):
                state = base / "witness"
                witness = base / "witness.witness"
                state.mkdir(mode=0o700)
                witness.mkdir(mode=0o755)
                os.chmod(witness, 0o755)
                result = subprocess.run(
                    [binaries / "psiosd", "--state", state, "init"],
                    capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 1, result)
                self.assertEqual(result.stdout, b"", result)
                self.assertEqual(len(result.stderr.splitlines()), 1, result)
                self.assertIn(os.fsencode(witness), result.stderr)
                self.assertNotIn(b"panicked", result.stderr)

    def test_directory_failures_name_the_argument_and_stay_on_one_line(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            state = base / "state"
            subprocess.run([binaries / "psiosd", "--state", state, "init"],
                           check=True, capture_output=True, timeout=10)
            references = base / "refs.json"
            references.write_text("[]")
            absent = base / "absent\ndir"
            commands = (
                ("verify", [binaries / "psiosd", "--state", state, "verify",
                            "--scratch-dir", absent]),
                ("rehearse", [binaries / "psiosd", "--state", state, "verify",
                              "--rehearse-migration", "--scratch-dir", absent]),
                ("inspect", [binaries / "psiosd", "--state", state,
                             "inspect-retained-inputs",
                             "--references-file", references,
                             "--scratch-dir", absent]),
            )
            for label, command in commands:
                with self.subTest(case=label):
                    result = subprocess.run(command, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 1, result)
                    self.assertEqual(result.stdout, b"", result)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result)
                    self.assertIn(b"cannot use verification scratch directory", result.stderr)
                    self.assertIn(b"absent\\ndir", result.stderr)
                    self.assertNotIn(b"panicked", result.stderr)
            token = base / "token"
            token.write_text("tok\n")
            os.chmod(token, 0o600)
            reference = base / "ref.json"
            reference.write_text(json.dumps({
                "resource_id": "b", "version": "r1",
                "digest": "sha256:" + "0" * 64}) + "\n")
            result = subprocess.run(
                [binaries / "psiosctl", "--socket", base / "absent.sock",
                 "--token-file", token, "backup-export",
                 "--output", absent / "export", reference],
                capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 1, result)
            self.assertEqual(result.stdout, b"", result)
            self.assertEqual(len(result.stderr.splitlines()), 1, result)
            self.assertIn(b"cannot use output parent directory", result.stderr)
            self.assertIn(b"absent\\ndir", result.stderr)
            self.assertNotIn(b"panicked", result.stderr)

    def test_named_json_refuses_a_fifo_without_waiting_for_a_writer(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            fifo = base / "input.fifo"
            os.mkfifo(fifo, mode=0o600)
            commands = (
                [binaries / "psiosctl", "validate", "task-submit", fifo],
                [binaries / "psiosd", "inspect-retained-inputs",
                 "--references-file", fifo, "--scratch-dir", base],
            )
            for command in commands:
                with self.subTest(command=command[0].name):
                    result = subprocess.run(command, capture_output=True, timeout=2)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(result.stdout, result)
                    self.assertIn(b"must be a regular file", result.stderr)

    def test_named_json_refuses_devices_and_directories(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            for path in (Path("/dev/zero"), base):
                commands = (
                    [binaries / "psiosctl", "validate", "task-submit", path],
                    [binaries / "psiosd", "inspect-retained-inputs",
                     "--references-file", path, "--scratch-dir", base],
                )
                for command in commands:
                    with self.subTest(command=command[0].name, path=path):
                        result = subprocess.run(command, capture_output=True, timeout=2)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(result.stdout, result)
                        self.assertIn(b"must be a regular file", result.stderr)

    def test_artifact_source_refuses_a_fifo_without_waiting_for_a_writer(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            state = base / "local"
            subprocess.run([binaries / "psiosd", "--state", state, "init"],
                           check=True, capture_output=True, timeout=10)
            fifo = base / "payload.fifo"
            os.mkfifo(fifo, mode=0o600)
            for command in self.artifact_source_commands(binaries, state, base, fifo):
                with self.subTest(command=command[3]):
                    result = subprocess.run(command, capture_output=True, timeout=2)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(result.stdout, result)
                    self.assertIn(b"artifact source must be a regular file", result.stderr)
                    self.assertIn(str(fifo).encode(), result.stderr)
                    self.assertNotIn(b"cannot connect to psiosd", result.stderr)

    def test_artifact_source_refuses_devices_and_directories(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            state = base / "local"
            subprocess.run([binaries / "psiosd", "--state", state, "init"],
                           check=True, capture_output=True, timeout=10)
            for source in (Path("/dev/zero"), base):
                for command in self.artifact_source_commands(binaries, state, base, source):
                    with self.subTest(command=command[3], source=source):
                        result = subprocess.run(command, capture_output=True, timeout=2)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(result.stdout, result)
                        self.assertIn(b"artifact source must be a regular file", result.stderr)
                        self.assertIn(str(source).encode(), result.stderr)
                        self.assertNotIn(b"cannot connect to psiosd", result.stderr)

    def test_artifact_source_regular_file_and_symlink_reach_the_transport(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            state = base / "local"
            subprocess.run([binaries / "psiosd", "--state", state, "init"],
                           check=True, capture_output=True, timeout=10)
            payload = base / "payload.bin"
            payload.write_bytes(b"artifact payload")
            link = base / "payload-link.bin"
            link.symlink_to(payload)
            for source in (payload, link):
                for command in self.artifact_source_commands(binaries, state, base, source):
                    with self.subTest(command=command[3], source=source):
                        result = subprocess.run(command, capture_output=True, timeout=10)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertNotIn(b"must be a regular file", result.stderr)
                        self.assertIn(b"cannot connect to psiosd", result.stderr)

    def artifact_source_commands(self, binaries, state, base, source):
        reference = base / "artifact.json"
        reference.write_text(json.dumps({
            "resource_id": "artifact-fixture", "version": "r1",
            "digest": "sha256:" + "0" * 64}) + "\n")
        return (
            [binaries / "psiosctl", "--state", state, "artifact-upload", source, "--key", "probe-key"],
            [binaries / "psiosctl", "--state", state, "artifact-repair", source, str(reference)],
        )

    def test_named_json_regular_file_symlink_and_stdin_remain_supported(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            regular = base / "input.json"
            regular.write_text("{}\n")
            link = base / "input-link.json"
            link.symlink_to(regular)
            state = base / "state"
            subprocess.run([binaries / "psiosd", "--state", state, "init"],
                           check=True, capture_output=True, timeout=10)
            for path in (regular, link, "-"):
                with self.subTest(binary="psiosctl", path=path):
                    result = subprocess.run(
                        [binaries / "psiosctl", "validate", "task-submit", path],
                        input=b"{}\n", capture_output=True, timeout=2,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(b"invalid task-submit", result.stderr)
                    self.assertNotIn(b"must be a regular file", result.stderr)
                with self.subTest(binary="psiosd", path=path):
                    result = subprocess.run(
                        [binaries / "psiosd", "--state", state, "inspect-retained-inputs",
                         "--references-file", path, "--scratch-dir", base],
                        input=b"{}\n", capture_output=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(b"provide 1 to 16 exact legacy input references", result.stderr)
                    self.assertNotIn(b"must be a regular file", result.stderr)

    def test_token_file_refuses_a_fifo_without_waiting_for_a_writer(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            fifo = base / "token.fifo"
            os.mkfifo(fifo, mode=0o600)
            result = subprocess.run(
                [binaries / "psiosctl", "--socket", base / "absent.sock",
                 "--token-file", fifo, "whoami"],
                capture_output=True, timeout=2,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"expected a private credential file", result.stderr)

    def test_config_refuses_a_fifo_without_waiting_for_a_writer(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            fifo = Path(temp) / "config.fifo"
            os.mkfifo(fifo, mode=0o600)
            for binary, command in ((binaries / "psiosd", "check"),
                                    (binaries / "psiosctl", "whoami")):
                result = subprocess.run(
                    [binary, "--config", fifo, command],
                    capture_output=True, timeout=2,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"configuration must be a regular file", result.stderr)

    def test_config_refuses_a_device_without_unbounded_reads(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()

        def limit_memory():
            resource.setrlimit(resource.RLIMIT_AS, (64 * 1024 * 1024, 64 * 1024 * 1024))

        for binary, command in ((binaries / "psiosd", "check"),
                                (binaries / "psiosctl", "whoami")):
            result = subprocess.run(
                [binary, "--config", "/dev/zero", command],
                capture_output=True, timeout=2, preexec_fn=limit_memory,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"configuration must be a regular file", result.stderr)
            self.assertNotIn(b"out of memory", result.stderr)

    def test_config_rejects_input_over_the_frame_limit_before_parsing(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "oversized.json"
            with config.open("wb") as output:
                output.truncate(512 * 1024 + 1)
            for binary, command in ((binaries / "psiosd", "check"),
                                    (binaries / "psiosctl", "whoami")):
                result = subprocess.run(
                    [binary, "--config", config, command],
                    capture_output=True, timeout=2,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    f'configuration "{config}" is 524289 bytes, '
                    "above the 524288-byte input limit".encode(),
                    result.stderr,
                )

    def test_config_names_itself_when_the_json_is_malformed(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "broken.json"
            config.write_text('{"state_dir":')
            for binary, command in ((binaries / "psiosd", "check"),
                                    (binaries / "psiosctl", "whoami")):
                result = subprocess.run(
                    [binary, "--config", config, command],
                    capture_output=True, timeout=10,
                )
                self.assertEqual(result.returncode, 1, result)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertIn(b"configuration is not valid JSON", result.stderr)
                self.assertIn(str(config).encode(), result.stderr)

    def test_config_names_itself_when_fields_do_not_match(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "unknown.json"
            config.write_text('{"unexpected":1}')
            for binary, command in ((binaries / "psiosd", "check"),
                                    (binaries / "psiosctl", "whoami")):
                result = subprocess.run(
                    [binary, "--config", config, command],
                    capture_output=True, timeout=10,
                )
                self.assertEqual(result.returncode, 1, result)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertIn(b"configuration has invalid fields or types", result.stderr)
                self.assertIn(str(config).encode(), result.stderr)

    def test_psiosd_reports_api_errors_without_a_debug_dump(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            bad = base / "bad.json"
            bad.write_text("not json\n")
            result = subprocess.run(
                [binaries / "psiosd", "--state", base / "state", "inspect-retained-inputs",
                 "--references-file", bad, "--scratch-dir", base],
                capture_output=True, timeout=10,
            )
            self.assertEqual(result.returncode, 1, result)
            self.assertFalse(result.stdout, result)
            self.assertIn(b"InvalidArgument: malformed or ambiguous JSON", result.stderr)
            self.assertNotIn(b"ApiError {", result.stderr)

    def test_named_json_file_rejects_input_over_the_frame_limit(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            oversized = base / "oversized.json"
            with oversized.open("wb") as output:
                output.truncate(512 * 1024 + 1)
            result = subprocess.run(
                [binaries / "psiosctl", "validate", "task-submit", oversized],
                capture_output=True, timeout=2,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout, result)
            self.assertIn(b"input exceeds frame limit", result.stderr)
            result = subprocess.run(
                [binaries / "psiosd", "--state", base / "state", "inspect-retained-inputs",
                 "--references-file", oversized, "--scratch-dir", base],
                capture_output=True, timeout=2,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(
                f'retained input reference list "{oversized}" is 524289 bytes, '
                "above the 524288-byte input limit".encode(),
                result.stderr,
            )
            result = subprocess.run(
                [binaries / "psiosd", "--state", base / "state", "inspect-retained-inputs",
                 "--references-file", "-", "--scratch-dir", base],
                input=b"a" * (512 * 1024 + 1), capture_output=True, timeout=2,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(
                b"retained input reference list input is at least 524289 bytes, "
                b"above the 524288-byte input limit", result.stderr)

    def test_named_json_file_accepts_the_exact_frame_limit(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            boundary = base / "boundary.json"
            boundary.write_bytes(b"[]" + b" " * (512 * 1024 - 2))
            result = subprocess.run(
                [binaries / "psiosd", "--state", base / "state", "inspect-retained-inputs",
                 "--references-file", boundary, "--scratch-dir", base],
                capture_output=True, timeout=10,
            )
            self.assertNotIn(b"input limit", result.stderr)
            self.assertNotIn(b"exceeds size limit", result.stderr)

    def test_named_json_file_reads_no_more_than_the_frame_limit(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()

        def limit_memory():
            resource.setrlimit(resource.RLIMIT_AS, (64 * 1024 * 1024, 64 * 1024 * 1024))

        with tempfile.TemporaryDirectory() as temp:
            huge = Path(temp) / "huge-sparse.json"
            with huge.open("wb") as output:
                output.truncate(1024 * 1024 * 1024)
            result = subprocess.run(
                [binaries / "psiosctl", "validate", "task-submit", huge],
                capture_output=True, timeout=2, preexec_fn=limit_memory,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"input exceeds frame limit", result.stderr)
            self.assertNotIn(b"memory allocation", result.stderr)

    def test_stdin_json_rejects_input_over_the_frame_limit(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        payload = b"a" * (512 * 1024 + 1)
        result = subprocess.run(
            [binaries / "psiosctl", "validate", "task-submit", "-"],
            input=payload, capture_output=True, timeout=2,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"input exceeds frame limit", result.stderr)

    def test_psiosd_json_parse_errors_name_the_input_source(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            bad = base / "bad.json"
            bad.write_text("not json\n")
            command = [binaries / "psiosd", "--state", str(base / "state"),
                       "inspect-retained-inputs", "--references-file"]
            cases = (
                ("file", [str(bad)], None,
                 [b"malformed or ambiguous JSON", b"in retained input reference list",
                  str(bad).encode()]),
                ("stdin", ["-"], b"not json\n",
                 [b"malformed or ambiguous JSON",
                  b"in retained input reference list from stdin"]),
            )
            for name, arguments, payload, needles in cases:
                with self.subTest(name=name):
                    result = subprocess.run(
                        command + arguments, input=payload, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 1, result)
                    self.assertEqual(result.stdout, b"", result)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertTrue(result.stderr.startswith(b"InvalidArgument: "),
                                    result.stderr)
                    for needle in needles:
                        self.assertIn(needle, result.stderr)
                    self.assertNotIn(b"panicked", result.stderr)

    def test_connect_failure_names_the_socket_and_os_reason(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            token = base / "token"
            token.write_text("token\n")
            os.chmod(token, 0o600)
            directory = base / "directory"
            directory.mkdir()
            for label, endpoint in (("absent", base / "absent.sock"),
                                    ("regular file", token),
                                    ("directory", directory)):
                with self.subTest(endpoint=label):
                    result = self.connect(binaries, endpoint, token)
                    self.assertEqual(result.returncode, 1, result)
                    self.assertEqual(result.stdout, b"")
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertIn(b"cannot connect to psiosd at", result.stderr)
                    self.assertIn(str(endpoint).encode(), result.stderr)
                    self.assertNotIn(b"panicked", result.stderr)
                    if label == "absent":
                        self.assertIn(b"No such file or directory", result.stderr)
            newline = base / "sock\nname"
            result = self.connect(binaries, newline, token)
            self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
            self.assertIn(b"sock\\nname", result.stderr)

    def connect(self, binaries, endpoint, token):
        return subprocess.run([
            binaries / "psiosctl", "--socket", endpoint, "--token-file", token, "list",
        ], capture_output=True, timeout=5)

    def test_json_structure_errors_carry_the_invalid_argument_code(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            token = base / "token"
            token.write_text("token\n")
            os.chmod(token, 0o600)
            socket_path = base / "absent.sock"
            cases = (
                ("project create", "missing.json", "{}", b"missing field"),
                ("project create", "null.json", "null", b"invalid type"),
                ("project create", "array.json", "[1,2,3]", b"invalid type"),
                ("schedule-renew", "schedule.json", "{}", b"missing field"),
            )
            for command, name, payload, detail in cases:
                path = base / name
                path.write_text(payload)
                with self.subTest(command=command, payload=payload):
                    result = subprocess.run([
                        binaries / "psiosctl", "--socket", socket_path,
                        "--token-file", token, *command.split(), path,
                    ], capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 1, result)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertTrue(
                        result.stderr.startswith(
                            b"InvalidArgument: invalid JSON structure: "),
                        result.stderr)
                    self.assertIn(detail, result.stderr)

    def test_config_and_explicit_credentials(self):
        n = Node("target/debug")
        self.addCleanup(n.close)
        client = [n.binaries / "psiosctl", "--config", n.config]
        owner = json.loads(subprocess.check_output(client + ["whoami"]))
        actor, _ = n.agent(["task.read"])
        token = n.base / "agent.token"
        token.touch(mode=0o600)
        token.write_text(actor["token"])
        other = json.loads(subprocess.check_output(client + ["--token-file", token, "whoami"]))
        self.assertNotEqual(other["principal_id"], owner["principal_id"])
        self.assertEqual(other["principal_id"], actor["principal_id"])
        invalid = subprocess.run(client + ["--socket", n.base / "absent.sock", "whoami"], capture_output=True)
        self.assertNotEqual(invalid.returncode, 0)
        conflict = subprocess.run(client + ["--state", n.state, "whoami"], capture_output=True)
        self.assertNotEqual(conflict.returncode, 0)

    def test_explicit_local_state_layout(self):
        binaries = Path("target/debug").resolve()
        with tempfile.TemporaryDirectory() as temp:
            state = ["--state", str(Path(temp) / "local")]
            daemon = [binaries / "psiosd", *state]
            client = [binaries / "psiosctl", *state]
            subprocess.run(daemon + ["init"], check=True, capture_output=True)
            with subprocess.Popen(daemon + ["serve"]) as process:
                try:
                    for _ in range(100):
                        if (Path(state[1]) / "api.sock").exists():
                            break
                        time.sleep(0.025)
                    result = json.loads(subprocess.check_output(client + ["node"]))
                    self.assertEqual(result["state"]["lifecycle"], "Ready")
                finally:
                    process.terminate()
                    self.assertEqual(process.wait(timeout=10), 0)

    def test_explicit_local_state_layout_with_trailing_slash(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "local"
            state = ["--state", str(state_path) + "/"]
            daemon = [binaries / "psiosd", *state]
            client = [binaries / "psiosctl", *state]
            initialized = subprocess.run(daemon + ["init"], capture_output=True)
            self.assertEqual(initialized.returncode, 0, initialized.stderr.decode())
            self.assertTrue((Path(temp) / "local.witness" / "owner.token").is_file())
            self.assertFalse((state_path / ".witness").exists())
            with subprocess.Popen(daemon + ["serve"]) as process:
                try:
                    for _ in range(100):
                        if (state_path / "api.sock").exists():
                            break
                        time.sleep(0.025)
                    self.assertTrue((state_path / "api.sock").exists())
                    result = json.loads(subprocess.check_output(client + ["node"]))
                    self.assertEqual(result["state"]["lifecycle"], "Ready")
                finally:
                    process.terminate()
                    self.assertEqual(process.wait(timeout=10), 0)

    def test_missing_named_inputs_name_the_failing_path(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            absent = base / "absent.json"
            token = base / "absent.token"
            config = base / "absent.config"
            commands = (
                ("psiosctl token", [binaries / "psiosctl", "--socket", base / "absent.sock",
                                    "--token-file", token, "whoami"]),
                ("psiosctl config", [binaries / "psiosctl", "--config", config, "whoami"]),
                ("psiosd config", [binaries / "psiosd", "--config", config, "check"]),
                ("psiosctl json", [binaries / "psiosctl", "validate", "task-submit", absent]),
                ("psiosd json", [binaries / "psiosd", "compact-state", "--plan-file", absent,
                                 "--scratch-dir", base]),
            )
            for label, command in commands:
                with self.subTest(command=label):
                    result = subprocess.run(command, capture_output=True, timeout=2)
                    self.assertEqual(result.returncode, 1, result)
                    self.assertFalse(result.stdout, result)
                    expected = (token if "token" in label else config if "config" in label
                                else absent)
                    self.assertIn(os.fsencode(expected), result.stderr)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result)
                    for leak in (b"panicked", b"rustc", b"RUST_BACKTRACE"):
                        self.assertNotIn(leak, result.stderr)

    def test_model_decision_directory_errors_name_the_path(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            token = base / "token"
            token.write_bytes(b"tok\n")
            token.chmod(0o600)
            model = base / "model.json"
            model.write_bytes(
                b'{"resource_id":"m","version":"v1","digest":"sha256:'
                + b"a" * 64 + b'"}\n')
            absent = base / "absent"
            plain = base / "plain"
            plain.write_bytes(b"")
            public = base / "public"
            public.mkdir()
            public.chmod(0o755)
            worker = [str(binaries / "psiosctl"), "--socket", str(base / "absent.sock"),
                      "--token-file", str(token), "model-worker", str(model),
                      "--decision-dir"]
            step = [str(binaries / "psiosctl"), "--socket", str(base / "absent.sock"),
                    "--token-file", str(token), "model-step", "session", "--key", "key",
                    "--decision-dir"]
            for label, command in (("worker", worker), ("step", step)):
                for directory, code, reason in (
                    (absent, b"StorageUnavailable", b"No such file or directory"),
                    (plain, b"StorageUnavailable", b"Not a directory"),
                    (public, b"PermissionDenied", b"private"),
                ):
                    with self.subTest(entry=label, case=directory.name):
                        result = subprocess.run(
                            [*command, str(directory)], capture_output=True, timeout=10)
                        self.assertEqual(result.returncode, 1, result)
                        self.assertFalse(result.stdout, result)
                        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                        self.assertIn(os.fsencode(directory), result.stderr)
                        self.assertIn(code, result.stderr)
                        self.assertIn(reason, result.stderr)
                        self.assertNotIn(b"panicked", result.stderr)
            # A private directory still opens the journal, so the error comes from
            # the absent daemon rather than the decision directory.
            private = base / "private"
            private.mkdir()
            private.chmod(0o700)
            result = subprocess.run(
                [*step, str(private)], capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 1, result)
            self.assertIn(b"DependencyUnavailable", result.stderr)
            self.assertNotIn(b"provider decision directory", result.stderr)

    def test_named_input_path_with_newlines_stays_on_one_line(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            odd = Path(temp) / "odd\nname.json"
            for command in ([binaries / "psiosctl", "validate", "task-submit", odd],
                            [binaries / "psiosd", "compact-state", "--plan-file", odd,
                             "--scratch-dir", temp]):
                with self.subTest(binary=command[0].name):
                    result = subprocess.run(command, capture_output=True, timeout=2)
                    self.assertEqual(result.returncode, 1, result)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result)
                    self.assertIn(rb"odd\nname.json", result.stderr)

    def test_interrupted_authority_response_names_socket_and_cause(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            token = self.private_token(base)
            endpoint = base / "daemon.sock"
            with self.listening(endpoint) as listener:
                worker = threading.Thread(target=consume_request, args=(listener,))
                worker.start()
                result = self.call(binaries, endpoint, token)
                worker.join(timeout=5)
            self.assertEqual(result.returncode, 1, result)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
            self.assertIn(b"incomplete authority response from", result.stderr)
            self.assertIn(str(endpoint).encode(), result.stderr)
            self.assertIn(b"incomplete frame header", result.stderr)
            self.assertNotIn(b"panicked", result.stderr)

    def test_uid_mismatch_names_expected_actual_and_socket(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            token = self.private_token(base)
            endpoint = base / "daemon.sock"
            expected = os.geteuid() ^ 1
            accepted = []
            with self.listening(endpoint) as listener:
                worker = threading.Thread(
                    target=lambda: accepted.append(listener.accept()[0]))
                worker.start()
                result = self.call(binaries, endpoint, token, "--service-uid", str(expected))
                worker.join(timeout=5)
            for conn in accepted:
                conn.close()
            self.assertEqual(result.returncode, 1, result)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
            self.assertIn(b"system authority UID mismatch at", result.stderr)
            self.assertIn(str(endpoint).encode(), result.stderr)
            self.assertIn(f"expected {expected}".encode(), result.stderr)
            self.assertIn(f"got {os.geteuid()}".encode(), result.stderr)
            self.assertNotIn(b"panicked", result.stderr)

    def private_token(self, base):
        token = base / "token"
        token.write_text("token\n")
        os.chmod(token, 0o600)
        return token

    def test_submit_rejects_two_documents_on_standard_input(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            result = subprocess.run([
                binaries / "psiosctl", "--socket", base / "absent.sock",
                "--token-file", self.private_token(base),
                "submit", "demo.tool", "--key", "k1", "--requires", "-",
            ], input=b"[]\n", capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 1, result)
            self.assertEqual(
                result.stderr.splitlines(),
                [b"task request and requirements cannot both read standard input"], result)
            self.assertNotIn(b"malformed or ambiguous JSON", result.stderr)

    def listening(self, endpoint):
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(endpoint))
        listener.listen(1)
        return listener

    def call(self, binaries, endpoint, token, *extra):
        return subprocess.run([
            binaries / "psiosctl", "--socket", endpoint, "--token-file", token,
            *extra, "list",
        ], capture_output=True, timeout=10)

    def test_over_long_socket_path_names_the_path_and_limit(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            while len(str(state / "api.sock")) < 109:
                state = state / "segment"
                state.mkdir(mode=0o700)
            socket = str(state / "api.sock")
            initialized = subprocess.run(
                [binaries / "psiosd", "--state", state, "init"], capture_output=True)
            self.assertEqual(initialized.returncode, 0, initialized.stderr.decode())
            served = subprocess.run(
                [binaries / "psiosd", "--state", state, "serve"],
                capture_output=True, timeout=10)
            self.assertEqual(served.returncode, 1, served)
            self.assertEqual(served.stdout, b"")
            self.assertEqual(len(served.stderr.splitlines()), 1, served.stderr)
            self.assertIn(b"socket path", served.stderr)
            self.assertIn(socket.encode(), served.stderr)
            self.assertIn(f"is {len(socket)} bytes".encode(), served.stderr)
            self.assertIn(b"108 bytes", served.stderr)
            self.assertNotIn(b"panicked", served.stderr)

    def test_argument_parse_errors_exit_two_with_usage_on_stderr(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        cases = (
            ("psiosctl", ["volume-read", "payload", "--volume", "v", "--revision", "r",
                          "--delegation", "d", "--max-bytes", "abc"], b"--max-bytes"),
            ("psiosd", ["bogus-sub"], b"bogus-sub"),
        )
        for binary, arguments, mention in cases:
            with self.subTest(binary=binary):
                result = subprocess.run([binaries / binary, *arguments],
                                        capture_output=True, timeout=2)
                self.assertEqual(result.returncode, 2, result)
                self.assertEqual(result.stdout, b"", result)
                self.assertTrue(result.stderr.startswith(b"error:"), result.stderr)
                self.assertIn(mention, result.stderr)
                self.assertIn(b"--help", result.stderr)
                self.assertNotIn(b"panicked", result.stderr)

    def test_time_range_arguments_reject_values_outside_the_daemon_contract(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "payload"
            source.write_bytes(b"payload")
            cases = (
                ("watch", ["watch", "cursor", "--wait-ms", "0"], b"--wait-ms"),
                ("watch", ["watch", "cursor", "--wait-ms", "10001"], b"--wait-ms"),
                ("inbox", ["inbox", "mailbox", "--wait-ms", "0"], b"--wait-ms"),
                ("artifact-upload", ["artifact-upload", str(source), "--key", "k",
                                     "--ttl-seconds", "4"], b"--ttl-seconds"),
                ("artifact-upload", ["artifact-upload", str(source), "--key", "k",
                                     "--ttl-seconds", "3601"], b"--ttl-seconds"),
            )
            for name, arguments, mention in cases:
                with self.subTest(name=name, arguments=arguments):
                    result = subprocess.run([binaries / "psiosctl", *arguments],
                                            capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 2, result)
                    self.assertEqual(result.stdout, b"", result)
                    self.assertTrue(result.stderr.startswith(b"error:"), result.stderr)
                    self.assertIn(mention, result.stderr)
                    self.assertNotIn(b"panicked", result.stderr)

    def test_time_range_arguments_accept_their_documented_bounds(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "payload"
            source.write_bytes(b"payload")
            cases = (
                ["watch", "cursor", "--wait-ms", "1"],
                ["watch", "cursor", "--wait-ms", "10000"],
                ["inbox", "mailbox", "--wait-ms", "1"],
                ["inbox", "mailbox", "--wait-ms", "10000"],
                ["artifact-upload", str(source), "--key", "k", "--ttl-seconds", "5"],
                ["artifact-upload", str(source), "--key", "k", "--ttl-seconds", "3600"],
            )
            for arguments in cases:
                with self.subTest(arguments=arguments):
                    result = subprocess.run([binaries / "psiosctl", *arguments],
                                            capture_output=True, timeout=10)
                    # The default socket and credential are absent here, so the accepted
                    # values get past parsing and fail later at the connection step.
                    self.assertNotEqual(result.returncode, 2, result)
                    self.assertNotIn(b"invalid value", result.stderr, result.stderr)

    def test_capture_archive_limit_rejects_values_outside_the_protocol_contract(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        image = "sha256:" + "a" * 64
        for value in ("0", "134217729"):
            with self.subTest(value=value):
                result = subprocess.run(
                    [binaries / "psiosctl", "application-prepare-image-capture",
                     "--image-id", image, "--engine-id", "engine-0123456789abcdef",
                     "--max-archive-bytes", value, "--key", "k", "--delegation", "d"],
                    capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 2, result)
                self.assertEqual(result.stdout, b"", result)
                self.assertTrue(result.stderr.startswith(b"error:"), result.stderr)
                self.assertIn(b"--max-archive-bytes", result.stderr)
                self.assertNotIn(b"panicked", result.stderr)

    def test_capture_archive_limit_accepts_the_protocol_bounds(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        image = "sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as temp:
            for value in ("1", "134217728"):
                with self.subTest(value=value):
                    result = subprocess.run(
                        [binaries / "psiosctl", "--state", str(Path(temp) / "state"),
                         "application-prepare-image-capture", "--image-id", image,
                         "--engine-id", "engine-0123456789abcdef",
                         "--max-archive-bytes", value, "--key", "k",
                         "--delegation", "d"],
                        capture_output=True, timeout=10)
                    # The state directory has no credential, so accepted values reach the
                    # credential read instead of failing clap parsing.
                    self.assertNotEqual(result.returncode, 2, result)
                    self.assertNotIn(b"invalid value", result.stderr, result.stderr)
                    self.assertNotIn(b"panicked", result.stderr)

    def test_artifact_byte_limit_zero_is_rejected_before_reading_credentials(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        commands = {
            "artifact": ["artifact", "-"],
            "artifact-repair": ["artifact-repair", str(binaries / "missing-payload"), "-"],
        }
        for name, command in commands.items():
            with self.subTest(command=name):
                result = subprocess.run(
                    [binaries / "psiosctl", "--socket", "/nonexistent/psiosd.sock",
                     "--token-file", "/nonexistent/token", *command, "--max-bytes", "0"],
                    capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 2, result)
                self.assertEqual(result.stdout, b"", result)
                self.assertTrue(result.stderr.startswith(b"error:"), result.stderr)
                self.assertIn(b"invalid value", result.stderr, result.stderr)
                self.assertIn(b"--max-bytes", result.stderr, result.stderr)
                self.assertNotIn(b"credential", result.stderr, result.stderr)
                self.assertNotIn(b"panicked", result.stderr, result.stderr)

    def test_artifact_byte_limit_accepts_positive_values(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        commands = {
            "artifact": ["artifact", "-"],
            "artifact-repair": ["artifact-repair", str(binaries / "missing-payload"), "-"],
        }
        for name, command in commands.items():
            with self.subTest(command=name):
                result = subprocess.run(
                    [binaries / "psiosctl", "--socket", "/nonexistent/psiosd.sock",
                     "--token-file", "/nonexistent/token", *command, "--max-bytes", "1"],
                    capture_output=True, timeout=10)
                # Accepted values reach the missing credential instead of clap parsing.
                self.assertEqual(result.returncode, 1, result)
                self.assertNotIn(b"invalid value", result.stderr, result.stderr)
                self.assertIn(b"credential", result.stderr, result.stderr)
                self.assertNotIn(b"panicked", result.stderr, result.stderr)
        for name in commands:
            with self.subTest(help=name):
                help_result = subprocess.run([binaries / "psiosctl", name, "--help"],
                                             capture_output=True, timeout=10)
                self.assertEqual(help_result.returncode, 0, help_result)
                self.assertIn(b"1 or more", help_result.stdout, help_result.stdout)

    def test_verify_results_max_bytes_rejects_values_outside_the_daemon_contract(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        for value in ("0", "67108865"):
            with self.subTest(value=value):
                result = subprocess.run(
                    [binaries / "psiosctl", "task-verify-results", "task",
                     "--revision", "revision", "--max-bytes", value],
                    capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 2, result)
                self.assertEqual(result.stdout, b"", result)
                self.assertTrue(result.stderr.startswith(b"error:"), result.stderr)
                self.assertIn(b"invalid value", result.stderr, result.stderr)
                self.assertNotIn(b"panicked", result.stderr)
        for value in ("1", "67108864"):
            with self.subTest(value=value):
                result = subprocess.run(
                    [binaries / "psiosctl", "task-verify-results", "task",
                     "--revision", "revision", "--max-bytes", value],
                    capture_output=True, timeout=10)
                # The default socket and credential are absent here, so the accepted
                # values get past parsing and fail later at the connection step.
                self.assertNotEqual(result.returncode, 2, result)
                self.assertNotIn(b"invalid value", result.stderr, result.stderr)
        help_result = subprocess.run([binaries / "psiosctl", "task-verify-results", "--help"],
                                     capture_output=True, timeout=10)
        self.assertIn(b"1 to 67108864", help_result.stdout, help_result.stdout)

    def test_json_input_errors_name_the_source_and_frame_size(self):
        binaries = Path(os.environ.get("PSIOS_TEST_BIN_DIR", "target/debug")).resolve()
        client = [binaries / "psiosctl", "validate", "task-submit"]
        with tempfile.TemporaryDirectory() as temp:
            bad = Path(temp) / "bad.json"
            bad.write_text("not json\n")
            over = Path(temp) / "big.json"
            over.write_bytes(b"x" * (512 * 1024 + 1))
            cases = (
                ("malformed file", [str(bad)], None,
                 f'InvalidArgument: malformed or ambiguous JSON in JSON input "{bad}"'),
                ("malformed stdin", ["-"], b"not json\n",
                 "InvalidArgument: malformed or ambiguous JSON in JSON input from stdin"),
                ("oversized file", [str(over)], None,
                 f'InvalidArgument: input exceeds frame limit: JSON input "{over}" '
                 "has at least 524289 bytes (limit 524288)"),
                ("oversized stdin", ["-"], b"x" * (512 * 1024 + 1),
                 "InvalidArgument: input exceeds frame limit: JSON input from stdin "
                 "has at least 524289 bytes (limit 524288)"),
            )
            for label, arguments, payload, expected in cases:
                with self.subTest(case=label):
                    result = subprocess.run(client + arguments, input=payload,
                                            capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 1, result)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertEqual(result.stderr.decode().strip(), expected)


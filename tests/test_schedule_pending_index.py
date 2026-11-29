"""Reject inconsistent timed schedule indexes before verification or startup."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import signal
import sqlite3
import subprocess
import unittest

from support import Node, key, target
from test_schedule import timestamp


class SchedulePendingIndex(unittest.TestCase):
    def setUp(self):
        self.n = Node()
        self.addCleanup(self.n.close)
        self.grant = self.n.call("Grant.Issue", {
            "principal_id": "local-owner", "units": 12, "ttl_seconds": 600,
            "actions": ["schedule.manage", "task.submit", "task.read", "resource.read", "event.read", "system.status"],
            "tool_targets": ["profile-local"],
        })
        node = self.n.call("Node.Get", {})["reference"]
        self.n.call("Node.Configure", {"expected_resource_version": node["version"], "scheduling": "Cordoned"})

    def request(self):
        return {"key": key(), "tool": "system.status", "input": {},
                "delegation_id": self.grant["delegation_ref"]["resource_id"],
                "run_at": timestamp(60), "deadline_at": timestamp(120)}

    def create(self, kind):
        request = self.request()
        if kind == "repeat":
            request["repeat"] = {"interval_seconds": 60, "count": 3,
                                 "missed": {"mode": "Skip"}, "overlap": "Allow"}
        elif kind == "coalesce":
            request["repeat"] = {"interval_seconds": 60, "count": 3,
                                 "missed": {"mode": "Coalesce"}, "overlap": "Allow"}
        elif kind == "calendar":
            due = (datetime.now(timezone.utc) + timedelta(seconds=60)).replace(microsecond=0)
            request = {"key": key(), "tool": "system.status", "input": {},
                       "delegation_id": self.grant["delegation_ref"]["resource_id"],
                       "calendar": {"timezone": "UTC", "start_date": due.date().isoformat(),
                                    "local_time": due.time().isoformat(), "days": 1,
                                    "window_seconds": 60, "gap": "Reject", "fold": "Earlier",
                                    "missed": {"mode": "Skip"}, "overlap": "Allow"}}
        return self.n.call("Schedule.Create", request)

    def verify(self):
        report = json.loads(subprocess.check_output(self.n.daemon + ["verify"], text=True, timeout=20))
        self.assertEqual(report["sqlite_integrity"], "Verified", report)
        self.assertFalse(report["migration_required"], report)

    def reject(self, message=None):
        for command in ("verify", "serve"):
            with self.subTest(command=command):
                try:
                    result = subprocess.run(self.n.daemon + [command], capture_output=True, text=True, timeout=20)
                except subprocess.TimeoutExpired:
                    self.fail(f"{command} did not reject the inconsistent schedule")
                self.assertNotEqual(result.returncode, 0, result)
                self.assertIn("RecoveryRequired", result.stderr)
                if message is not None:
                    self.assertIn(message, result.stderr)

    def pending(self, schedule_id):
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db:
            return db.execute("SELECT run_ms,deadline_ms FROM pending_schedules WHERE schedule=?",
                              (schedule_id,)).fetchone()

    def test_once_repeat_and_calendar_require_exact_bidirectional_indexes(self):
        for kind in ("once", "repeat", "calendar"):
            with self.subTest(kind=kind):
                schedule = self.create(kind)
                schedule_id = schedule["reference"]["resource_id"]
                self.n.stop(signal.SIGKILL)
                run_ms, deadline_ms = self.pending(schedule_id)
                self.verify()
                with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
                    self.assertEqual(db.execute("DELETE FROM pending_schedules WHERE schedule=?",
                                                (schedule_id,)).rowcount, 1)
                self.reject("pending index")
                with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
                    db.execute("INSERT INTO pending_schedules VALUES(?,?,?)", (schedule_id, run_ms, deadline_ms))
                self.verify()
                with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
                    db.execute("UPDATE pending_schedules SET run_ms=0 WHERE schedule=?", (schedule_id,))
                self.reject("pending index")
                with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
                    db.execute("UPDATE pending_schedules SET run_ms=?,deadline_ms=? WHERE schedule=?",
                               (run_ms, deadline_ms, schedule_id))
                    db.execute("UPDATE pending_schedules SET deadline_ms=? WHERE schedule=?",
                               (deadline_ms + 1000, schedule_id))
                self.reject("pending index")
                with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
                    db.execute("UPDATE pending_schedules SET run_ms=?,deadline_ms=? WHERE schedule=?",
                               (run_ms, deadline_ms, schedule_id))
                self.verify()
                self.n.start()
                cancelled = self.n.call("Schedule.Cancel", target(schedule["reference"]))
                self.assertEqual(cancelled["state"]["lifecycle"], "Cancelled")
                self.n.stop(signal.SIGKILL)
                with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
                    db.execute("INSERT INTO pending_schedules VALUES(?,?,?)", (schedule_id, run_ms, deadline_ms))
                self.reject("pending index")
                with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
                    self.assertEqual(db.execute("DELETE FROM pending_schedules WHERE schedule=?",
                                                (schedule_id,)).rowcount, 1)
                self.verify()
                self.n.start()

    def test_orphan_indexes_cannot_name_missing_or_non_schedule_resources(self):
        schedule = self.create("once")
        node_id = self.n.call("Node.Get", {})["reference"]["resource_id"]
        self.n.stop(signal.SIGKILL)
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
            db.executemany("INSERT INTO pending_schedules VALUES(?,?,?)",
                           [("missing-schedule", 0, 0), (node_id, 0, 0)])
        self.reject("pending index")
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
            deleted = db.execute("DELETE FROM pending_schedules WHERE schedule IN (?,?)",
                                 ("missing-schedule", node_id))
            self.assertEqual(deleted.rowcount, 2)
        self.verify()
        self.n.start()
        self.n.call("Schedule.Cancel", target(schedule["reference"]))

    def test_extreme_persisted_series_times_are_rejected_without_panics(self):
        for kind in ("repeat", "calendar"):
            with self.subTest(kind=kind):
                schedule = self.create(kind)
                schedule_id = schedule["reference"]["resource_id"]
                self.n.stop(signal.SIGKILL)
                with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db:
                    original, = db.execute("SELECT body FROM versions WHERE id=? AND rev=1",
                                           (schedule_id,)).fetchone()
                body = json.loads(original)
                if kind == "repeat":
                    body["next"]["run_at"] = "+262142-12-31T23:59:00Z"
                    body["next"]["deadline_at"] = "+262142-12-31T23:59:59Z"
                else:
                    body["calendar_plan"]["windows"] = [{
                        "run_at": "-262143-01-01T00:00:00Z",
                        "deadline_at": "+262142-12-31T23:59:59Z",
                    }]
                with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
                    db.execute("UPDATE versions SET body=? WHERE id=? AND rev=1",
                               (json.dumps(body), schedule_id))
                self.reject()
                with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
                    db.execute("UPDATE versions SET body=? WHERE id=? AND rev=1",
                               (original, schedule_id))
                self.verify()
                self.n.start()
                self.n.call("Schedule.Cancel", target(schedule["reference"]))

    def test_event_schedule_keeps_its_own_index_and_coalesce_cannot_hide_in_event_spec(self):
        source = self.n.call("Node.Get", {})["reference"]
        event = self.n.call("Schedule.Create", {
            "key": key(), "tool": "system.status", "input": {},
            "delegation_id": self.grant["delegation_ref"]["resource_id"],
            "event": {"source_ref": source, "condition": {"kind": "SpecChanged"},
                      "expires_at": timestamp(120), "max_triggers": 1},
        })
        event_id = event["reference"]["resource_id"]
        self.n.stop(signal.SIGKILL)
        self.verify()
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db:
            self.assertIsNone(self.pending(event_id))
            self.assertIsNotNone(db.execute("SELECT 1 FROM pending_event_schedules WHERE schedule=?",
                                            (event_id,)).fetchone())
        self.n.start()
        self.assertEqual(self.n.call("Schedule.Get", {"id": event_id}), event)
        self.n.call("Schedule.Cancel", target(event["reference"]))

        timed = self.create("coalesce")
        timed_id = timed["reference"]["resource_id"]
        self.n.stop(signal.SIGKILL)
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db:
            original, = db.execute("SELECT spec FROM versions WHERE id=? AND rev=1", (timed_id,)).fetchone()
        spec = json.loads(original)
        spec["event"] = {"source_ref": source, "condition": {"kind": "SpecChanged"},
                         "expires_at": timestamp(120), "max_triggers": 1}
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
            db.execute("UPDATE versions SET spec=? WHERE id=? AND rev=1", (json.dumps(spec), timed_id))
        self.reject()
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
            db.execute("UPDATE versions SET spec=? WHERE id=? AND rev=1", (original, timed_id))
        self.verify()
        self.n.start()
        self.n.call("Schedule.Cancel", target(timed["reference"]))

    def test_coalesce_marker_ownership_and_full_series_semantics_are_retained(self):
        ordinary = self.create("once")
        ordinary_id = ordinary["reference"]["resource_id"]
        self.n.stop(signal.SIGKILL)
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
            db.execute("INSERT INTO pending_coalescing_schedules VALUES(?)", (ordinary_id,))
        self.reject("Coalesce schedule disagrees")
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
            db.execute("DELETE FROM pending_coalescing_schedules WHERE schedule=?", (ordinary_id,))
        self.verify()
        self.n.start()
        self.n.call("Schedule.Cancel", target(ordinary["reference"]))

        coalesced = self.create("coalesce")
        coalesced_id = coalesced["reference"]["resource_id"]
        self.n.stop(signal.SIGKILL)
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
            self.assertEqual(db.execute("DELETE FROM pending_coalescing_schedules WHERE schedule=?",
                                        (coalesced_id,)).rowcount, 1)
        self.reject("Coalesce schedule disagrees")
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
            db.execute("INSERT INTO pending_coalescing_schedules VALUES(?)", (coalesced_id,))
        self.verify()
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db:
            original, = db.execute("SELECT body FROM versions WHERE id=? AND rev=1", (coalesced_id,)).fetchone()
        body = json.loads(original)
        body["next"]["ordinal"] = 99
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
            db.execute("UPDATE versions SET body=? WHERE id=? AND rev=1", (json.dumps(body), coalesced_id))
        self.reject()
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
            db.execute("UPDATE versions SET body=? WHERE id=? AND rev=1", (original, coalesced_id))
        self.verify()
        self.n.start()
        self.n.call("Schedule.Cancel", target(coalesced["reference"]))

        once = self.create("once")
        once_id = once["reference"]["resource_id"]
        self.n.stop(signal.SIGKILL)
        run_ms, _ = self.pending(once_id)
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db:
            original, = db.execute("SELECT body FROM versions WHERE id=? AND rev=1", (once_id,)).fetchone()
        body = json.loads(original)
        body["deadline_at"] = body["run_at"]
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
            db.execute("UPDATE versions SET body=? WHERE id=? AND rev=1", (json.dumps(body), once_id))
            db.execute("UPDATE pending_schedules SET deadline_ms=run_ms WHERE schedule=?", (once_id,))
        self.reject("pending index")
        with closing(sqlite3.connect(self.n.state / "state.db", timeout=10)) as db, db:
            db.execute("UPDATE versions SET body=? WHERE id=? AND rev=1", (original, once_id))
            db.execute("UPDATE pending_schedules SET deadline_ms=run_ms+60000 WHERE schedule=?", (once_id,))
        self.verify()
        self.n.start()

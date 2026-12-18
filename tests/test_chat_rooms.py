"""Exercise local room membership and its shared durable message log."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import subprocess
import unittest

from support import Failure, Node, key, target
from test_schedule import after


ACTIONS = ["chat.invite", "chat.read", "chat.send"]


class RoomTests(unittest.TestCase):
    def setUp(self):
        self.node = Node()
        self.addCleanup(self.node.close)
        self.alice, self.alice_grant = self.node.agent(ACTIONS)
        self.bob, self.bob_grant = self.node.agent(ACTIONS)
        self.carol, _ = self.node.agent(ACTIONS)
        self.a, self.b, self.c = [agent["token"] for agent in [self.alice, self.bob, self.carol]]

    def rejected(self, code, method, params, token):
        with self.assertRaises(Failure) as problem:
            self.node.call(method, params, token)
        self.assertEqual(problem.exception.code, code, problem.exception)

    def version(self, room):
        return dict(id=room["id"], expected_resource_version=room["resource_version"])

    def create(self, capacity=3, ttl_seconds=120):
        return self.node.call("Conversation.OpenRoom", dict(
            key=key(), name="operations", capacity=capacity, ttl_seconds=ttl_seconds), self.a)

    def invite(self, room, principal, ttl_seconds=60):
        return self.node.call("Conversation.Invite", dict(
            self.version(room), principal_id=principal["principal_id"], ttl_seconds=ttl_seconds), self.a)

    def get(self, room, token):
        return self.node.call("Conversation.Get", {"id": room["id"]}, token)

    def join(self, room, principal):
        invitation = self.invite(room, principal)
        return self.node.call("Conversation.Respond", dict(
            self.version(invitation["conversation"]), membership_id=invitation["membership_id"],
            accept=True), principal["token"])

    def page(self, room, token, **options):
        return self.node.call("Message.List", dict(id=room["id"], **options), token)

    def window(self, room, token):
        return self.node.call("Message.OpenSendWindow", dict(id=room["id"], ttl_seconds=60), token)

    def prepare(self, room, token, text, window=None, **links):
        window = window or self.window(room, token)
        request = dict(conversation_id=room["id"], client_send_id=f"{window['namespace']}:{key()}",
                       text=text, **links)
        return self.node.call("Message.Prepare", request, token)

    def send(self, room, token, text, reply=None):
        return self.node.call("Message.Send", self.prepare(room, token, text, reply_to_message_id=reply), token)

    def test_export_is_scoped_snapshot_and_cli_publishes_only_complete_history(self):
        n = self.node
        room = self.create()
        hidden = self.send(room, self.a, "message preceding the member")
        room = self.join(room, self.bob)
        another_room = self.create()

        def grant(principal, target_id):
            return n.call("Grant.Issue", dict(principal_id=principal, actions=["chat.export"],
                          tool_targets=[target_id], units=1, ttl_seconds=180))

        def delegation(issued):
            return issued["delegation_ref"]["resource_id"]

        self.rejected("InvalidArgument", "Grant.Issue", dict(principal_id=self.bob["principal_id"],
                      actions=["chat.export"], units=1, ttl_seconds=180), None)
        self.rejected("NotFound", "Grant.Issue", dict(principal_id=self.bob["principal_id"],
                      actions=["chat.export"], tool_targets=["profile-local"], units=1, ttl_seconds=180), None)
        issued = grant(self.bob["principal_id"], room["id"])
        replacement = grant(self.bob["principal_id"], room["id"])
        request = dict(id=room["id"], delegation_id=delegation(issued), limit=1)
        self.rejected("PermissionDenied", "Conversation.Export", dict(
            request, delegation_id=delegation(self.bob_grant)), self.b)
        self.rejected("PermissionDenied", "Conversation.Export", dict(request, id=another_room["id"]), self.b)
        self.rejected("PermissionDenied", "Conversation.Export", dict(request, delegation_id=delegation(
            grant(self.carol["principal_id"], room["id"]))), self.c)
        self.assertEqual(n.call("Conversation.Export", request, self.b),
                         dict(id=room["id"], message_count=0, items=[], next_cursor=None))

        first = self.send(room, self.a, "visible reply", hidden["message_id"])
        second = self.send(room, self.b, "visible Unicode 诊断")
        exported = n.call("Conversation.Export", request, self.b)
        self.assertEqual(exported["message_count"], 2)
        message = exported["items"][0]["message"]
        self.assertEqual(message["message_id"], first["message_id"])
        self.assertNotIn("reply_to_message_id", message)
        continuation = exported["next_cursor"]
        self.rejected("CursorExpired", "Message.AckRead", dict(id=room["id"],
                      cursor=continuation["position"]), self.b)
        self.send(room, self.a, "arrived after the snapshot")
        n.stop(signal.SIGKILL)
        n.start()
        self.rejected("CursorExpired", "Conversation.Export", dict(request, cursor=dict(continuation, through="3")),
                      self.b)
        self.rejected("CursorExpired", "Conversation.Export", dict(
            request, cursor=continuation, delegation_id=delegation(replacement)), self.b)
        end = n.call("Conversation.Export", dict(request, cursor=continuation), self.b)
        self.assertEqual((end["message_count"], end["next_cursor"]), (2, None))
        self.assertEqual([item["message"]["message_id"] for item in end["items"]], [second["message_id"]])
        self.assertEqual(self.page(room, self.b)["read_sequence"], "0")
        for index in range(15):
            self.send(room, self.a, f"additional export item {index}")

        token_file = n.base / "export-token"
        with os.fdopen(os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as token:
            token.write(self.b)
        output = n.base / "conversation.json"

        def cli(path, grant_ref=issued):
            return n.cli(token_file, "conversation-export", room["id"],
                         "--delegation", delegation(grant_ref), "--output", path)

        self.assertEqual(cli(output)["message_count"], 18)
        content = output.read_bytes()
        document = json.loads(content)
        self.assertEqual(document["format"], "psios/conversation-export/1")
        self.assertEqual(document["messages"], self.page(room, self.b, limit=32)["items"])
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(subprocess.CalledProcessError):
            cli(output)
        self.assertEqual(output.read_bytes(), content)
        binary_name = n.base / os.fsdecode(b"conversation-\xff.json")
        self.assertEqual(cli(binary_name)["message_count"], 18)
        self.assertEqual(binary_name.read_bytes(), content)
        n.call("Grant.Revoke", target(issued["grant_ref"]))
        self.rejected("PermissionDenied", "Conversation.Export", dict(request, cursor=continuation), self.b)
        n.call("Grant.Revoke", target(self.bob_grant["grant_ref"]))
        blocked = n.base / "denied.json"
        with self.assertRaises(subprocess.CalledProcessError):
            cli(blocked, replacement)
        self.assertFalse(blocked.exists())
        self.assertEqual(list(n.base.glob(".psios-conversation-export-*")), [])

    def test_cli_export_diagnostics_reject_unusable_output_before_contacting_core(self):
        n = self.node
        room = self.join(self.create(), self.bob)
        issued = n.call("Grant.Issue", dict(principal_id=self.bob["principal_id"], actions=["chat.export"],
                                            tool_targets=[room["id"]], units=1, ttl_seconds=180))
        delegation = issued["delegation_ref"]["resource_id"]
        token_file = n.base / "export-diagnostic-token"
        with os.fdopen(os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as token:
            token.write(self.b)

        def export(output, grant=delegation):
            return subprocess.run([n.binaries / "psiosctl", "--socket", n.socket, "--token-file", token_file,
                                   "conversation-export", room["id"], "--delegation", grant,
                                   "--output", output], capture_output=True)

        def diagnostic(result):
            self.assertEqual(result.returncode, 1, result.stderr)
            lines = result.stderr.decode().strip().splitlines()
            self.assertEqual(len(lines), 1, result.stderr)
            return lines[0]

        existing = n.base / "existing.json"
        existing.write_bytes(b"keep")
        message = diagnostic(export(existing))
        self.assertIn(str(existing), message)
        self.assertIn("already exists", message)
        self.assertEqual(existing.read_bytes(), b"keep")

        directory = n.base / "existing-directory"
        directory.mkdir()
        message = diagnostic(export(directory))
        self.assertIn(str(directory), message)
        self.assertIn("directory", message)

        missing = n.base / "missing-parent" / "conversation.json"
        message = diagnostic(export(missing))
        self.assertIn(str(missing), message)
        self.assertIn(str(missing.parent), message)
        self.assertFalse(missing.exists())

        not_directory = n.base / "parent-is-a-file"
        not_directory.write_bytes(b"parent")
        target = not_directory / "conversation.json"
        message = diagnostic(export(target))
        self.assertIn(str(target), message)
        self.assertIn(str(not_directory), message)
        self.assertFalse(target.exists())

        message = diagnostic(export("/"))
        self.assertIn('"/"', message)
        self.assertIn("must name a file", message)

        # Local path validation must run before the first Conversation.Export request.
        message = diagnostic(export(existing, "delegation-does-not-exist"))
        self.assertIn("already exists", message)
        self.assertEqual(list(n.base.glob(".psios-conversation-export-*")), [])

    def test_room_consent_capacity_and_fixed_direct_membership(self):
        n = self.node
        spec = dict(key=key(), name="pair-and-group", capacity=3, ttl_seconds=120)
        room = n.call("Conversation.OpenRoom", spec, self.a)
        self.assertEqual(n.call("Conversation.OpenRoom", spec, self.a), room)
        self.rejected("IdempotencyConflict", "Conversation.OpenRoom", dict(spec, capacity=4), self.a)
        self.rejected("PermissionDenied", "Conversation.Get", {"id": room["id"]}, self.c)
        self.assertEqual(n.call("Conversation.List", {}, self.c)["items"], [])
        self.assertEqual(room["kind"], "AdHocRoom")
        invited = self.invite(room, self.bob)
        invited_room = invited["conversation"]
        view = self.get(room, self.b)
        self.assertEqual([m["principal_id"] for m in view["members"]], [self.bob["principal_id"]])
        self.rejected("PermissionDenied", "Message.List", {"id": room["id"]}, self.b)
        self.rejected("PermissionDenied", "Conversation.Respond", dict(
            self.version(invited_room), membership_id=invited["membership_id"], accept=True), self.a)

        decline = n.call("Conversation.Respond", dict(
            self.version(invited_room), membership_id=invited["membership_id"], accept=False), self.b)
        self.assertEqual(decline["members"][0]["reason"], "InvitationDeclined")
        self.assertEqual(n.call("Conversation.List", {}, self.b)["items"], [])
        room = self.join(self.get(room, self.a), self.bob)
        self.assertNotEqual(room["membership_id"], invited["membership_id"])
        self.rejected("PermissionDenied", "Conversation.Invite", dict(
            self.version(room), principal_id=self.carol["principal_id"], ttl_seconds=60), self.b)
        room = self.join(room, self.carol)
        self.assertEqual({m["principal_id"] for m in room["members"]},
                         {agent["principal_id"] for agent in [self.alice, self.bob, self.carol]})
        another, _ = n.agent(ACTIONS)
        self.rejected("QueueFull", "Conversation.Invite", dict(
            self.version(room), principal_id=another["principal_id"], ttl_seconds=60), self.a)
        n.call("Principal.Revoke", target(n.get(self.carol["principal_id"])["reference"]))
        room = self.get(room, self.a)
        self.assertNotIn(self.carol["principal_id"], {m["principal_id"] for m in room["members"]})
        self.invite(room, another)

        direct = n.call("Conversation.OpenDirect", dict(
            key=key(), name="private", recipient_principal_id=self.bob["principal_id"], ttl_seconds=60), self.a)
        self.rejected("UnsupportedCapability", "Conversation.Invite", dict(
            self.version(direct), principal_id=self.carol["principal_id"], ttl_seconds=60), self.a)
        self.rejected("PermissionDenied", "Conversation.Get", {"id": direct["id"]}, another["token"])

    def test_expired_invitation_releases_capacity_and_room_expiry_fences_writes(self):
        room = self.create(capacity=2)
        old = self.invite(room, self.bob, ttl_seconds=1)
        invitation = self.get(room, self.b)["members"][0]
        after(invitation["invitation_valid_until"])
        expired = self.get(room, self.b)["members"][0]
        self.assertEqual((expired["lifecycle"], expired["reason"]), ("Expired", "InvitationExpired"))
        self.rejected("PreconditionFailed", "Conversation.Respond", dict(
            self.version(old["conversation"]), membership_id=old["membership_id"], accept=True), self.b)
        self.join(old["conversation"], self.carol)
        self.rejected("PermissionDenied", "Conversation.Get", {"id": room["id"]}, self.b)

        short = self.create(ttl_seconds=1)
        after(short["expires_at"])
        self.assertEqual(self.get(short, self.a)["lifecycle"], "Archived")
        self.rejected("PreconditionFailed", "Message.OpenSendWindow", dict(id=short["id"], ttl_seconds=60), self.a)
        archived = self.node.call("Conversation.Archive", self.version(short), self.a)
        self.rejected("PreconditionFailed", "Conversation.Reopen", self.version(archived), self.a)

    def test_expired_invitation_is_hidden_from_list_without_affecting_pagination(self):
        rooms = [self.invite(self.create(), self.bob, ttl_seconds=1) for _ in range(4)]
        rooms = sorted((invitation["conversation"] for invitation in rooms), key=lambda room: room["id"])
        first, expiring, last = rooms[:3]
        # Random room IDs do not preserve creation order; wait for every
        # invitation before renewing the two visible pagination entries.
        after(max(member["invitation_valid_until"] for room in rooms
                  for member in room["members"]
                  if member["principal_id"] == self.bob["principal_id"]))
        first = self.invite(first, self.bob)["conversation"]
        last = self.invite(last, self.bob)["conversation"]

        expected_ids = [first["id"], last["id"]]

        def pages():
            first_page = self.node.call("Conversation.List", {"limit": 1}, self.b)
            self.assertEqual([room["id"] for room in first_page["items"]], expected_ids[:1])
            self.assertEqual(first_page["next_after_id"], expected_ids[0])
            second_page = self.node.call("Conversation.List", {
                "after_id": first_page["next_after_id"], "limit": 1}, self.b)
            self.assertEqual([room["id"] for room in second_page["items"]], expected_ids[1:])
            self.assertIsNone(second_page["next_after_id"])
            return first_page, second_page

        before_cleanup = pages()
        self.assertNotIn(expiring["id"], [room["id"] for room in self.node.call(
            "Conversation.List", {}, self.b)["items"]])
        self.invite(expiring, self.carol)
        self.assertEqual(pages(), before_cleanup)
        self.assertEqual([room["id"] for room in self.node.call(
            "Conversation.List", {}, self.b)["items"]], expected_ids)

    def test_remove_member_cancels_live_invitation_and_rejects_expired_invitation(self):
        room = self.create(capacity=2)
        live = self.invite(room, self.bob, ttl_seconds=60)
        removed = self.node.call("Conversation.RemoveMember", dict(
            self.version(live["conversation"]), membership_id=live["membership_id"]), self.a)
        self.assertNotEqual(removed["resource_version"], live["conversation"]["resource_version"])
        self.assertNotEqual(removed["membership_revision"], live["conversation"]["membership_revision"])
        self.assertEqual([m["principal_id"] for m in removed["members"]], [self.alice["principal_id"]])
        self.rejected("PermissionDenied", "Conversation.Get", {"id": room["id"]}, self.b)
        self.rejected("PermissionDenied", "Conversation.Respond", dict(
            self.version(removed), membership_id=live["membership_id"], accept=True), self.b)
        self.rejected("PreconditionFailed", "Conversation.RemoveMember", dict(
            self.version(removed), membership_id=live["membership_id"]), self.a)

        expiring = self.invite(removed, self.bob, ttl_seconds=1)
        self.assertNotEqual(expiring["membership_id"], live["membership_id"])
        invitation = self.get(room, self.b)["members"][0]
        after(invitation["invitation_valid_until"])
        expired_room = self.get(room, self.a)
        expired_member = next(m for m in expired_room["members"] if m["membership_id"] == expiring["membership_id"])
        self.assertEqual((expired_member["lifecycle"], expired_member["reason"]), ("Expired", "InvitationExpired"))
        self.rejected("PreconditionFailed", "Conversation.RemoveMember", dict(
            self.version(expired_room), membership_id=expiring["membership_id"]), self.a)
        still = self.get(room, self.a)
        self.assertEqual(still["resource_version"], expired_room["resource_version"])
        self.assertEqual(still["membership_revision"], expired_room["membership_revision"])
        self.assertEqual(still["members"], expired_room["members"])
        swept = self.invite(still, self.carol, ttl_seconds=60)["conversation"]
        self.rejected("PreconditionFailed", "Conversation.RemoveMember", dict(
            self.version(swept), membership_id=expiring["membership_id"]), self.a)

    def test_archived_and_expired_rooms_reject_remove_and_leave(self):
        n = self.node
        room = self.join(self.create(capacity=2), self.bob)
        membership_id = room["membership_id"]
        archived = n.call("Conversation.Archive", self.version(room), self.a)
        before = self.get(room, self.a)
        self.assertEqual(before["lifecycle"], "Archived")

        def rejected_archived(method, params, token):
            with self.assertRaises(Failure) as denied:
                n.call(method, params, token)
            self.assertEqual(denied.exception.code, "PreconditionFailed")
            self.assertEqual(denied.exception.args[0]["message"], "room archived or expired")

        rejected_archived("Conversation.RemoveMember", dict(
            self.version(archived), membership_id=membership_id), self.a)
        rejected_archived("Conversation.Leave", self.version(archived), self.b)
        after_archive = self.get(room, self.a)
        self.assertEqual((after_archive["resource_version"], after_archive["membership_revision"]),
                         (before["resource_version"], before["membership_revision"]))
        member = next(m for m in after_archive["members"] if m["membership_id"] == membership_id)
        self.assertEqual(member["lifecycle"], "Active")

        short = self.join(self.create(capacity=2, ttl_seconds=3), self.bob)
        membership_id = short["membership_id"]
        after(short["expires_at"])
        before = self.get(short, self.a)
        self.assertEqual(before["lifecycle"], "Archived")
        rejected_archived("Conversation.RemoveMember", dict(
            self.version(before), membership_id=membership_id), self.a)
        rejected_archived("Conversation.Leave", self.version(before), self.b)
        after_expiry = self.get(short, self.a)
        self.assertEqual((after_expiry["resource_version"], after_expiry["membership_revision"]),
                         (before["resource_version"], before["membership_revision"]))
        member = next(m for m in after_expiry["members"] if m["membership_id"] == membership_id)
        self.assertEqual(member["lifecycle"], "Active")

    def test_principal_revoke_skips_expired_invitation_and_removes_live_invitation(self):
        n = self.node
        expired_room = self.create(capacity=2)
        expiring = self.invite(expired_room, self.bob, ttl_seconds=1)
        swept_room = self.create(capacity=2)
        swept_expiring = self.invite(swept_room, self.bob, ttl_seconds=1)
        deadline = max(
            self.get(expired_room, self.b)["members"][0]["invitation_valid_until"],
            self.get(swept_room, self.b)["members"][0]["invitation_valid_until"],
        )
        after(deadline)
        expired_before = self.get(expired_room, self.a)
        expired_member = next(
            m for m in expired_before["members"] if m["membership_id"] == expiring["membership_id"])
        self.assertEqual((expired_member["lifecycle"], expired_member["reason"]), ("Expired", "InvitationExpired"))
        swept_before = self.invite(self.get(swept_room, self.a), self.carol, ttl_seconds=60)["conversation"]

        live_room = self.create(capacity=2)
        live = self.invite(live_room, self.bob, ttl_seconds=60)
        live_before = live["conversation"]
        self.rejected("QueueFull", "Conversation.Invite", dict(
            self.version(live_before), principal_id=self.carol["principal_id"], ttl_seconds=60), self.a)

        active_room = self.join(self.create(capacity=2), self.bob)
        active_before = self.get(active_room, self.a)

        n.call("Principal.Revoke", target(n.get(self.bob["principal_id"])["reference"]))

        expired_after = self.get(expired_room, self.a)
        self.assertEqual(expired_after["resource_version"], expired_before["resource_version"])
        self.assertEqual(expired_after["membership_revision"], expired_before["membership_revision"])
        self.assertEqual([m["principal_id"] for m in expired_after["members"]], [self.alice["principal_id"]])
        self.rejected("PreconditionFailed", "Conversation.RemoveMember", dict(
            self.version(expired_after), membership_id=expiring["membership_id"]), self.a)
        self.invite(expired_before, self.carol, ttl_seconds=60)

        swept_after = self.get(swept_room, self.a)
        self.assertEqual(swept_after, swept_before)
        self.rejected("PreconditionFailed", "Conversation.RemoveMember", dict(
            self.version(swept_after), membership_id=swept_expiring["membership_id"]), self.a)

        live_after = self.get(live_room, self.a)
        self.assertNotEqual(live_after["resource_version"], live_before["resource_version"])
        self.assertNotEqual(live_after["membership_revision"], live_before["membership_revision"])
        self.assertEqual([m["principal_id"] for m in live_after["members"]], [self.alice["principal_id"]])
        self.invite(live_after, self.carol, ttl_seconds=60)

        active_after = self.get(active_room, self.a)
        self.assertNotEqual(active_after["resource_version"], active_before["resource_version"])
        self.assertNotEqual(active_after["membership_revision"], active_before["membership_revision"])
        self.assertEqual([m["principal_id"] for m in active_after["members"]], [self.alice["principal_id"]])
        self.invite(active_after, self.carol, ttl_seconds=60)

    def test_owner_transfer_preserves_new_owners_history_boundary(self):
        n = self.node
        room = self.create()
        private = self.send(room, self.a, "before successor joined")
        successor = self.join(room, self.bob)
        invited = self.invite(successor, self.carol)
        room = invited["conversation"]
        self.rejected("PreconditionFailed", "Conversation.TransferOwner", dict(
            self.version(room), membership_id=invited["membership_id"]), self.a)
        change = dict(self.version(room), membership_id=successor["membership_id"])
        self.rejected("Conflict", "Conversation.TransferOwner", dict(
            change, expected_resource_version=successor["resource_version"]), self.a)
        self.rejected("PermissionDenied", "Conversation.TransferOwner", change, self.b)
        n.call("Grant.Revoke", target(self.bob_grant["grant_ref"]))
        self.rejected("PermissionDenied", "Conversation.TransferOwner", change, self.a)
        n.call("Grant.Issue", dict(principal_id=self.bob["principal_id"], actions=ACTIONS, ttl_seconds=120, units=1))
        room = n.call("Conversation.TransferOwner", change, self.a)
        self.assertEqual(room["owner_principal_id"], self.bob["principal_id"])
        self.rejected("PermissionDenied", "Conversation.Archive", self.version(room), self.a)
        self.rejected("NotFound", "Message.Get", dict(
            conversation_id=room["id"], message_id=private["message_id"]), self.b)

        departed = n.call("Conversation.Leave", self.version(room), self.a)
        self.assertEqual(departed["membership"]["lifecycle"], "Left")
        n.call("Principal.Revoke", target(n.get(self.alice["principal_id"])["reference"]))
        n.stop(signal.SIGKILL)
        n.start()
        room = self.get(room, self.b)
        self.assertEqual((room["lifecycle"], room["membership_id"]), ("Active", successor["membership_id"]))
        joined = n.call("Conversation.Respond", dict(self.version(room),
            membership_id=invited["membership_id"], accept=True), self.c)
        self.assertEqual(joined["lifecycle"], "Active")
        self.assertEqual(self.send(room, self.b, "owned after restart")["conversation_seq"], "2")

    def test_archive_and_reopen_retire_pending_windows_and_invitations(self):
        n = self.node
        room = self.join(self.create(), self.bob)
        invitation = self.invite(room, self.carol)
        room = invitation["conversation"]
        accepted = self.send(room, self.b, "accepted before archive")
        old = self.prepare(room, self.b, "prepared before archive")
        archived = n.call("Conversation.Archive", self.version(room), self.a)
        self.assertEqual(archived["lifecycle"], "Archived")
        self.assertEqual(self.page(room, self.b)["items"][0]["message"]["message_id"], accepted["message_id"])
        self.rejected("PermissionDenied", "Conversation.Get", {"id": room["id"]}, self.c)
        self.rejected("PreconditionFailed", "Message.Send", old, self.b)
        self.rejected("PermissionDenied", "Conversation.Reopen", self.version(archived), self.b)
        self.rejected("Conflict", "Conversation.Reopen", self.version(room), self.a)

        n.stop(signal.SIGKILL)
        n.start()
        reopened = n.call("Conversation.Reopen", self.version(archived), self.a)
        self.assertEqual(reopened["lifecycle"], "Active")
        self.rejected("IdempotencyKeyExpired", "Message.Send", old, self.b)
        fresh = self.invite(reopened, self.carol)
        self.assertNotEqual(fresh["membership_id"], invitation["membership_id"])
        self.rejected("PermissionDenied", "Conversation.Respond", dict(self.version(fresh["conversation"]),
            membership_id=invitation["membership_id"], accept=True), self.c)
        self.assertEqual(self.send(reopened, self.b, "written after reopen")["conversation_seq"], "2")

    def test_reopening_reacquires_capacity_for_all_existing_members(self):
        n = self.node
        room = self.join(self.create(), self.bob)
        archived = n.call("Conversation.Archive", self.version(room), self.a)
        admitted = [n.call("Conversation.OpenDirect", {
            "key": key(), "name": f"follow-up-{index}", "ttl_seconds": 120,
            "recipient_principal_id": self.bob["principal_id"],
        }, self.c) for index in range(64)]
        self.rejected("QueueFull", "Conversation.Reopen", self.version(archived), self.a)
        self.assertEqual(self.get(room, self.a), archived)
        n.call("Conversation.Respond", dict(self.version(admitted[0]), accept=False), self.b)
        reopened = n.call("Conversation.Reopen", self.version(archived), self.a)
        self.assertEqual(reopened["lifecycle"], "Active")
        self.assertEqual(self.send(reopened, self.b, "retained member can write again")["conversation_seq"], "1")

    def test_declined_room_membership_versions_leave_seats_available(self):
        room = self.create(capacity=2)
        for _ in range(128):
            invitation = self.invite(room, self.bob)
            response = self.node.call("Conversation.Respond", dict(
                self.version(invitation["conversation"]), membership_id=invitation["membership_id"],
                accept=False), self.b)
            self.assertEqual(response["lifecycle"], "Active")
            room = response
        joined = self.join(room, self.bob)
        self.assertEqual(self.send(joined, self.b, "accepted the current invitation")["conversation_seq"], "1")

    def test_node_limit_counts_live_rooms_and_retains_archived_history(self):
        n = self.node
        owners = [self.a, self.b, self.c] + [n.agent(ACTIONS)[0]["token"] for _ in range(5)]
        earliest = None
        for owner in owners:
            for index in range(64):
                room = n.call("Conversation.OpenRoom", {"key": key(), "name": f"room-{index}",
                              "capacity": 2, "ttl_seconds": 600}, owner)
                if earliest is None:
                    earliest = room
        successor = n.agent(ACTIONS)[0]["token"]
        request = {"key": key(), "name": "replacement room", "capacity": 2, "ttl_seconds": 600}
        self.rejected("QueueFull", "Conversation.OpenRoom", request, successor)
        archived = n.call("Conversation.Archive", self.version(earliest), self.a)
        n.stop(signal.SIGKILL)
        n.start()
        admitted = n.call("Conversation.OpenRoom", request, successor)
        self.assertEqual(admitted["lifecycle"], "Active")
        self.assertEqual(self.get(earliest, self.a), archived)
        self.rejected("QueueFull", "Conversation.Reopen", self.version(archived), self.a)

    def test_history_begins_at_join_and_hidden_reply_is_filtered(self):
        n = self.node
        room = self.create()
        hidden = self.send(room, self.a, "owner-only before the join")
        room = self.join(room, self.bob)
        page = self.page(room, self.b)
        self.assertEqual((page["items"], page["read_sequence"]), ([], "0"))
        self.assertEqual(n.call("Message.AckRead", dict(id=room["id"], cursor=page["cursor"]), self.b),
                         {"read_sequence": "0"})
        lookup = dict(conversation_id=room["id"], message_id=hidden["message_id"])
        self.rejected("NotFound", "Message.Get", lookup, self.b)
        with self.assertRaises(Failure) as problem:
            self.prepare(room, self.b, "cannot reply across the join boundary", reply_to_message_id=hidden["message_id"])
        self.assertEqual(problem.exception.code, "NotFound")

        visible = self.send(room, self.a, "visible response", reply=hidden["message_id"])
        pending = self.prepare(room, self.b, "durable reply", reply_to_message_id=visible["message_id"])
        receipt = n.call("Message.Send", pending, self.b)
        n.stop(signal.SIGKILL)
        n.start()
        duplicate = n.call("Message.Send", pending, self.b)
        self.assertEqual(duplicate, dict(receipt, deduplicated=True))
        page = self.page(room, self.b)
        self.assertEqual([row["message"]["message_id"] for row in page["items"]],
                         [visible["message_id"], receipt["message_id"]])
        self.assertNotIn("reply_to_message_id", page["items"][0]["message"])
        got = n.call("Message.Get", dict(lookup, message_id=visible["message_id"]), self.b)
        self.assertEqual(got, page["items"][0])
        self.assertEqual(page["items"][1]["message"]["reply_to_message_id"], visible["message_id"])
        owner = self.page(room, self.a)
        self.assertEqual(owner["items"][1]["message"]["reply_to_message_id"], hidden["message_id"])

    def test_threads_keep_durable_sparse_pages_and_never_advance_room_read_offset(self):
        n = self.node
        room = self.join(self.create(), self.bob)
        root = self.send(room, self.a, "thread root")["message_id"]
        alternate = self.send(room, self.a, "independent conversation topic")["message_id"]
        pending = self.prepare(room, self.b, "first threaded message", thread_id=root, reply_to_message_id=root)
        first = n.call("Message.Send", pending, self.b)
        unrelated = self.send(room, self.b, "unread topic")["message_id"]
        continued = self.prepare(room, self.a, "nested reply", thread_id=root, reply_to_message_id=first["message_id"])
        last = n.call("Message.Send", continued, self.a)["message_id"]

        def ids(page):
            return [row["message"]["message_id"] for row in page["items"]]

        page = self.page(room, self.b, thread_id=root, limit=2)
        self.assertEqual(ids(page), [root, first["message_id"]])
        self.assertTrue(page["has_more"])
        self.assertNotIn("thread_id", page["items"][0]["message"])
        self.assertEqual(page["items"][1]["message"]["thread_id"], root)
        cursor = page["cursor"]
        self.rejected("CursorExpired", "Message.AckRead", dict(id=room["id"], cursor=cursor), self.b)
        self.rejected("CursorExpired", "Message.List", dict(id=room["id"], cursor=cursor), self.b)
        self.rejected("CursorExpired", "Message.List", dict(id=room["id"], cursor=cursor, thread_id=alternate), self.b)
        self.rejected("CursorExpired", "Message.List", dict(id=room["id"], cursor=cursor, thread_id=root), self.a)
        self.rejected("NotFound", "Message.List", dict(id=room["id"], thread_id=first["message_id"]), self.a)
        self.rejected("PermissionDenied", "Message.List", dict(id=room["id"], thread_id=root), self.c)
        with self.assertRaises(Failure) as problem:
            self.prepare(room, self.b, "cross-thread reply", thread_id=root, reply_to_message_id=alternate)
        self.assertEqual(problem.exception.code, "NotFound")
        tampered = dict(pending, thread_id=alternate)
        self.rejected("InvalidArgument", "Message.Send", tampered, self.b)

        n.stop(signal.SIGKILL)
        n.start()
        self.assertEqual(n.call("Message.Send", pending, self.b), dict(first, deduplicated=True))
        tail = self.page(room, self.b, thread_id=root, cursor=cursor)
        self.assertEqual(ids(tail), [last])
        self.assertFalse(tail["has_more"])
        lookup = dict(conversation_id=room["id"], message_id=last)
        self.assertEqual(n.call("Message.Get", lookup, self.b), tail["items"][0])
        self.assertEqual(tail["items"][0]["message"]["reply_to_message_id"], first["message_id"])
        complete = self.page(room, self.b)
        self.assertEqual(ids(complete), [root, alternate, first["message_id"], unrelated, last])
        self.assertEqual(complete["read_sequence"], "0")

    def test_thread_anchor_visibility_follows_each_membership(self):
        n = self.node
        room = self.create()
        root = self.send(room, self.a, "before Bob joined")["message_id"]
        room = self.join(room, self.bob)
        response = self.prepare(room, self.a, "after Bob joined", thread_id=root, reply_to_message_id=root)
        response_id = n.call("Message.Send", response, self.a)["message_id"]
        hidden = dict(id=room["id"], thread_id=root)
        self.rejected("NotFound", "Message.List", hidden, self.b)
        with self.assertRaises(Failure) as problem:
            self.prepare(room, self.b, "cannot use the hidden root", thread_id=root)
        self.assertEqual(problem.exception.code, "NotFound")
        visible = self.page(room, self.b)["items"][0]
        self.assertEqual(visible["message"]["message_id"], response_id)
        self.assertNotIn("thread_id", visible["message"])
        self.assertNotIn("reply_to_message_id", visible["message"])
        self.assertEqual(self.page(room, self.a, thread_id=root)["items"][1]["message"]["thread_id"], root)

        joined_root = self.send(room, self.a, "root Bob can first see")["message_id"]
        joined_query = dict(id=room["id"], thread_id=joined_root)
        prior = n.call("Message.List", joined_query, self.b)["cursor"]
        separate_room = self.create()
        self.rejected("NotFound", "Message.List", dict(id=separate_room["id"], thread_id=joined_root), self.a)
        n.call("Conversation.Leave", self.version(self.get(room, self.b)), self.b)
        self.rejected("PermissionDenied", "Message.List", dict(joined_query, cursor=prior), self.b)
        self.join(self.get(room, self.a), self.bob)
        self.rejected("NotFound", "Message.List", dict(joined_query, cursor=prior), self.b)

    def test_message_search_fences_literal_terms_threads_and_hidden_history(self):
        n = self.node
        room = self.create()
        hidden = self.send(room, self.a, "磁盘故障 private before Bob joined")["message_id"]
        room = self.join(room, self.bob)
        root = self.send(room, self.a, "复核记录")["message_id"]
        room_match = self.send(room, self.a, "磁盘故障 outside the thread")["message_id"]
        prepared = self.prepare(room, self.a, "磁盘故障 确认", thread_id=root)
        thread_match = n.call("Message.Send", prepared, self.a)["message_id"]
        self.send(room, self.b, "standalone unrelated message")

        def ids(page):
            return [item["message"]["message_id"] for item in page["items"]]

        term = "磁盘故障"
        page = self.page(room, self.b, contains=term, limit=1)
        cursor = page["cursor"]
        self.assertTrue(page["has_more"])
        self.assertEqual(ids(page), [room_match])
        self.assertEqual(page["read_sequence"], "0")
        self.assertEqual(ids(self.page(room, self.b, contains=term, thread_id=root)), [thread_match])
        self.assertEqual(ids(self.page(room, self.b, contains="outside")), [room_match])
        self.assertEqual(ids(self.page(room, self.b, contains="Outside")), [])
        self.assertEqual(ids(self.page(room, self.b, contains="%")), [])
        self.assertEqual(ids(self.page(room, self.a, contains=term)), [hidden, room_match, thread_match])
        self.rejected("InvalidArgument", "Message.List", dict(id=room["id"], contains=""), self.b)
        self.rejected("InvalidArgument", "Message.List", dict(id=room["id"], contains="故" * 86), self.b)
        self.rejected("CursorExpired", "Message.AckRead", dict(id=room["id"], cursor=cursor), self.b)
        self.rejected("CursorExpired", "Message.List", dict(id=room["id"], cursor=cursor, contains="other"), self.b)
        self.rejected("CursorExpired", "Message.List",
                      dict(id=room["id"], cursor=cursor, contains=term, thread_id=root), self.b)
        self.rejected("CursorExpired", "Message.List", dict(id=room["id"], cursor=cursor, contains=term), self.a)

        n.stop(signal.SIGKILL)
        n.start()
        later = self.send(room, self.a, "磁盘故障 after restart")["message_id"]
        remaining = self.page(room, self.b, contains=term, cursor=cursor)
        self.assertEqual(ids(remaining), [thread_match, later])
        self.assertFalse(remaining["has_more"])

    @unittest.skipUnless(os.getenv("PSIOS_CHAT_THREADS_PREVIOUS_BIN_DIR"), "requires pinned format-151 binaries")
    def test_thread_migration_preserves_existing_messages_and_room_cursor(self):
        def verify(node):
            return json.loads(subprocess.check_output(
                [*node.daemon, "verify", "--scratch-dir", str(node.base)], timeout=30))

        current = self.node.binaries
        self.node.stop()
        expected = verify(self.node)
        self.assertGreaterEqual(expected["database_format"], 152)
        self.assertEqual((expected["witness"], expected["migration_required"]), ("Confirmed", False))
        old_bin = Path(os.environ["PSIOS_CHAT_THREADS_PREVIOUS_BIN_DIR"])
        self.node = Node(old_bin)
        self.addCleanup(self.node.close)
        n = self.node
        self.alice, _ = n.agent(ACTIONS)
        self.bob, _ = n.agent(ACTIONS)
        self.a, self.b = self.alice["token"], self.bob["token"]
        room = self.join(self.create(), self.bob)
        first = self.send(room, self.a, "existing root")["message_id"]
        pending = self.prepare(room, self.b, "existing unthreaded reply", reply_to_message_id=first)
        receipt = n.call("Message.Send", pending, self.b)
        before = self.page(room, self.b, limit=1)
        n.stop(signal.SIGKILL)

        n.daemon[0] = str(current / "psiosd")
        report = verify(n)
        self.assertEqual((report["database_format"], report["migration_required"]), (151, True))
        n.start()
        self.assertEqual(n.call("Message.Send", pending, self.b), dict(receipt, deduplicated=True))
        tail = self.page(room, self.b, cursor=before["cursor"])
        self.assertEqual(tail["items"][0]["message"]["reply_to_message_id"], first)
        self.assertNotIn("thread_id", tail["items"][0]["message"])
        threaded = self.prepare(room, self.a, "new thread reply", thread_id=first)
        newest = n.call("Message.Send", threaded, self.a)["message_id"]
        thread = self.page(room, self.b, thread_id=first)
        self.assertEqual([row["message"]["message_id"] for row in thread["items"]], [first, newest])
        n.stop()
        updated = verify(n)
        self.assertEqual((updated["database_format"], updated["migration_required"]),
                         (expected["database_format"], False))
        self.assertEqual(updated["node_id"], report["node_id"])
        self.assertEqual(updated["witness"], "Confirmed")

    def test_removal_fences_concurrent_send_and_rejoin_creates_new_identity(self):
        n = self.node
        room = self.join(self.create(), self.bob)
        self.send(room, self.b, "before removal")
        before = self.page(room, self.b)
        self.assertEqual(n.call("Message.AckRead", dict(id=room["id"], cursor=before["cursor"]), self.b),
                         {"read_sequence": "1"})
        pending = self.prepare(room, self.b, "concurrent with removal")
        remove = dict(self.version(room), membership_id=room["membership_id"])

        def publish():
            try:
                return n.call("Message.Send", pending, self.b)["message_id"]
            except Failure as problem:
                self.assertEqual(problem.code, "PermissionDenied")
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            sent = workers.submit(publish)
            changed = workers.submit(n.call, "Conversation.RemoveMember", remove, self.a)
            message_id, room = sent.result(), changed.result()
        owner_messages = [row["message"]["message_id"] for row in self.page(room, self.a)["items"]]
        self.assertEqual(len(owner_messages), 2 if message_id else 1)
        if message_id:
            self.assertEqual(owner_messages[-1], message_id)
        self.rejected("PermissionDenied", "Message.Send", pending, self.b)
        self.rejected("PermissionDenied", "Message.List", {"id": room["id"], "cursor": before["cursor"]}, self.b)

        room = self.join(room, self.bob)
        self.assertNotEqual(room["membership_id"], remove["membership_id"])
        self.rejected("CursorExpired", "Message.List", {"id": room["id"], "cursor": before["cursor"]}, self.b)
        self.rejected("IdempotencyKeyExpired", "Message.Send", pending, self.b)
        self.assertEqual(self.page(room, self.b)["read_sequence"], "0")
        self.assertEqual(self.page(room, self.b)["items"], [])
        self.send(room, self.b, "member again")
        self.rejected("PreconditionFailed", "Conversation.Leave", self.version(room), self.a)
        left = n.call("Conversation.Leave", self.version(room), self.b)
        self.assertEqual(left["membership"]["reason"], "LeftByMember")
        self.rejected("PermissionDenied", "Message.List", {"id": room["id"]}, self.b)

    def test_revocation_and_target_scopes_survive_recovery(self):
        n = self.node
        room = self.join(self.create(), self.bob)
        original = self.send(room, self.a, "retained when the owner is revoked")
        n.call("Grant.Revoke", target(self.bob_grant["grant_ref"]))
        self.rejected("PermissionDenied", "Message.List", {"id": room["id"]}, self.b)
        node_id = n.call("Node.Get", {})["reference"]["resource_id"]
        wrong = n.call("Grant.Issue", dict(principal_id=self.bob["principal_id"], actions=ACTIONS,
                                          ttl_seconds=400, units=1, tool_targets=[node_id]))
        self.assertEqual(n.call("Conversation.List", {}, self.b)["items"], [])
        self.rejected("PermissionDenied", "Conversation.Get", {"id": room["id"]}, self.b)
        n.call("Grant.Revoke", target(wrong["grant_ref"]))
        n.call("Grant.Issue", dict(principal_id=self.bob["principal_id"], actions=ACTIONS,
                                  ttl_seconds=400, units=1))
        n.call("Principal.Revoke", target(n.get(self.alice["principal_id"])["reference"]))
        n.stop(signal.SIGKILL)
        n.start()
        self.assertEqual(self.get(room, self.b)["lifecycle"], "Archived")
        self.assertEqual(self.page(room, self.b)["items"][0]["message"]["message_id"], original["message_id"])
        self.rejected("PreconditionFailed", "Message.OpenSendWindow", dict(id=room["id"], ttl_seconds=60), self.b)
        self.rejected("AuthenticationRequired", "Conversation.Get", {"id": room["id"]}, self.a)

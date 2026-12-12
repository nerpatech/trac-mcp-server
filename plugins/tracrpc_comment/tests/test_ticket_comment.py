# -*- coding: utf-8 -*-
"""Tests for TicketCommentRPC against a real Trac environment."""

import unittest

# Registers DefaultTicketPolicy (needed by PermissionRefusalTestCase). The
# import is process-wide: TicketModule and DefaultTicketPolicy are then
# registered for every plugin test module collected in the same pytest run
# that enables "trac.*" (e.g. test_timeline.py).
import trac.ticket.web_ui  # noqa: F401
from trac.core import Component, TracError, implements
from trac.perm import (
    IPermissionPolicy,
    PermissionError,
    PermissionSystem,
)
from trac.resource import Resource, ResourceNotFound
from trac.test import EnvironmentStub, MockRequest
from trac.ticket.model import Ticket
from tracrpc_comment.ticket_comment import (
    TicketCommentRPC,
    _comment_resource,
    _quote_of,
    _substantive_fields,
)


class TicketCommentRPCTestCase(unittest.TestCase):
    def setUp(self):
        self.env = EnvironmentStub(
            default_data=True, enable=["trac.*", "tracrpc_comment.*"]
        )
        perm = PermissionSystem(self.env)
        for action in (
            "TICKET_VIEW",
            "TICKET_APPEND",
            "TICKET_MODIFY",
            "TICKET_EDIT_COMMENT",
            "TICKET_ADMIN",
        ):
            perm.grant_permission("editor", action)
        self.rpc = TicketCommentRPC(self.env)

    def tearDown(self):
        self.env.reset_db()

    # helpers

    def _req(self, authname="editor"):
        return MockRequest(self.env, authname=authname)

    def _ticket(self, **kw):
        ticket = Ticket(self.env)
        ticket["summary"] = kw.pop("summary", "a ticket")
        ticket["status"] = kw.pop("status", "new")
        for key, value in kw.items():
            ticket[key] = value
        ticket.insert()
        return ticket

    def _comment(self, ticket, text, author="editor", **fields):
        for key, value in fields.items():
            ticket[key] = value
        ticket.save_changes(author, text)
        return ticket

    def _body(self, ticket_id, cnum):
        change = Ticket(self.env, ticket_id).get_change(cnum)
        return change["fields"]["comment"]["new"]

    # editComment

    def test_edit_replaces_body_and_keeps_history(self):
        ticket = self._ticket()
        self._comment(ticket, "original text")

        self.rpc.editComment(
            self._req(), ticket.id, 1, "corrected text"
        )

        self.assertEqual("corrected text", self._body(ticket.id, 1))
        history = self.rpc.getCommentHistory(self._req(), ticket.id, 1)
        self.assertEqual(2, len(history))
        self.assertEqual("original text", history[0][3])
        self.assertEqual("corrected text", history[1][3])

    def test_edit_twice_appends_to_the_history_chain(self):
        """A second edit must extend the history, not overwrite the first.

        Each edit adds another ``_comment<rev>`` row holding the superseded
        text, so revision numbering has to keep walking that chain. An
        implementation that resolved the comment once and reused a stale
        timestamp would pass with a single edit and lose ``v1`` here.
        """
        ticket = self._ticket()
        self._comment(ticket, "v0")

        self.rpc.editComment(self._req(), ticket.id, 1, "v1")
        self.rpc.editComment(self._req(), ticket.id, 1, "v2")

        self.assertEqual("v2", self._body(ticket.id, 1))
        history = self.rpc.getCommentHistory(self._req(), ticket.id, 1)
        self.assertEqual(
            ["v0", "v1", "v2"], [row[3] for row in history]
        )

    def test_edit_unknown_comment_raises(self):
        ticket = self._ticket()
        with self.assertRaises(TracError):
            self.rpc.editComment(self._req(), ticket.id, 99, "nope")

    # deleteComment

    def test_delete_comment_only_change_succeeds(self):
        ticket = self._ticket()
        self._comment(ticket, "just a comment")

        self.assertTrue(
            self.rpc.deleteComment(self._req(), ticket.id, 1)
        )
        self.assertIsNone(Ticket(self.env, ticket.id).get_change(1))

    def test_delete_refuses_when_the_change_carries_fields(self):
        """The headline guard.

        ``delete_change`` deletes the whole change-set at that timestamp and
        REVERTS its field changes. Deleting the comment that accompanied a
        close would reopen the ticket.
        """
        ticket = self._ticket()
        self._comment(
            ticket, "closing this", status="closed", resolution="fixed"
        )

        with self.assertRaises(TracError) as caught:
            self.rpc.deleteComment(self._req(), ticket.id, 1)

        message = str(caught.exception)
        self.assertIn("status", message)
        self.assertIn("resolution", message)
        self.assertIn("force=True", message)

        # The refusal must be inert: nothing deleted, nothing reverted.
        after = Ticket(self.env, ticket.id)
        self.assertEqual("closed", after["status"])
        self.assertIsNotNone(after.get_change(1))

    def test_delete_with_force_reverts_the_bundled_fields(self):
        """Documents the hazard rather than merely avoiding it.

        This is the behaviour the guard exists to warn about: forcing the
        delete really does roll the ticket back to 'new'.
        """
        ticket = self._ticket()
        self._comment(
            ticket, "closing this", status="closed", resolution="fixed"
        )

        self.assertTrue(
            self.rpc.deleteComment(
                self._req(), ticket.id, 1, force=True
            )
        )

        after = Ticket(self.env, ticket.id)
        self.assertIsNone(after.get_change(1))
        self.assertEqual("new", after["status"])

    def test_delete_unknown_comment_raises(self):
        ticket = self._ticket()
        with self.assertRaises(TracError):
            self.rpc.deleteComment(self._req(), ticket.id, 99)

    # _substantive_fields

    def test_substantive_fields_ignores_comment_and_internals(self):
        change = {
            "fields": {
                "comment": {},
                "_comment0": {},
                "status": {},
                "owner": {},
            }
        }
        self.assertEqual(
            ["owner", "status"], _substantive_fields(change)
        )

    def test_substantive_fields_empty_for_a_plain_comment(self):
        self.assertEqual(
            [], _substantive_fields({"fields": {"comment": {}}})
        )

    def test_an_edited_comment_is_still_deletable_without_force(self):
        """An edit adds ``_comment0``/``_comment1`` rows to the change-set.

        Those are internal, so a comment that has merely been edited must not
        start looking like a bundled field change and become undeletable.
        """
        ticket = self._ticket()
        self._comment(ticket, "original")
        self.rpc.editComment(self._req(), ticket.id, 1, "edited")

        self.assertTrue(
            self.rpc.deleteComment(self._req(), ticket.id, 1)
        )

    # replyToComment

    def test_reply_records_threading_in_the_stored_cnum(self):
        """The point of the method: real threading, not just quoted text.

        Trac stores a reply's number as "<parent>.<child>" in the comment
        row's oldvalue. That marker is what makes the UI nest the reply, and
        it is precisely what `ticket.update` cannot produce.
        """
        ticket = self._ticket()
        self._comment(ticket, "the question")

        new_cnum = self.rpc.replyToComment(
            self._req(), ticket.id, 1, "the answer"
        )

        self.assertEqual(2, new_cnum)
        stored = dict(
            self.env.db_query(
                "SELECT newvalue, oldvalue FROM ticket_change "
                "WHERE ticket=%s AND field='comment'",
                (ticket.id,),
            )
        )
        self.assertEqual("1.2", stored["the answer"])
        self.assertEqual("1", stored["the question"])

    def test_reply_is_addressable_by_its_plain_number(self):
        """A threaded reply must still resolve through the normal cnum path.

        This is the `%.N` LIKE branch of `_find_change`, and it is the reason
        every other method here keeps working on replies.
        """
        ticket = self._ticket()
        self._comment(ticket, "the question")
        self.rpc.replyToComment(self._req(), ticket.id, 1, "the answer")

        self.rpc.editComment(
            self._req(), ticket.id, 2, "a better answer"
        )
        self.assertEqual("a better answer", self._body(ticket.id, 2))

    def test_reply_without_quote_posts_only_the_new_text(self):
        ticket = self._ticket()
        self._comment(ticket, "the question")
        self.rpc.replyToComment(self._req(), ticket.id, 1, "the answer")
        self.assertEqual("the answer", self._body(ticket.id, 2))

    def test_reply_with_quote_prepends_tracs_own_preamble(self):
        ticket = self._ticket()
        self._comment(ticket, "line one\nline two")
        self.rpc.replyToComment(
            self._req(), ticket.id, 1, "my answer", True
        )

        self.assertEqual(
            "Replying to [comment:1 editor]:\n"
            "> line one\n"
            "> line two\n"
            "\n"
            "my answer",
            self._body(ticket.id, 2),
        )

    def test_reply_to_missing_comment_raises(self):
        ticket = self._ticket()
        with self.assertRaises(TracError):
            self.rpc.replyToComment(self._req(), ticket.id, 99, "nope")

    def test_quote_helper_handles_an_empty_parent_body(self):
        quoted = _quote_of({"fields": {}, "author": "someone"}, 3)
        self.assertEqual("Replying to [comment:3 someone]:\n\n", quoted)

    # getCommentHistory

    def test_history_of_unedited_comment_has_one_entry(self):
        ticket = self._ticket()
        self._comment(ticket, "only version")
        history = self.rpc.getCommentHistory(self._req(), ticket.id, 1)
        self.assertEqual(1, len(history))
        self.assertEqual("only version", history[0][3])

    def test_history_of_missing_comment_is_empty(self):
        ticket = self._ticket()
        self.assertEqual(
            [], self.rpc.getCommentHistory(self._req(), ticket.id, 99)
        )


class PermissionRefusalTestCase(unittest.TestCase):
    """A caller without the permission is refused by four of the five
    in-method checks (#297); the fifth, getChangeAt's TICKET_VIEW, is
    covered by ``test_ticket_view_is_required`` in test_get_change_at.py.

    The methods register with permission ``None``, so ``req.perm(...)``
    inside each one is the only enforcement. ``default_data`` grants
    ``anonymous`` TICKET_VIEW and ``authenticated`` TICKET_MODIFY (a
    meta-permission implying TICKET_APPEND); both are revoked so a user
    "lacks" a permission for real, and each test asserts that first.
    """

    def setUp(self):
        self.env = EnvironmentStub(
            default_data=True, enable=["trac.*", "tracrpc_comment.*"]
        )
        # Trac 1.6's real default (trac/perm.py:340) is "DefaultWikiPolicy,
        # DefaultTicketPolicy, DefaultPermissionPolicy, LegacyAttachment
        # Policy"; EnvironmentStub (trac/test.py:378) overrides it and drops
        # DefaultTicketPolicy, which would hide the author grant of
        # TICKET_EDIT_COMMENT that a production Trac applies.
        self.env.config.set(
            "trac",
            "permission_policies",
            "DefaultTicketPolicy, DefaultPermissionPolicy",
        )
        self.perms = PermissionSystem(self.env)
        self.perms.revoke_permission("anonymous", "TICKET_VIEW")
        self.perms.revoke_permission("authenticated", "TICKET_MODIFY")
        self.rpc = TicketCommentRPC(self.env)

    def tearDown(self):
        self.env.reset_db()

    # helpers

    def _grant(self, user, *actions):
        for action in actions:
            self.perms.grant_permission(user, action)

    def _req(self, authname):
        return MockRequest(self.env, authname=authname)

    def _ticket_with_comment(self, author, text="original"):
        ticket = Ticket(self.env)
        ticket["summary"] = "a ticket"
        ticket["status"] = "new"
        ticket.insert()
        ticket.save_changes(author, text)
        return ticket

    def _body(self, ticket_id, cnum=1):
        change = Ticket(self.env, ticket_id).get_change(cnum)
        return change["fields"]["comment"]["new"]

    def _lacks(self, user, resource, *actions):
        """Assert ``user`` lacks each action on ``resource``: not granted
        directly and not granted by any policy. Pass the resource the code
        under test checks (the comment resource for editComment)."""
        perm = self._req(user).perm(resource)
        for action in actions:
            self.assertNotIn(
                action, self.perms.get_user_permissions(user), action
            )
            self.assertFalse(perm.has_permission(action), action)

    # editComment

    def test_edit_refused_for_a_non_author_without_edit_comment(self):
        self._grant("bob", "TICKET_VIEW", "TICKET_APPEND")
        ticket = self._ticket_with_comment("alice")
        self._lacks(
            "bob", _comment_resource(ticket, 1), "TICKET_EDIT_COMMENT"
        )

        with self.assertRaises(PermissionError):
            self.rpc.editComment(
                self._req("bob"), ticket.id, 1, "hijack"
            )

        self.assertEqual("original", self._body(ticket.id))

    def test_edit_allowed_for_the_author_holding_ticket_append(self):
        self._grant("alice", "TICKET_VIEW", "TICKET_APPEND")
        ticket = self._ticket_with_comment("alice")
        # Not a blanket grant (absent on the ticket); only the author grant
        # of DefaultTicketPolicy on the comment resource gives it.
        self._lacks("alice", ticket.resource, "TICKET_EDIT_COMMENT")
        self.assertTrue(
            self._req("alice")
            .perm(_comment_resource(ticket, 1))
            .has_permission("TICKET_EDIT_COMMENT")
        )

        self.assertTrue(
            self.rpc.editComment(
                self._req("alice"), ticket.id, 1, "fixed"
            )
        )

        self.assertEqual("fixed", self._body(ticket.id))

    def test_edit_refused_for_the_author_without_ticket_append(self):
        self._grant("carol", "TICKET_VIEW")
        ticket = self._ticket_with_comment("carol")
        self._lacks("carol", ticket.resource, "TICKET_APPEND")
        self._lacks(
            "carol", _comment_resource(ticket, 1), "TICKET_EDIT_COMMENT"
        )

        with self.assertRaises(PermissionError):
            self.rpc.editComment(
                self._req("carol"), ticket.id, 1, "mine"
            )

        self.assertEqual("original", self._body(ticket.id))

    def test_edit_refused_for_an_anonymous_author_holding_ticket_append(
        self,
    ):
        """DefaultTicketPolicy's author grant excludes ``anonymous``."""
        self._grant("anonymous", "TICKET_VIEW", "TICKET_APPEND")
        ticket = self._ticket_with_comment("anonymous")
        self._lacks(
            "anonymous",
            _comment_resource(ticket, 1),
            "TICKET_EDIT_COMMENT",
        )

        with self.assertRaises(PermissionError):
            self.rpc.editComment(
                self._req("anonymous"), ticket.id, 1, "mine"
            )

        self.assertEqual("original", self._body(ticket.id))

    # deleteComment

    def test_delete_refused_without_ticket_admin(self):
        self._grant(
            "mod",
            "TICKET_VIEW",
            "TICKET_APPEND",
            "TICKET_MODIFY",
            "TICKET_EDIT_COMMENT",
            "TICKET_EDIT_CC",
            "TICKET_EDIT_DESCRIPTION",
        )
        ticket = self._ticket_with_comment("mod")
        self._lacks("mod", ticket.resource, "TICKET_ADMIN")

        with self.assertRaises(PermissionError):
            self.rpc.deleteComment(self._req("mod"), ticket.id, 1)

        self.assertEqual("original", self._body(ticket.id))

    # replyToComment

    def test_reply_refused_without_ticket_append(self):
        self._grant("viewer", "TICKET_VIEW")
        ticket = self._ticket_with_comment("alice")
        self._lacks("viewer", ticket.resource, "TICKET_APPEND")

        with self.assertRaises(PermissionError):
            self.rpc.replyToComment(
                self._req("viewer"), ticket.id, 1, "an answer"
            )

        self.assertIsNone(Ticket(self.env, ticket.id).get_change(2))
        self.assertIsNone(Ticket(self.env, ticket.id).get_change("1.2"))

    # getCommentHistory

    def test_history_refused_without_ticket_view(self):
        ticket = self._ticket_with_comment("alice")
        self._lacks("nobody", ticket.resource, "TICKET_VIEW")

        with self.assertRaises(PermissionError):
            self.rpc.getCommentHistory(
                self._req("nobody"), ticket.id, 1
            )

    # Existence oracle (#281): TICKET_VIEW is checked before the ticket or
    # comment is loaded, so a caller who cannot view learns nothing.

    def _calls(self):
        """Each cnum-taking method as a callable of (req, id, cnum)."""
        rpc = self.rpc
        return {
            "editComment": lambda r, i, c: rpc.editComment(
                r, i, c, "x"
            ),
            "deleteComment": lambda r, i, c: rpc.deleteComment(r, i, c),
            "getCommentHistory": lambda r, i, c: rpc.getCommentHistory(
                r, i, c
            ),
            "replyToComment": lambda r, i, c: rpc.replyToComment(
                r, i, c, "x"
            ),
        }

    def _assert_permission_error(self, call, *args):
        # ResourceNotFound and "Comment N not found" are not
        # PermissionErrors, so this fails on the existence answers.
        with self.assertRaises(PermissionError):
            call(*args)

    def test_nonexistent_ticket_is_a_permission_error_for_a_non_viewer(
        self,
    ):
        self._lacks("nobody", Resource("ticket", 9999), "TICKET_VIEW")
        for name, call in self._calls().items():
            with self.subTest(method=name):
                self._assert_permission_error(
                    call, self._req("nobody"), 9999, 1
                )
        with self.subTest(method="getChangeAt"):
            self._assert_permission_error(
                self.rpc.getChangeAt, self._req("nobody"), 9999, "12345"
            )

    def test_nonexistent_comment_is_a_permission_error_for_a_non_viewer(
        self,
    ):
        ticket = self._ticket_with_comment("alice")
        self._lacks("nobody", ticket.resource, "TICKET_VIEW")
        for name, call in self._calls().items():
            with self.subTest(method=name):
                self._assert_permission_error(
                    call, self._req("nobody"), ticket.id, 99
                )

    def test_viewer_still_learns_a_ticket_does_not_exist(self):
        self._grant("viewer", "TICKET_VIEW")
        with self.assertRaises(ResourceNotFound):
            self.rpc.getCommentHistory(self._req("viewer"), 9999, 1)


class DenyTicketView(Component):
    """Test policy: refuse TICKET_VIEW on the one ticket in ``denied``."""

    implements(IPermissionPolicy)

    denied = None

    def check_permission(self, action, username, resource, perm):
        if (
            action == "TICKET_VIEW"
            and resource is not None
            and resource.realm == "ticket"
            and resource.id == self.denied
        ):
            return False
        return None


class CanonicalTicketIdTestCase(unittest.TestCase):
    """The id checked for TICKET_VIEW is the id Trac loads (#281): ``"05"``
    loads ticket 5, so it must be checked as ``ticket:5``."""

    def setUp(self):
        self.env = EnvironmentStub(
            default_data=True,
            enable=["trac.*", "tracrpc_comment.*", DenyTicketView],
        )
        self.env.config.set(
            "trac",
            "permission_policies",
            "DenyTicketView, DefaultTicketPolicy, DefaultPermissionPolicy",
        )
        perms = PermissionSystem(self.env)
        perms.revoke_permission("anonymous", "TICKET_VIEW")
        perms.revoke_permission("authenticated", "TICKET_MODIFY")
        for action in ("TICKET_VIEW", "TICKET_APPEND", "TICKET_ADMIN"):
            perms.grant_permission("bob", action)
        self.rpc = TicketCommentRPC(self.env)
        ticket = Ticket(self.env)
        ticket["summary"] = "a ticket"
        ticket["status"] = "new"
        ticket.insert()
        ticket.save_changes("alice", "original")
        self.ticket = ticket
        DenyTicketView(self.env).denied = ticket.id

    def tearDown(self):
        DenyTicketView.denied = None
        self.env.reset_db()

    def test_non_canonical_id_is_checked_as_the_ticket_it_loads(self):
        req = MockRequest(self.env, authname="bob")
        # Sanity: the policy refuses the canonical id.
        self.assertFalse(
            req.perm(self.ticket.resource).has_permission("TICKET_VIEW")
        )
        rpc = self.rpc
        calls = {
            "getCommentHistory": lambda i: rpc.getCommentHistory(
                req, i, 1
            ),
            "getChangeAt": lambda i: rpc.getChangeAt(req, i, "12345"),
            "editComment": lambda i: rpc.editComment(req, i, 1, "x"),
            "deleteComment": lambda i: rpc.deleteComment(req, i, 1),
            "replyToComment": lambda i: rpc.replyToComment(
                req, i, 1, "x"
            ),
        }
        for raw in ("0%d" % self.ticket.id, " %d" % self.ticket.id):
            for name, call in calls.items():
                with self.subTest(method=name, id=raw):
                    with self.assertRaises(PermissionError):
                        call(raw)


if __name__ == "__main__":
    unittest.main()

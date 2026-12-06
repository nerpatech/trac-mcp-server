# -*- coding: utf-8 -*-
"""Tests for TimelineRPC against a real Trac environment."""

import unittest
from datetime import datetime, timedelta

# Imported for its side effect: EnvironmentStub only sees components that have
# already been imported, and TimelineModule is what registers TIMELINE_VIEW.
import trac.timeline.web_ui  # noqa: F401
from trac.core import Component, TracError, implements
from trac.perm import PermissionSystem
from trac.test import EnvironmentStub, MockRequest
from trac.timeline.api import ITimelineEventProvider
from trac.util.datefmt import utc
from tracrpc_comment.timeline import (
    MAX_EVENTS_CAP,
    WINDOW_FAULT_CODE,
    TimelineRPC,
    TimelineWindowTooWide,
)

WHEN = datetime(2026, 9, 17, 12, 0, 0, tzinfo=utc)


class FakeProvider(Component):
    """Emits 4-tuple events and renders markup, like a real provider."""

    implements(ITimelineEventProvider)

    def get_timeline_filters(self, req):
        yield ("fake", "Fake events")

    def get_timeline_events(self, req, start, stop, filters):
        if "fake" not in (filters or []):
            return
        for offset in range(3):
            yield (
                "fake",
                WHEN + timedelta(minutes=offset),
                "alice",
                {"n": offset},
            )

    def render_timeline_event(self, context, field, event):
        n = event[3]["n"]
        if field == "url":
            return "/fake/%d" % n
        if field == "title":
            return "<b>Fake %d</b> happened" % n
        return "body &lt; %d" % n


class DelegatingProvider(Component):
    """Emits 5-tuple events naming another component as the renderer.

    AttachmentModule does exactly this. A consumer that ignores the fifth
    member renders the event against the wrong component.
    """

    implements(ITimelineEventProvider)

    def get_timeline_filters(self, req):
        yield ("delegated", "Delegated events")

    def get_timeline_events(self, req, start, stop, filters):
        if "delegated" not in (filters or []):
            return
        yield (
            "delegated",
            WHEN + timedelta(hours=1),
            "bob",
            {"n": 99},
            RealRenderer(self.env),
        )

    def render_timeline_event(self, context, field, event):
        return "WRONG RENDERER"


class RealRenderer(Component):
    """Not an event provider -- only ever reached via the 5th tuple member."""

    def render_timeline_event(self, context, field, event):
        if field == "url":
            return "/delegated/99"
        if field == "title":
            return "Delegated title"
        return "Delegated body"


class BrokenProvider(Component):
    implements(ITimelineEventProvider)

    def get_timeline_filters(self, req):
        yield ("broken", "Broken events")

    def get_timeline_events(self, req, start, stop, filters):
        raise RuntimeError("this provider is broken")

    def render_timeline_event(self, context, field, event):
        raise RuntimeError("this provider is broken")


class ManyProvider(Component):
    """Emits 50 events and counts every render call, to prove that only the
    events that are kept get rendered. Opt-in: only for its own filter."""

    implements(ITimelineEventProvider)

    render_calls = 0
    event_calls = 0
    filter_calls = 0
    fail_ns = ()

    def get_timeline_filters(self, req):
        ManyProvider.filter_calls += 1
        yield ("many", "Many events")

    def get_timeline_events(self, req, start, stop, filters):
        ManyProvider.event_calls += 1
        if "many" not in (filters or []):
            return
        for n in range(50):
            yield (
                "many",
                WHEN + timedelta(minutes=n),
                "carol",
                {"n": n},
            )

    def render_timeline_event(self, context, field, event):
        ManyProvider.render_calls += 1
        if event[3]["n"] in ManyProvider.fail_ns:
            raise RuntimeError("cannot render this one")
        return "many %d %s" % (event[3]["n"], field)


class MidIterationFailureProvider(Component):
    """A generator that yields one event, then raises."""

    implements(ITimelineEventProvider)

    def get_timeline_filters(self, req):
        yield ("midfail", "Fails mid-iteration")

    def get_timeline_events(self, req, start, stop, filters):
        if "midfail" not in (filters or []):
            return
        yield ("midfail", WHEN, "dave", {"n": 0})
        raise RuntimeError("dies after the first event")

    def render_timeline_event(self, context, field, event):
        return "midfail"


class MalformedEventsProvider(Component):
    """Yields malformed events between two good ones."""

    implements(ITimelineEventProvider)

    def get_timeline_filters(self, req):
        yield ("malformed", "Malformed events")

    def get_timeline_events(self, req, start, stop, filters):
        if "malformed" not in (filters or []):
            return
        yield ("malformed", WHEN, "erin", {"n": 1})
        yield ("short",)
        yield None
        yield {"kind": "dict"}
        yield ("naive", datetime(2024, 1, 1), "erin", {"n": 2})
        yield ("nodate", None, "erin", {"n": 3})
        yield ("strdate", "2024-01-01", "erin", {"n": 4})
        yield ("six", WHEN, "erin", {"n": 5}, None, None)
        yield (
            "malformed",
            WHEN - timedelta(minutes=1),
            "erin",
            {"n": 6},
        )

    def render_timeline_event(self, context, field, event):
        return "malformed %s" % field


class TimelineRPCTestCase(unittest.TestCase):
    def setUp(self):
        self.env = EnvironmentStub(
            default_data=True,
            # Derived, not hardcoded: pytest imports this module as
            # `test_timeline`, unittest as `__main__`, and a wrong pattern
            # silently yields zero providers and zero events -- which reads
            # exactly like a working call that found nothing.
            enable=["trac.*", "tracrpc_comment.*", "%s.*" % __name__],
        )
        PermissionSystem(self.env).grant_permission(
            "reader", "TIMELINE_VIEW"
        )
        self.rpc = TimelineRPC(self.env)
        self.start = WHEN - timedelta(days=1)
        self.stop = WHEN + timedelta(days=1)
        ManyProvider.render_calls = 0
        ManyProvider.event_calls = 0
        ManyProvider.filter_calls = 0
        ManyProvider.fail_ns = ()

    def tearDown(self):
        self.env.reset_db()

    def _req(self):
        return MockRequest(self.env, authname="reader")

    def _events(self, **kw):
        return self.rpc.getEvents(
            self._req(), self.start, self.stop, **kw
        )

    def test_filters_include_the_registered_providers(self):
        names = [name for name, _label in self.getFilters()]
        self.assertIn("fake", names)
        self.assertIn("delegated", names)

    def getFilters(self):
        return self.rpc.getFilters(self._req())

    def test_events_are_rendered_to_plain_text(self):
        events = self._events(filters=["fake"])
        self.assertEqual(3, len(events))
        titles = sorted(e["title"] for e in events)
        self.assertEqual(
            ["Fake 0 happened", "Fake 1 happened", "Fake 2 happened"],
            titles,
        )
        # Markup stripped, entities decoded -- not raw HTML.
        self.assertTrue(
            all(e["description"].startswith("body <") for e in events)
        )
        self.assertTrue(all("<b>" not in e["title"] for e in events))

    def test_events_carry_kind_author_date_and_url(self):
        event = self._events(filters=["fake"])[0]
        self.assertEqual("fake", event["kind"])
        self.assertEqual("alice", event["author"])
        self.assertEqual("/fake/2", event["url"])
        self.assertEqual(WHEN + timedelta(minutes=2), event["date"])

    def test_events_are_newest_first(self):
        dates = [e["date"] for e in self._events(filters=["fake"])]
        self.assertEqual(sorted(dates, reverse=True), dates)

    def test_five_tuple_event_renders_via_the_named_provider(self):
        events = self._events(filters=["delegated"])
        self.assertEqual(1, len(events))
        self.assertEqual("Delegated title", events[0]["title"])
        self.assertEqual("/delegated/99", events[0]["url"])

    def test_a_broken_provider_is_skipped_not_fatal(self):
        events = self._events(filters=["fake", "broken"])
        self.assertEqual(3, len(events))

    def test_max_results_truncates_after_sorting(self):
        events = self._events(filters=["fake"], max_results=1)
        self.assertEqual(1, len(events))
        self.assertEqual("Fake 2 happened", events[0]["title"])

    def test_max_results_is_capped(self):
        events = self._events(filters=["fake"], max_results=10**9)
        self.assertLessEqual(len(events), MAX_EVENTS_CAP)

    def test_explicitly_empty_filters_select_nothing(self):
        """An empty list means "none", never "all".

        Widening it to everything would hand back a full timeline to a caller
        that asked for no sources at all.
        """
        self.assertEqual([], self._events(filters=[]))

    def test_omitted_filters_select_everything(self):
        events = self._events()
        kinds = {e["kind"] for e in events}
        self.assertIn("fake", kinds)
        self.assertIn("delegated", kinds)

    def test_raw_provider_data_is_not_returned(self):
        """`data` is provider-private and often not serializable."""
        for event in self._events(filters=["fake"]):
            self.assertNotIn("data", event)

    def _window(self, days, **kw):
        stop = WHEN
        return self.rpc.getEvents(
            self._req(), stop - timedelta(days=days), stop, **kw
        )

    def test_window_wider_than_the_cap_is_refused(self):
        self.env.config.set("timeline", "max_daysback", "90")
        with self.assertRaises(TimelineWindowTooWide) as cm:
            self._window(400, filters=["fake"])
        message = str(cm.exception)
        self.assertTrue(
            message.startswith(
                "[timeline-window-too-wide max_daysback=90] "
            ),
            message,
        )
        self.assertIn("400 days", message)
        self.assertIn("max_daysback + 1 days", message)

    def test_refusal_has_its_own_fault_code(self):
        with self.assertRaises(TimelineWindowTooWide) as cm:
            self._window(400, filters=["fake"])
        self.assertEqual(WINDOW_FAULT_CODE, cm.exception.code)
        self.assertNotIn(WINDOW_FAULT_CODE, (1, 403, 404, 409, -32601))
        self.assertIsInstance(cm.exception, TracError)

    def test_default_max_daysback_is_90(self):
        with self.assertRaises(TracError) as cm:
            self._window(92, filters=["fake"])
        self.assertIn("max_daysback=90]", str(cm.exception))

    def test_refusal_happens_before_any_provider_is_queried(self):
        with self.assertRaises(TracError):
            self._window(400, filters=["many"])
        self.assertEqual(0, ManyProvider.event_calls)
        self.assertEqual(0, ManyProvider.render_calls)

    def test_window_of_max_daysback_plus_one_days_is_accepted(self):
        # Trac's own /timeline shows daysback + 1 days.
        self.env.config.set("timeline", "max_daysback", "90")
        events = self._window(91, filters=["fake"])
        self.assertEqual(3, len(events))

    def test_a_microsecond_over_the_span_is_refused(self):
        self.env.config.set("timeline", "max_daysback", "90")
        stop = WHEN
        start = stop - timedelta(days=91, microseconds=1)
        with self.assertRaises(TimelineWindowTooWide) as cm:
            self.rpc.getEvents(self._req(), start, stop, ["fake"])
        # Rounded up, so a refused window never reads as the allowance.
        self.assertIn("92 days", str(cm.exception))

    def test_negative_max_daysback_is_unlimited(self):
        self.env.config.set("timeline", "max_daysback", "-1")
        events = self._window(365 * 5, filters=["fake"])
        self.assertEqual(3, len(events))

    def test_malformed_events_are_skipped_not_fatal(self):
        events = self._events(filters=["malformed"])
        self.assertEqual(
            ["malformed", "malformed"], [e["kind"] for e in events]
        )

    def test_malformed_events_mixed_with_other_providers(self):
        events = self._events(filters=["fake", "malformed"])
        self.assertEqual(5, len(events))
        self.assertEqual(
            2, len([e for e in events if e["kind"] == "malformed"])
        )

    def test_effective_filters_are_computed_once(self):
        self._events(filters=None)
        self.assertEqual(1, ManyProvider.filter_calls)

    def test_empty_filters_return_before_the_window_check(self):
        self.assertEqual([], self._window(400, filters=[]))

    def test_only_kept_events_are_rendered(self):
        events = self._events(filters=["many"], max_results=5)
        self.assertEqual(5, len(events))
        # 5 events x (title, description, url), not 50 x 3.
        self.assertEqual(15, ManyProvider.render_calls)
        self.assertEqual("many 49 title", events[0]["title"])

    def test_a_render_failure_is_backfilled_to_the_limit(self):
        ManyProvider.fail_ns = (49, 47)
        events = self._events(filters=["many"], max_results=5)
        self.assertEqual(5, len(events))
        self.assertEqual(
            ["many 48 title", "many 46 title", "many 45 title"],
            [e["title"] for e in events[:3]],
        )

    def test_a_provider_failing_mid_iteration_is_skipped(self):
        events = self._events(filters=["fake", "midfail"])
        self.assertEqual({"fake"}, {e["kind"] for e in events})
        self.assertEqual(3, len(events))


if __name__ == "__main__":
    unittest.main()

"""Live behavioural detection: idle / unexpected stop / speeding while the run is OPEN.

What is pinned here, and why each one is a real way to get it wrong:

* an idle stretch that is **still going on** is flagged (the tail segment);
* waiting inside the branch geofence is normal with an empty hand, and is flagged only
  as "dispatched but not leaving" when the courier holds Out-for-Delivery orders;
* a Medium at 20 minutes **escalates** to a High at 45 with its own dedupe key, so the
  second push is not swallowed by the "already flagged" check;
* the run-close pass files the **same key** for the same stop, so a stop the live pass
  already reported is not reported twice;
* the scheduled pass never raises and one bad run does not stop the rest.
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from jarz_courier.tests import _support

_support.install_stubs()

from jarz_courier.constants import ANOMALY_TYPE, SEVERITY  # noqa: E402
from jarz_courier.services import anomaly, geo_track  # noqa: E402

BRANCH = {"latitude": 30.0, "longitude": 31.0, "radius_m": 200.0}
#: ~1.1 km north of the branch — outside the fence, far from any customer pin.
FIELD_LAT = 30.01
RUN = {
    "name": "CRUN-1",
    "party_type": "Employee",
    "party": "HR-EMP-1",
    "branch": "Dokki",
    "status": "Open",
}


def parked(lat, minutes, *, start=1_000_000, every=60):
    """Fixes of a courier standing still for *minutes*, one per *every* seconds."""
    return [
        {"lat": lat, "lng": 31.0, "epoch": start + i * every, "accuracy": 5.0, "is_mocked": 0}
        for i in range(int(minutes * 60 / every) + 1)
    ]


class TestClassifyIdleSegments(unittest.TestCase):
    def segments(self, lat, minutes):
        return geo_track.idle_segments(
            parked(lat, minutes),
            min_seconds=anomaly.IDLE_MIN_SECONDS,
            radius_m=anomaly.IDLE_RADIUS_M,
        )

    def test_an_ongoing_tail_segment_is_seen(self) -> None:
        """The trail ENDS inside the stop: the courier is standing there right now."""
        segments = self.segments(FIELD_LAT, 25)
        self.assertEqual(1, len(segments))
        self.assertEqual(25 * 60, segments[0]["seconds"])

    def test_below_twenty_minutes_nothing_is_flagged(self) -> None:
        self.assertEqual([], self.segments(FIELD_LAT, 15))

    def test_far_from_every_customer_is_an_unexpected_stop(self) -> None:
        out = anomaly.classify_idle_segments(
            self.segments(FIELD_LAT, 25), customer_points=[(30.05, 31.0)]
        )
        self.assertEqual("unexpected_stop", out[0]["kind"])
        self.assertEqual(SEVERITY.MEDIUM, out[0]["severity"])

    def test_near_an_out_for_delivery_pin_it_is_only_an_idle(self) -> None:
        """Live, an OFD address is a legitimate stopping place."""
        out = anomaly.classify_idle_segments(
            self.segments(FIELD_LAT, 25), customer_points=[(FIELD_LAT + 0.0005, 31.0)]
        )
        self.assertEqual("idle", out[0]["kind"])

    def test_twenty_minutes_is_medium_and_forty_five_is_high(self) -> None:
        medium = anomaly.classify_idle_segments(self.segments(FIELD_LAT, 21), customer_points=[])
        high = anomaly.classify_idle_segments(self.segments(FIELD_LAT, 46), customer_points=[])
        self.assertEqual(SEVERITY.MEDIUM, medium[0]["severity"])
        self.assertEqual(SEVERITY.HIGH, high[0]["severity"])

    def test_the_same_stop_escalates_under_a_different_key(self) -> None:
        medium = anomaly.classify_idle_segments(self.segments(FIELD_LAT, 21), customer_points=[])[0]
        high = anomaly.classify_idle_segments(self.segments(FIELD_LAT, 46), customer_points=[])[0]
        self.assertEqual(medium["bucket"], high["bucket"], "same stop, same start minute")
        key_m = anomaly.idle_dedupe_key(medium["kind"], "CRUN-1", medium["bucket"], medium["severity"])
        key_h = anomaly.idle_dedupe_key(high["kind"], "CRUN-1", high["bucket"], high["severity"])
        self.assertNotEqual(key_m, key_h)

    def test_the_key_is_stable_across_ticks(self) -> None:
        """Five minutes later the segment is longer but starts in the same minute."""
        a = anomaly.classify_idle_segments(self.segments(FIELD_LAT, 21), customer_points=[])[0]
        b = anomaly.classify_idle_segments(self.segments(FIELD_LAT, 26), customer_points=[])[0]
        self.assertEqual(
            anomaly.idle_dedupe_key(a["kind"], "R", a["bucket"], a["severity"]),
            anomaly.idle_dedupe_key(b["kind"], "R", b["bucket"], b["severity"]),
        )

    def test_waiting_at_the_branch_with_nothing_to_deliver_is_normal(self) -> None:
        out = anomaly.classify_idle_segments(
            self.segments(30.0, 40), customer_points=[], fence=BRANCH, holding_orders=False
        )
        self.assertEqual([], out)

    def test_waiting_at_the_branch_while_holding_orders_is_flagged_as_an_idle(self) -> None:
        out = anomaly.classify_idle_segments(
            self.segments(30.0, 40), customer_points=[(30.05, 31.0)], fence=BRANCH, holding_orders=True
        )
        self.assertEqual(1, len(out))
        self.assertEqual("idle", out[0]["kind"], "the branch is where he should be: not an unexpected stop")
        self.assertTrue(out[0]["at_branch"])

    def test_no_shift_location_means_no_exclusion(self) -> None:
        out = anomaly.classify_idle_segments(
            self.segments(30.0, 40), customer_points=[], fence=None, holding_orders=False
        )
        self.assertEqual(1, len(out))

    def test_a_fence_without_coordinates_does_not_crash_or_exclude(self) -> None:
        out = anomaly.classify_idle_segments(
            self.segments(30.0, 40),
            customer_points=[],
            fence={"latitude": None, "longitude": None, "radius_m": 200.0},
        )
        self.assertEqual(1, len(out))

    def test_outside_the_fence_it_is_still_flagged_with_no_orders(self) -> None:
        out = anomaly.classify_idle_segments(
            self.segments(FIELD_LAT, 40), customer_points=[], fence=BRANCH, holding_orders=False
        )
        self.assertEqual(1, len(out))


class LiveCase(unittest.TestCase):
    def setUp(self) -> None:
        self.flag = MagicMock(return_value={"created": True})
        self.ofd = MagicMock(return_value=[])
        self.fence = MagicMock(return_value=None)
        for p in (
            patch.object(anomaly, "flag", self.flag),
            patch.object(anomaly, "_out_for_delivery_stops", self.ofd),
            patch.object(anomaly, "_branch_fence", self.fence),
            patch.object(anomaly, "_delivered_stop_points", return_value=[]),
        ):
            p.start()
            self.addCleanup(p.stop)

    def keys(self):
        return [c.kwargs["dedupe_key"] for c in self.flag.call_args_list]


class TestLiveIdleDetection(LiveCase):
    def test_a_stop_in_progress_is_flagged_before_the_run_ends(self) -> None:
        found = anomaly._detect_idle_and_unexpected_stops(RUN, parked(FIELD_LAT, 25), live=True)
        self.assertEqual(1, len(found))
        self.assertEqual(SEVERITY.MEDIUM, self.flag.call_args.kwargs["severity"])

    def test_the_same_stop_at_45_minutes_files_a_new_high_finding(self) -> None:
        anomaly._detect_idle_and_unexpected_stops(RUN, parked(FIELD_LAT, 25), live=True)
        anomaly._detect_idle_and_unexpected_stops(RUN, parked(FIELD_LAT, 50), live=True)
        severities = [c.kwargs["severity"] for c in self.flag.call_args_list]
        self.assertEqual([SEVERITY.MEDIUM, SEVERITY.HIGH], severities)
        self.assertEqual(2, len(set(self.keys())))

    def test_live_and_close_use_the_same_key_for_the_same_stop(self) -> None:
        fixes = parked(FIELD_LAT, 25)
        anomaly._detect_idle_and_unexpected_stops(RUN, fixes, live=True)
        anomaly._detect_idle_and_unexpected_stops(RUN, fixes, live=False)
        self.assertEqual(self.keys()[0], self.keys()[1], "no duplicate of the same severity at close")

    def test_a_branch_wait_is_silent_without_orders(self) -> None:
        self.fence.return_value = BRANCH
        anomaly._detect_idle_and_unexpected_stops(RUN, parked(30.0, 40), live=True)
        self.flag.assert_not_called()

    def test_a_branch_wait_with_orders_is_labelled_dispatched_but_not_leaving(self) -> None:
        self.fence.return_value = BRANCH
        self.ofd.return_value = [{"address": {"latitude": 30.05, "longitude": 31.0}}]
        anomaly._detect_idle_and_unexpected_stops(RUN, parked(30.0, 40), live=True)
        kwargs = self.flag.call_args.kwargs
        self.assertEqual(ANOMALY_TYPE.IDLE, kwargs["anomaly_type"])
        self.assertIn("not leaving", kwargs["reason"])

    def test_live_counts_out_for_delivery_pins_as_customers(self) -> None:
        self.ofd.return_value = [{"address": {"latitude": FIELD_LAT + 0.0005, "longitude": 31.0}}]
        anomaly._detect_idle_and_unexpected_stops(RUN, parked(FIELD_LAT, 25), live=True)
        self.assertEqual(ANOMALY_TYPE.IDLE, self.flag.call_args.kwargs["anomaly_type"])

    def test_close_time_ignores_out_for_delivery_pins(self) -> None:
        self.ofd.return_value = [{"address": {"latitude": FIELD_LAT + 0.0005, "longitude": 31.0}}]
        with patch.object(anomaly, "_delivered_stop_points", return_value=[(30.05, 31.0)]):
            anomaly._detect_idle_and_unexpected_stops(RUN, parked(FIELD_LAT, 25), live=False)
        self.assertEqual(ANOMALY_TYPE.UNEXPECTED_STOP, self.flag.call_args.kwargs["anomaly_type"])

    def test_nothing_is_queried_when_there_is_no_segment(self) -> None:
        anomaly._detect_idle_and_unexpected_stops(RUN, parked(FIELD_LAT, 5), live=True)
        self.ofd.assert_not_called()
        self.fence.assert_not_called()


class TestLiveSpeeding(LiveCase):
    def fast(self, kmh):
        step = kmh / 3.6 * 5 / 111_000.0  # degrees of latitude per 5 s
        return [
            {"lat": 30.0 + i * step, "lng": 31.0, "epoch": 1_000_000 + i * 5, "accuracy": 5.0, "speed": kmh / 3.6}
            for i in range(6)
        ]

    def test_a_low_reading_does_not_shadow_a_later_high_one(self) -> None:
        anomaly._detect_speeding(RUN, self.fast(85))
        anomaly._detect_speeding(RUN, self.fast(112))
        severities = [c.kwargs["severity"] for c in self.flag.call_args_list]
        self.assertEqual([SEVERITY.LOW, SEVERITY.HIGH], severities)
        self.assertEqual(2, len(set(self.keys())))


class TestDetectLiveBehaviour(LiveCase):
    def test_it_judges_every_recently_active_run(self) -> None:
        runs = [dict(RUN, name="CRUN-1"), dict(RUN, name="CRUN-2", party="HR-EMP-2")]
        with patch.object(anomaly, "open_live_runs", return_value=runs), patch.object(
            anomaly, "_live_fixes", return_value=parked(FIELD_LAT, 25)
        ):
            summary = anomaly.detect_live_behaviour()
        self.assertEqual(2, summary["examined"])
        self.assertEqual(2, summary["findings"])

    def test_one_failing_run_does_not_stop_the_others(self) -> None:
        runs = [dict(RUN, name="CRUN-1"), dict(RUN, name="CRUN-2")]
        loader = MagicMock(side_effect=[RuntimeError("boom"), parked(FIELD_LAT, 25)])
        with patch.object(anomaly, "open_live_runs", return_value=runs), patch.object(
            anomaly, "_live_fixes", loader
        ):
            summary = anomaly.detect_live_behaviour()
        self.assertEqual(1, summary["failed"])
        self.assertEqual(1, summary["findings"])

    def test_a_run_with_no_trail_is_skipped(self) -> None:
        with patch.object(anomaly, "open_live_runs", return_value=[RUN]), patch.object(
            anomaly, "_live_fixes", return_value=[]
        ):
            summary = anomaly.detect_live_behaviour()
        self.assertEqual(0, summary["findings"])

    def test_the_run_query_is_bounded_and_limited_to_recent_pings(self) -> None:
        get_all = MagicMock(return_value=[])
        with patch.object(anomaly.frappe, "get_all", get_all):
            anomaly.open_live_runs(window_minutes=30)
        kwargs = get_all.call_args.kwargs
        self.assertEqual("Open", kwargs["filters"]["status"])
        self.assertEqual(">=", kwargs["filters"]["last_ping_on"][0])
        self.assertGreater(kwargs["limit"], 0)

    def test_a_failed_run_query_yields_no_runs_rather_than_raising(self) -> None:
        with patch.object(anomaly.frappe, "get_all", side_effect=RuntimeError("db down")):
            self.assertEqual([], anomaly.open_live_runs())


class TestLiveFixSource(unittest.TestCase):
    def test_the_durable_table_is_preferred(self) -> None:
        rows = parked(FIELD_LAT, 3)
        with patch.object(anomaly.track_points, "load_run_fixes", return_value=rows), patch.object(
            anomaly.location_cache, "read_trail", MagicMock()
        ) as trail:
            self.assertEqual(rows, anomaly._live_fixes(RUN))
        trail.assert_not_called()

    def test_redis_is_the_fallback_and_drops_mocked_fixes(self) -> None:
        trail = parked(FIELD_LAT, 3) + [{"lat": 1, "lng": 1, "epoch": 5, "is_mocked": 1}]
        with patch.object(anomaly.track_points, "load_run_fixes", return_value=[]), patch.object(
            anomaly.location_cache, "read_trail", return_value=trail
        ):
            fixes = anomaly._live_fixes(RUN)
        self.assertTrue(all(not f.get("is_mocked") for f in fixes))
        self.assertEqual(len(trail) - 1, len(fixes))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

"""Route history read side: ``get_route`` and ``get_courier_day_summary``.

The measurements are pure and tested directly (distance, moving / stationary time,
stop classification, order counting). The endpoints are tested for what an endpoint
owes (contract §8): permission first, branch scope never widened, a 403 that stays a
403.
"""

from __future__ import annotations

import datetime
import unittest
from unittest.mock import MagicMock, patch

from jarz_courier.tests import _support

_support.install_stubs()

import frappe  # noqa: E402

from jarz_courier.api import tracking as api  # noqa: E402
from jarz_courier.services import route_read  # noqa: E402
from jarz_courier.tests._support import COURIER_ROLES, SUPERVISOR_ROLES  # noqa: E402

BRANCH = {"latitude": 30.0, "longitude": 31.0, "radius_m": 200.0}
EPOCH0 = 1_800_000_000


def f(lat, i, lng=31.0, every=10, **extra):
    base = {"lat": lat, "lng": lng, "epoch": EPOCH0 + i * every, "accuracy": 5.0, "speed": None, "is_mocked": 0}
    base.update(extra)
    return base


def iso_of(epoch):
    return f"T{int(epoch)}"


class TestSummariseTrack(unittest.TestCase):
    def test_moving_and_stationary_seconds_are_split_by_speed(self) -> None:
        # 10 s hops: 5 hops of ~55 m (5.5 m/s, moving) then 5 hops parked.
        moving = [f(30.0 + i * 0.0005, i) for i in range(6)]
        parked = [f(30.0025, 6 + i) for i in range(5)]
        out = route_read.summarise_track(moving + parked)
        self.assertEqual(50, out["moving_seconds"])
        self.assertEqual(50, out["stationary_seconds"])
        self.assertGreater(out["distance_m"], 200)

    def test_a_long_silence_is_a_gap_not_stationary_time(self) -> None:
        out = route_read.summarise_track([f(30.0, 0), f(30.0, 0, every=1) | {"epoch": EPOCH0 + 3600}])
        self.assertEqual(3600, out["gap_seconds"])
        self.assertEqual(0, out["stationary_seconds"])

    def test_a_teleport_counts_as_neither(self) -> None:
        out = route_read.summarise_track([f(30.0, 0), f(31.0, 1)])
        self.assertEqual(0, out["moving_seconds"] + out["stationary_seconds"])

    def test_first_and_last_and_empty(self) -> None:
        out = route_read.summarise_track([f(30.0, 0), f(30.0, 3)])
        self.assertEqual(EPOCH0, out["first_epoch"])
        self.assertEqual(EPOCH0 + 30, out["last_epoch"])
        empty = route_read.summarise_track([])
        self.assertIsNone(empty["first_epoch"])
        self.assertEqual(0.0, empty["distance_m"])

    def test_distance_ignores_gps_jitter(self) -> None:
        jitter = [f(30.0 + (0.00002 if i % 2 else 0.0), i) for i in range(30)]
        self.assertLess(route_read.summarise_track(jitter)["distance_m"], 5)


class TestStops(unittest.TestCase):
    def stops(self, fixes, *, fence=None, pins=()):
        return route_read.build_stops(fixes, fence=fence, order_pins=list(pins), epoch_to_iso=iso_of)

    def test_a_three_minute_stop_is_listed(self) -> None:
        fixes = [f(30.01, i) for i in range(19)]  # 180 s
        out = self.stops(fixes)
        self.assertEqual(1, len(out))
        self.assertEqual(3.0, out[0]["minutes"])
        self.assertEqual("other", out[0]["kind"])

    def test_a_two_minute_pause_is_not(self) -> None:
        self.assertEqual([], self.stops([f(30.01, i) for i in range(12)]))

    def test_the_trail_ending_inside_a_stop_marks_it_ongoing(self) -> None:
        self.assertTrue(self.stops([f(30.01, i) for i in range(30)])[0]["ongoing"])

    def test_a_finished_stop_is_not_ongoing(self) -> None:
        fixes = [f(30.01, i) for i in range(30)] + [f(30.02, 30 + i) for i in range(2)]
        stops = self.stops(fixes)
        self.assertFalse(stops[0]["ongoing"])

    def test_inside_the_branch_geofence_it_is_a_branch_stop(self) -> None:
        out = self.stops([f(30.0005, i) for i in range(30)], fence=BRANCH)
        self.assertEqual("branch", out[0]["kind"])

    def test_near_an_order_pin_it_is_that_customer(self) -> None:
        pins = [{"invoice": "SINV-1", "lat": 30.0102, "lng": 31.0}]
        out = self.stops([f(30.01, i) for i in range(30)], pins=pins)
        self.assertEqual("customer", out[0]["kind"])
        self.assertEqual("SINV-1", out[0]["invoice"])

    def test_the_nearest_pin_wins(self) -> None:
        pins = [
            {"invoice": "FAR", "lat": 30.0112, "lng": 31.0},
            {"invoice": "NEAR", "lat": 30.0101, "lng": 31.0},
        ]
        out = self.stops([f(30.01, i) for i in range(30)], pins=pins)
        self.assertEqual("NEAR", out[0]["invoice"])

    def test_the_branch_beats_a_customer_pin_next_to_it(self) -> None:
        pins = [{"invoice": "SINV-1", "lat": 30.0003, "lng": 31.0}]
        out = self.stops([f(30.0, i) for i in range(30)], fence=BRANCH, pins=pins)
        self.assertEqual("branch", out[0]["kind"])

    def test_beyond_150m_from_a_pin_it_is_other(self) -> None:
        pins = [{"invoice": "SINV-1", "lat": 30.0125, "lng": 31.0}]  # ~280 m
        self.assertEqual("other", self.stops([f(30.01, i) for i in range(30)], pins=pins)[0]["kind"])

    def test_unpinned_orders_and_no_fence_do_not_crash(self) -> None:
        pins = [{"invoice": "SINV-1", "lat": None, "lng": None}]
        out = self.stops([f(30.01, i) for i in range(30)], fence={"latitude": None, "longitude": None, "radius_m": 1}, pins=pins)
        self.assertEqual("other", out[0]["kind"])


class TestCountOrders(unittest.TestCase):
    DAY = "2026-12-04"

    def test_delivered_failed_and_out_are_counted_for_the_day(self) -> None:
        rows = [
            {"custom_sales_invoice_state": "Delivered", "custom_delivered_at": "2026-12-04 11:00:00"},
            {"custom_sales_invoice_state": "Delivered", "custom_delivered_at": "2026-12-03 11:00:00"},
            {
                "custom_sales_invoice_state": "Out for Delivery",
                "custom_delivery_failure_reason": "No answer",
                "custom_leg_ended_at": "2026-12-04 12:00:00",
                "posting_date": "2026-12-04",
            },
            {"custom_sales_invoice_state": "Out for Delivery", "posting_date": "2026-12-04"},
        ]
        self.assertEqual(
            {"delivered": 1, "failed": 1, "out": 1}, route_read.count_orders(rows, day=self.DAY)
        )

    def test_an_invoice_in_the_window_by_posting_date_only(self) -> None:
        start = datetime.datetime(2026, 12, 4)
        end = start + datetime.timedelta(days=1)
        self.assertTrue(route_read.invoice_in_window({"posting_date": "2026-12-04"}, start, end))
        self.assertFalse(route_read.invoice_in_window({"posting_date": "2026-12-05"}, start, end))

    def test_an_order_delivered_after_midnight_belongs_to_the_next_day_too(self) -> None:
        start = datetime.datetime(2026, 12, 5)
        end = start + datetime.timedelta(days=1)
        row = {"posting_date": "2026-12-04", "custom_delivered_at": "2026-12-05 00:20:00"}
        self.assertTrue(route_read.invoice_in_window(row, start, end))


class TestOrderTimeFilters(unittest.TestCase):
    def test_optional_fields_are_only_used_when_the_site_has_them(self) -> None:
        start = datetime.datetime(2026, 12, 4)
        end = start + datetime.timedelta(days=1)
        bare = route_read.invoice_time_filters(["posting_date"], start, end)
        full = route_read.invoice_time_filters(["custom_delivered_at"], start, end)
        self.assertEqual(1, len(bare))
        self.assertEqual("custom_delivered_at", full[1][0])


class TestGetRouteEndpoint(unittest.TestCase):
    def as_roles(self, roles):
        return patch.object(api.frappe, "get_roles", return_value=roles)

    def scope(self, profiles):
        return patch.object(api.pos_bridge, "get_user_pos_profiles", return_value=profiles)

    def test_a_courier_is_refused_before_anything_is_read(self) -> None:
        with self.as_roles(COURIER_ROLES), patch.object(api.route_read, "build_route") as build:
            with self.assertRaises(frappe.PermissionError):
                api.get_route(party_type="Employee", party="HR-EMP-1")
        build.assert_not_called()

    def test_summary_is_manager_only_too(self) -> None:
        with self.as_roles(COURIER_ROLES), self.assertRaises(frappe.PermissionError):
            api.get_courier_day_summary()

    def test_a_courier_needs_a_party_or_a_run(self) -> None:
        with self.as_roles(SUPERVISOR_ROLES), self.scope(["Dokki"]):
            with self.assertRaises(frappe.ValidationError):
                api.get_route()

    def test_data_only_in_another_branch_is_a_403_not_an_empty_route(self) -> None:
        with self.as_roles(SUPERVISOR_ROLES), self.scope(["Dokki"]), patch.object(
            api.route_read, "courier_branches_in_window", return_value=["Zamalek"]
        ), patch.object(api.route_read, "build_route") as build:
            with self.assertRaises(frappe.PermissionError):
                api.get_route(party_type="Employee", party="HR-EMP-1", date="2026-12-04")
        build.assert_not_called()

    def test_only_the_callers_branches_are_passed_down(self) -> None:
        with self.as_roles(SUPERVISOR_ROLES), self.scope(["Dokki"]), patch.object(
            api.route_read, "courier_branches_in_window", return_value=["Dokki", "Zamalek"]
        ), patch.object(api.route_read, "build_route", return_value={"points": []}) as build:
            result = api.get_route(party_type="Employee", party="HR-EMP-1", date="2026-12-04")
        self.assertTrue(result["success"])
        self.assertEqual(["Dokki"], build.call_args.kwargs["branches"])

    def test_a_manager_with_no_branches_gets_an_empty_scope_not_everything(self) -> None:
        with self.as_roles(SUPERVISOR_ROLES), self.scope([]), patch.object(
            api.route_read, "courier_branches_in_window", return_value=[]
        ), patch.object(api.route_read, "build_route", return_value={}) as build:
            api.get_route(party_type="Employee", party="HR-EMP-1", date="2026-12-04")
        self.assertEqual([], build.call_args.kwargs["branches"])

    def test_a_run_in_another_branch_is_refused(self) -> None:
        row = {
            "name": "CRUN-1",
            "party_type": "Employee",
            "party": "HR-EMP-1",
            "branch": "Zamalek",
            "window": (datetime.datetime(2026, 12, 4), datetime.datetime(2026, 12, 5)),
        }
        with self.as_roles(SUPERVISOR_ROLES), self.scope(["Dokki"]), patch.object(
            api.route_read, "load_run_window", return_value=row
        ):
            with self.assertRaises(frappe.PermissionError):
                api.get_route(run="CRUN-1")

    def test_a_run_route_uses_the_runs_own_window_and_branch(self) -> None:
        start, end = datetime.datetime(2026, 12, 4, 9), datetime.datetime(2026, 12, 4, 17)
        row = {"name": "CRUN-1", "party_type": "Employee", "party": "HR-EMP-1", "branch": "Dokki", "window": (start, end)}
        with self.as_roles(SUPERVISOR_ROLES), self.scope(["Dokki"]), patch.object(
            api.route_read, "load_run_window", return_value=row
        ), patch.object(api.route_read, "build_route", return_value={"points": []}) as build:
            api.get_route(run="CRUN-1")
        kwargs = build.call_args.kwargs
        self.assertEqual((start, end), (kwargs["start"], kwargs["end"]))
        self.assertEqual(["Dokki"], kwargs["branches"])
        self.assertEqual("CRUN-1", kwargs["run"])

    def test_an_unexpected_failure_is_an_error_envelope_not_a_500(self) -> None:
        with self.as_roles(SUPERVISOR_ROLES), self.scope(["Dokki"]), patch.object(
            api.route_read, "courier_branches_in_window", return_value=[]
        ), patch.object(api.route_read, "build_route", side_effect=RuntimeError("boom")):
            result = api.get_route(party_type="Employee", party="HR-EMP-1")
        self.assertFalse(result["success"])

    def test_the_summary_is_scoped_like_the_live_map(self) -> None:
        with self.as_roles(SUPERVISOR_ROLES), self.scope(["Dokki"]):
            with self.assertRaises(frappe.PermissionError):
                api.get_courier_day_summary(branch="Zamalek")

    def test_the_summary_passes_the_callers_branches(self) -> None:
        with self.as_roles(SUPERVISOR_ROLES), self.scope(["Dokki", "Zamalek"]), patch.object(
            api.route_read, "build_day_summary", return_value={"couriers": []}
        ) as build:
            api.get_courier_day_summary(date="2026-12-04")
        self.assertEqual(["Dokki", "Zamalek"], build.call_args.kwargs["branches"])

    def test_both_endpoints_are_whitelisted(self) -> None:
        self.assertTrue(getattr(api.get_route, "whitelisted", True))
        self.assertTrue(getattr(api.get_courier_day_summary, "whitelisted", True))


class TestBuildRoute(unittest.TestCase):
    """Wires the pieces together against mocked reads."""

    def setUp(self) -> None:
        fixes = [f(30.01, i) for i in range(30)]
        invoice = {
            "name": "SINV-1",
            "customer": "C",
            "customer_name": "Cust",
            "custom_sales_invoice_state": "Delivered",
            "shipping_address_name": "ADDR-1",
            "posting_date": "2026-12-04",
        }
        patches = {
            "load_fixes": patch.object(route_read.track_points, "load_fixes", return_value=fixes),
            "invoices": patch.object(route_read, "load_courier_invoices", return_value=[invoice]),
            "pins": patch.object(route_read, "order_pins", return_value={"SINV-1": {"lat": 30.0102, "lng": 31.0}}),
            "stages": patch.object(route_read, "order_stages", return_value={"delivered": "2026-12-04 11:00:00"}),
            "fence": patch.object(route_read, "_fence", return_value=None),
            "events": patch.object(route_read, "_stop_event_rows", return_value=[{"event": "Arrived"}]),
            "anoms": patch.object(route_read, "_anomaly_rows", return_value=[{"anomaly_type": "Excessive Idle"}]),
        }
        self.m = {}
        for name, p in patches.items():
            self.m[name] = p.start()
            self.addCleanup(p.stop)

    def build(self, **kw):
        return route_read.build_route(
            party_type="Employee",
            party="HR-EMP-1",
            start=datetime.datetime(2026, 12, 4),
            end=datetime.datetime(2026, 12, 5),
            branches=["Dokki"],
            **kw,
        )

    def test_the_payload_has_every_section(self) -> None:
        out = self.build()
        self.assertEqual(30, len(out["points"]))
        self.assertEqual({"t", "lat", "lng", "acc", "speed", "mocked"}, set(out["points"][0]))
        self.assertEqual("customer", out["stops"][0]["kind"])
        self.assertEqual("SINV-1", out["stops"][0]["invoice"])
        self.assertEqual("Arrived", out["events"][0]["event"])
        self.assertEqual("Excessive Idle", out["anomalies"][0]["anomaly_type"])
        order = out["orders"][0]
        self.assertEqual("SINV-1", order["invoice"])
        self.assertEqual(30.0102, order["lat"])
        self.assertIn("delivered", order["stages"])
        self.assertEqual(
            {"distance_m", "point_count", "first", "last", "moving_seconds", "stationary_seconds", "gap_seconds"},
            set(out["totals"]),
        )

    def test_the_points_query_is_branch_scoped_and_excludes_mocked(self) -> None:
        self.build()
        kwargs = self.m["load_fixes"].call_args.kwargs
        self.assertIn(["branch", "in", ["Dokki"]], kwargs["filters"])
        self.assertFalse(kwargs["include_mocked"])

    def test_a_run_route_also_filters_by_run(self) -> None:
        self.build(run="CRUN-1")
        self.assertIn(["run", "=", "CRUN-1"], self.m["load_fixes"].call_args.kwargs["filters"])

    def test_points_are_capped(self) -> None:
        many = [f(30.0 + i * 1e-6, i, every=1) for i in range(route_read.QUERY_LIMITS.ROUTE_POINTS + 500)]
        self.m["load_fixes"].return_value = many
        out = self.build()
        self.assertEqual(route_read.QUERY_LIMITS.ROUTE_POINTS, len(out["points"]))
        self.assertTrue(out["points_truncated"])


class TestDaySummary(unittest.TestCase):
    def test_no_branches_means_no_couriers_and_no_queries(self) -> None:
        with patch.object(route_read.frappe, "get_all", side_effect=AssertionError("queried")):
            out = route_read.build_day_summary(day="2026-12-04", branches=[])
        self.assertEqual([], out["couriers"])

    def test_one_courier_row_combines_gps_orders_and_anomalies(self) -> None:
        def get_all(doctype, **kwargs):
            if doctype == "Courier Track Point":
                return [{"party_type": "Employee", "party": "HR-EMP-1", "branch": "Dokki"}]
            if doctype == "Sales Invoice":
                return [
                    {
                        "name": "S1",
                        "custom_courier_party_type": "Employee",
                        "custom_courier_party": "HR-EMP-1",
                        "custom_kanban_profile": "Dokki",
                        "custom_sales_invoice_state": "Delivered",
                        "custom_delivered_at": "2026-12-04 11:00:00",
                        "posting_date": "2026-12-04",
                    }
                ]
            if doctype == "Courier Anomaly":
                return [
                    {"party_type": "Employee", "party": "HR-EMP-1", "anomaly_type": "Speeding"},
                    {"party_type": "Employee", "party": "HR-EMP-1", "anomaly_type": "Speeding"},
                    {"party_type": "Employee", "party": "HR-EMP-1", "anomaly_type": "Excessive Idle"},
                ]
            if doctype == "Employee":
                return [{"name": "HR-EMP-1", "employee_name": "Said"}]
            return []

        fixes = [f(30.0 + i * 0.0005, i) for i in range(6)]
        with patch.object(route_read.frappe, "get_all", side_effect=get_all), patch.object(
            route_read.frappe, "get_meta", side_effect=RuntimeError("no meta")
        ), patch.object(route_read.track_points, "load_fixes", return_value=fixes), patch(
            "jarz_courier.services.tracking._epoch_to_site_datetime_string", return_value="2026-12-04 09:00:00"
        ):
            out = route_read.build_day_summary(day="2026-12-04", branches=["Dokki"])

        row = out["couriers"][0]
        self.assertEqual("Said", row["courier_name"])
        self.assertEqual(1, row["orders"]["delivered"])
        self.assertEqual({"Speeding": 2, "Excessive Idle": 1}, row["anomalies"])
        self.assertGreater(row["distance_m"], 100)
        self.assertEqual(round(50 / 60.0, 1), row["moving_minutes"])
        self.assertEqual("2026-12-04T09:00:00", row["first_ping"])

    def test_a_courier_with_orders_but_no_gps_still_appears(self) -> None:
        def get_all(doctype, **kwargs):
            if doctype == "Sales Invoice":
                return [
                    {
                        "name": "S1",
                        "custom_courier_party_type": "Employee",
                        "custom_courier_party": "HR-EMP-2",
                        "custom_kanban_profile": "Dokki",
                        "custom_sales_invoice_state": "Out for Delivery",
                        "posting_date": "2026-12-04",
                    }
                ]
            return []

        with patch.object(route_read.frappe, "get_all", side_effect=get_all), patch.object(
            route_read.frappe, "get_meta", side_effect=RuntimeError("no meta")
        ), patch.object(route_read.track_points, "load_fixes", return_value=[]):
            out = route_read.build_day_summary(day="2026-12-04", branches=["Dokki"])
        row = out["couriers"][0]
        self.assertEqual(1, row["orders"]["out"])
        self.assertIsNone(row["first_ping"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

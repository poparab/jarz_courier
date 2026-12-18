"""Route embedding: the run sheet and the live board read jarz_pos's courier route.

What these pin:

* **Additive and ordered.** With a route every stop gains ``route_position`` /
  ``eta`` / ``eta_minutes`` / ``late_by_s`` and the list comes back in route order,
  unroutable stops after it in their old order. Without one the list is untouched.
* **Routing can never break the screen.** A bridge that raises (jarz_pos one deploy
  behind), returns nothing, or returns a malformed block yields ``route: None`` and
  today's behaviour; one failure is logged per window, not per poll.
* **Only the courier's own run asks for a route.** ``get_run`` stays plain for its
  other callers (anomaly / tamper / assignment watches), and the live board attaches
  the same four fields per order plus ``route_summary``.
"""

from __future__ import annotations

import unittest
from typing import ClassVar
from unittest.mock import patch

from jarz_courier.tests import _support

_support.install_stubs()

from jarz_courier.api import run
from jarz_courier.services import live_board, pos_bridge, route_embed, run_sheet

ROUTE = {
    "engine": "osrm",
    "origin": {"source": "live_fix", "latitude": 30.0, "longitude": 31.0, "fix_age_sec": 12},
    "computed_at": "2026-12-12T19:05:00",
    "dwell_s": 240,
    "total_distance_m": 18300.0,
    "total_duration_s": 2520.0,
    "finish_at": "2026-12-12T19:47:00",
    "current_order_duration_s": 3100.0,
    "saving_s": 580.0,
    "stops": [
        {
            "invoice": "B",
            "position": 1,
            "leg_distance_m": 5200.0,
            "leg_duration_s": 780.0,
            "eta": "2026-12-12T19:18:00",
            "eta_minutes": 13,
            "slot_end": "2026-12-12T20:00:00",
            "late_by_s": 0,
        },
        {
            "invoice": "A",
            "position": 2,
            "leg_distance_m": 3100.0,
            "leg_duration_s": 600.0,
            "eta": "2026-12-12T19:32:00",
            "eta_minutes": 27,
            "slot_end": "2026-12-12T19:30:00",
            "late_by_s": 120,
        },
    ],
    "unroutable": ["C"],
}


def _stops(*names):
    return [{"invoice": n, "customer_name": n.lower()} for n in names]


class TestAnnotateStops(unittest.TestCase):
    def test_stops_come_back_in_route_order_with_the_four_fields(self) -> None:
        out = route_embed.annotate_stops(_stops("A", "B"), ROUTE)

        self.assertEqual(["B", "A"], [s["invoice"] for s in out])
        self.assertEqual([1, 2], [s["route_position"] for s in out])
        self.assertEqual(["2026-12-12T19:18:00", "2026-12-12T19:32:00"], [s["eta"] for s in out])
        self.assertEqual([13, 27], [s["eta_minutes"] for s in out])
        self.assertEqual([0, 120], [s["late_by_s"] for s in out])
        self.assertEqual("b", out[0]["customer_name"], "the existing stop fields survive")

    def test_unroutable_stops_follow_the_route_in_their_old_order(self) -> None:
        out = route_embed.annotate_stops(_stops("C", "A", "D", "B"), ROUTE)

        self.assertEqual(["B", "A", "C", "D"], [s["invoice"] for s in out])
        for stop in out[2:]:
            self.assertIsNone(stop["route_position"])
            self.assertIsNone(stop["eta"])
            self.assertIsNone(stop["eta_minutes"])
            self.assertEqual(0, stop["late_by_s"])

    def test_without_a_route_the_order_is_untouched_and_the_fields_are_null(self) -> None:
        out = route_embed.annotate_stops(_stops("C", "A", "B"), None)

        self.assertEqual(["C", "A", "B"], [s["invoice"] for s in out])
        self.assertTrue(all(s["route_position"] is None and s["eta"] is None for s in out))
        self.assertTrue(all(s["late_by_s"] == 0 for s in out))

    def test_a_route_with_no_stops_changes_nothing_but_the_fields(self) -> None:
        out = route_embed.annotate_stops(_stops("C", "A"), dict(ROUTE, stops=[]))
        self.assertEqual(["C", "A"], [s["invoice"] for s in out])

    def test_it_does_not_mutate_its_input(self) -> None:
        stops = _stops("A", "B")
        route_embed.annotate_stops(stops, ROUTE)
        self.assertNotIn("route_position", stops[0])


class TestOrdersAndSummary(unittest.TestCase):
    def test_orders_keep_their_order_and_gain_the_fields(self) -> None:
        out = route_embed.annotate_orders(_stops("A", "B", "Z"), ROUTE)

        self.assertEqual(["A", "B", "Z"], [o["invoice"] for o in out])
        self.assertEqual([2, 1, None], [o["route_position"] for o in out])
        self.assertEqual([120, 0, 0], [o["late_by_s"] for o in out])

    def test_summary_is_the_four_contracted_keys(self) -> None:
        self.assertEqual(
            {
                "total_duration_s": 2520.0,
                "finish_at": "2026-12-12T19:47:00",
                "engine": "osrm",
                "saving_s": 580.0,
            },
            route_embed.summary(ROUTE),
        )
        self.assertIsNone(route_embed.summary(None))


class TestFetchRoute(unittest.TestCase):
    def test_it_asks_the_bridge_for_this_courier_and_branch(self) -> None:
        with patch.object(pos_bridge, "get_courier_route", return_value=ROUTE) as bridge:
            route = route_embed.fetch_route("Employee", "HR-EMP-1", ["Dokki"])

        self.assertEqual(ROUTE, route)
        bridge.assert_called_once_with("Employee", "HR-EMP-1", ["Dokki"])

    def test_a_server_one_deploy_behind_is_no_route_not_an_error(self) -> None:
        with patch.object(
            pos_bridge, "get_courier_route", side_effect=pos_bridge.PosBridgeUnavailable("old")
        ), patch.object(route_embed.frappe, "log_error"):
            self.assertIsNone(route_embed.fetch_route("Employee", "HR-EMP-1", ["Dokki"]))

    def test_the_popup_the_bridge_queued_is_cleared(self) -> None:
        with patch.object(
            pos_bridge, "get_courier_route", side_effect=RuntimeError("boom")
        ), patch.object(route_embed.frappe, "log_error"), patch.object(
            route_embed.frappe, "clear_messages", create=True
        ) as clear:
            route_embed.fetch_route("Employee", "HR-EMP-1", ["Dokki"])
        clear.assert_called_once()

    def test_none_and_malformed_blocks_are_no_route(self) -> None:
        for answer in (None, "nope", {}, {"stops": "x"}, []):
            with patch.object(pos_bridge, "get_courier_route", return_value=answer):
                self.assertIsNone(route_embed.fetch_route("Employee", "HR-EMP-1", ["Dokki"]), answer)

    def test_failures_are_logged_once_per_window(self) -> None:
        store: dict = {}

        class Cache:
            def get_value(self, key):
                return store.get(key)

            def set_value(self, key, value, expires_in_sec=None):
                store[key] = value

        with patch.object(
            pos_bridge, "get_courier_route", side_effect=RuntimeError("boom")
        ), patch.object(route_embed.frappe, "cache", create=True, return_value=Cache()), patch.object(
            route_embed.frappe, "log_error"
        ) as log_error:
            route_embed.fetch_route("Employee", "HR-EMP-1", ["Dokki"])
            route_embed.fetch_route("Employee", "HR-EMP-1", ["Dokki"])
        self.assertEqual(1, log_error.call_count)

    def test_a_logging_failure_does_not_escape(self) -> None:
        with patch.object(
            pos_bridge, "get_courier_route", side_effect=RuntimeError("boom")
        ), patch.object(route_embed.frappe, "log_error", side_effect=RuntimeError("log broke")):
            self.assertIsNone(route_embed.fetch_route("Employee", "HR-EMP-1", ["Dokki"]))


class TestRunSheetEmbedding(unittest.TestCase):
    ROWS: ClassVar[list] = [{"name": "A"}, {"name": "B"}, {"name": "C"}]

    def get_run(self, route, **kwargs):
        params = dict(party_type="Employee", party="HR-EMP-1", branches=["Dokki"], with_route=True)
        params.update(kwargs)
        with patch.object(run_sheet, "available_invoice_fields", return_value=["name"]), patch.object(
            run_sheet.frappe, "get_all", return_value=[dict(r) for r in self.ROWS]
        ), patch.object(run_sheet, "_load_addresses", return_value={}), patch.object(
            route_embed, "fetch_route", return_value=route
        ) as fetch:
            return run_sheet.get_run(**params), fetch

    def test_the_run_is_returned_in_route_order_with_the_route_block(self) -> None:
        result, fetch = self.get_run(ROUTE)

        self.assertEqual(["B", "A", "C"], [s["invoice"] for s in result["stops"]])
        self.assertEqual(ROUTE, result["route"])
        self.assertEqual([1, 2, None], [s["route_position"] for s in result["stops"]])
        fetch.assert_called_once_with("Employee", "HR-EMP-1", ["Dokki"])
        self.assertEqual(3, result["totals"]["stops"])

    def test_a_failed_planner_leaves_todays_order_and_a_null_route(self) -> None:
        result, _ = self.get_run(None)

        self.assertEqual(["A", "B", "C"], [s["invoice"] for s in result["stops"]])
        self.assertIsNone(result["route"])
        self.assertIsNone(result["stops"][0]["route_position"])
        self.assertEqual(0, result["stops"][0]["late_by_s"])

    def test_without_with_route_nothing_changes_and_no_planner_call(self) -> None:
        result, fetch = self.get_run(ROUTE, with_route=False)

        self.assertEqual(["A", "B", "C"], [s["invoice"] for s in result["stops"]])
        self.assertNotIn("route", result)
        self.assertNotIn("route_position", result["stops"][0])
        fetch.assert_not_called()

    def test_only_the_out_for_delivery_run_is_routed(self) -> None:
        result, fetch = self.get_run(ROUTE, state="Delivered")

        fetch.assert_not_called()
        self.assertIsNone(result["route"])
        self.assertEqual(["A", "B", "C"], [s["invoice"] for s in result["stops"]])

    def test_an_empty_scope_has_a_null_route_and_asks_for_nothing(self) -> None:
        with patch.object(route_embed, "fetch_route") as fetch:
            result = run_sheet.get_run(party_type="Employee", party="HR-EMP-1", branches=[], with_route=True)
        fetch.assert_not_called()
        self.assertEqual([], result["stops"])
        self.assertIsNone(result["route"])

    def test_an_empty_run_does_not_call_the_planner(self) -> None:
        with patch.object(run_sheet, "available_invoice_fields", return_value=["name"]), patch.object(
            run_sheet.frappe, "get_all", return_value=[]
        ), patch.object(run_sheet, "_load_addresses", return_value={}), patch.object(
            route_embed, "fetch_route"
        ) as fetch:
            result = run_sheet.get_run(
                party_type="Employee", party="HR-EMP-1", branches=["Dokki"], with_route=True
            )
        fetch.assert_not_called()
        self.assertIsNone(result["route"])


class TestApiAndBoard(unittest.TestCase):
    def test_get_my_run_asks_for_the_route(self) -> None:
        with patch.object(run.frappe, "get_roles", return_value=list(_support.COURIER_ROLES)), patch.object(
            run.courier_onboarding, "resolve_active_branch", return_value=dict(_support.COURIER_IDENTITY)
        ), patch.object(
            run.run_sheet,
            "get_run",
            return_value={"stops": [], "totals": {}, "branches": ["Dokki"], "route": ROUTE},
        ) as get_run:
            result = run.get_my_run()

        self.assertTrue(get_run.call_args.kwargs["with_route"])
        self.assertEqual(ROUTE, result["route"])
        self.assertTrue(result["success"])

    def build(self, route, orders):
        data = {
            "on_duty": {("Employee", "HR-EMP-1"): None},
            "orders": {("Employee", "HR-EMP-1"): orders},
            "pins": {},
            "today": {},
            "recent": {},
        }
        with patch.object(live_board, "_fence", return_value=None), patch.object(
            route_embed, "fetch_route", return_value=route
        ) as fetch:
            row = live_board.build_courier(
                None,
                ("Employee", "HR-EMP-1"),
                "Dokki",
                data,
                now_epoch=1_800_000_000.0,
                epoch_to_str=lambda e: None,
            )
        return row, fetch

    def test_the_live_board_gets_the_fields_per_order_and_a_summary(self) -> None:
        row, fetch = self.build(ROUTE, _stops("A", "B"))

        fetch.assert_called_once_with("Employee", "HR-EMP-1", ["Dokki"])
        # Orders come back in route order (manager follow-up screen, 2026-12-18).
        self.assertEqual(["B", "A"], [o["invoice"] for o in row["orders"]])
        self.assertEqual([1, 2], [o["route_position"] for o in row["orders"]])
        self.assertEqual([13, 27], [o["eta_minutes"] for o in row["orders"]])
        self.assertEqual(
            {
                "total_duration_s": 2520.0,
                "finish_at": "2026-12-12T19:47:00",
                "engine": "osrm",
                "saving_s": 580.0,
                "origin_source": ROUTE["origin"]["source"],
                "manual_order": False,
                "to_collect": 0.0,
            },
            row["route_summary"],
        )

    def test_no_route_leaves_the_orders_as_they_were_and_the_summary_null(self) -> None:
        orders = _stops("A")
        row, _ = self.build(None, orders)

        self.assertEqual(orders, row["orders"])
        self.assertIsNone(row["route_summary"])

    def test_a_courier_with_nothing_in_hand_costs_no_planner_call(self) -> None:
        row, fetch = self.build(ROUTE, [])

        fetch.assert_not_called()
        self.assertEqual([], row["orders"])
        self.assertIsNone(row["route_summary"])


if __name__ == "__main__":
    unittest.main()

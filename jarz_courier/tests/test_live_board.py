"""Live board enrichment: status rules, batching, fail-open, additive shape."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from jarz_courier.tests import _support

_support.install_stubs()

from jarz_courier.services import live_board, tracking  # noqa: E402

KEY = ("Employee", "HR-EMP-1")
BRANCH = {"latitude": 30.0, "longitude": 31.0, "radius_m": 100.0}
NOW = 1_800_000_000.0
# ~0.001 deg lat is ~111 m
FAR = 30.01


def fix(lat, i, lng=31.0):
    return {"lat": lat, "lng": lng, "epoch": NOW - 600 + i * 10, "accuracy": 5.0, "speed": None}


def pos(lat, lng=31.0, age=10):
    return {"party_type": "Employee", "party": "HR-EMP-1", "lat": lat, "lng": lng, "epoch": NOW - age}


def status(position, fixes=(), fence=None, pins=()):
    return live_board.compute_status(
        position, list(fixes), fence=fence, pins=list(pins), now_epoch=NOW,
        epoch_to_str=lambda e: f"T{int(e)}", fallback_since="LASTPING",
    )


class TestComputeStatus(unittest.TestCase):
    def test_no_position_is_offline_with_run_ping_as_since(self) -> None:
        self.assertEqual(("offline", "LASTPING"), status(None))

    def test_stale_position_is_offline(self) -> None:
        self.assertEqual("offline", status(pos(FAR, age=6 * 60))[0])

    def test_inside_branch_geofence(self) -> None:
        fixes = [fix(30.0, i) for i in range(10)]
        out = status(pos(30.0), fixes, fence=BRANCH)
        self.assertEqual("at_branch", out[0])
        self.assertEqual(f"T{int(fixes[0]['epoch'])}", out[1])

    def test_near_order_pin_is_at_customer(self) -> None:
        pins = [{"invoice": "S1", "lat": FAR, "lng": 31.0}]
        self.assertEqual("at_customer", status(pos(FAR + 0.0005), [fix(FAR, 0)], pins=pins)[0])

    def test_branch_wins_over_customer(self) -> None:
        pins = [{"invoice": "S1", "lat": 30.0005, "lng": 31.0}]
        self.assertEqual("at_branch", status(pos(30.0), [], fence=BRANCH, pins=pins)[0])

    def test_stationary_three_minutes_is_stopped(self) -> None:
        fixes = [fix(FAR, i) for i in range(20)]  # 190 s in place
        out = status(pos(FAR), fixes)
        self.assertEqual("stopped", out[0])
        self.assertEqual(f"T{int(fixes[0]['epoch'])}", out[1])

    def test_short_pause_is_moving(self) -> None:
        fixes = [fix(FAR, i) for i in range(5)] + [fix(FAR + 0.01 * k, 5 + k) for k in range(1, 5)]
        self.assertEqual("moving", status(pos(FAR + 0.04), fixes)[0])

    def test_no_fixes_but_fresh_position_is_moving(self) -> None:
        self.assertEqual(("moving", None), status(pos(FAR)))


class TestBuildCourier(unittest.TestCase):
    def data(self, **over):
        base = {"on_duty": {KEY: "2026-12-04 14:05:40"}, "orders": {}, "pins": {}, "today": {}, "recent": {}}
        base.update(over)
        return base

    def build(self, position, data):
        with patch.object(live_board, "_fence", return_value=None):
            return live_board.build_courier(
                position, KEY, "Dokki", data, now_epoch=NOW, epoch_to_str=lambda e: f"T{int(e)}"
            )

    def test_duty_courier_without_position_is_offline_with_last_ping(self) -> None:
        row = self.build(None, self.data())
        self.assertEqual("offline", row["status"])
        self.assertTrue(row["on_duty"])
        self.assertEqual("2026-12-04 14:05:40", row["last_ping_on"])
        self.assertEqual([], row["orders"])
        self.assertEqual({"delivered": 0, "failed": 0, "distance_m": 0}, row["today"])

    def test_today_and_orders_are_attached(self) -> None:
        orders = [{"invoice": "S1"}]
        row = self.build(pos(FAR), self.data(orders={KEY: orders}, today={KEY: {"delivered": 7, "failed": 1, "distance_m": 18250}}))
        self.assertEqual(orders, row["orders"])
        self.assertEqual(7, row["today"]["delivered"])
        self.assertEqual(18250, row["today"]["distance_m"])

    def test_a_failing_status_does_not_drop_the_row(self) -> None:
        with patch.object(live_board, "compute_status", side_effect=RuntimeError("boom")), patch.object(
            live_board.frappe, "get_traceback", return_value="tb", create=True
        ):
            row = self.build(pos(FAR), self.data())
        self.assertEqual("offline", row["status"])
        self.assertEqual("HR-EMP-1", row["party"])


class TestGather(unittest.TestCase):
    def test_every_step_fails_open(self) -> None:
        err = RuntimeError("db down")
        with patch.object(live_board, "_open_couriers", side_effect=err), patch.object(
            live_board, "_ofd_orders", side_effect=err
        ), patch.object(live_board, "_today_counters", side_effect=err), patch.object(
            live_board, "_recent_fixes", side_effect=err
        ), patch.object(live_board.frappe, "log_error", create=True), patch.object(
            live_board.frappe, "get_traceback", return_value="tb", create=True
        ):
            data = live_board.gather("Dokki")
        self.assertEqual({}, data["on_duty"])
        self.assertEqual({}, data["orders"])
        self.assertEqual({}, data["today"])


class TestOfdOrders(unittest.TestCase):
    def test_orders_are_grouped_by_courier_with_pin_and_out_time(self) -> None:
        invoices = [
            {"name": "S1", "customer_name": "Ali", "custom_courier_party_type": "Employee",
             "custom_courier_party": "HR-EMP-1", "shipping_address_name": "A1",
             "custom_arrived_at": None, "custom_leg_started_at": "2026-12-04 13:50:00"},
            {"name": "S2", "customer_name": "Sara", "custom_courier_party_type": "Employee",
             "custom_courier_party": "HR-EMP-2", "shipping_address_name": "A2"},
        ]
        calls = []

        def get_all(doctype, **kw):
            calls.append(doctype)
            if doctype == "Sales Invoice":
                return invoices
            if doctype == "Invoice State Log":
                return [{"sales_invoice": "S1", "changed_at": "2026-12-04 13:40:00"}]
            return []

        pins = {"A1": {"address_line1": "5 Nile St", "city": "Giza", "latitude": 30.05, "longitude": 31.2}}
        with patch.object(live_board.frappe, "get_all", side_effect=get_all), patch.object(
            live_board.route_read, "invoice_fields", return_value=["name"]
        ), patch.object(live_board.run_sheet, "load_address_pins", return_value=pins):
            orders, pin_map = live_board._ofd_orders("Dokki")

        first = orders[KEY][0]
        self.assertEqual("S1", first["invoice"])
        self.assertEqual("5 Nile St, Giza", first["address"])
        self.assertEqual(30.05, first["lat"])
        self.assertEqual("2026-12-04 13:40:00", first["out_since"])
        self.assertEqual("2026-12-04 13:50:00", first["leg_started_at"])
        second = orders[("Employee", "HR-EMP-2")][0]
        self.assertIsNone(second["lat"])
        self.assertIsNone(second["out_since"])
        self.assertEqual([{"invoice": "S1", "lat": 30.05, "lng": 31.2}], pin_map[KEY])
        # One query per table, however many couriers.
        self.assertEqual(["Sales Invoice", "Invoice State Log", "Courier Transaction"], calls)

    def test_orders_carry_cash_slot_and_the_managers_sequence(self) -> None:
        import datetime as _dt

        invoices = [
            {"name": "S1", "customer_name": "Ali", "custom_courier_party_type": "Employee",
             "custom_courier_party": "HR-EMP-1", "grand_total": 600.0, "outstanding_amount": 0.0,
             "custom_payment_method": "Cash", "custom_delivery_date": "2026-12-18",
             "custom_delivery_time_from": _dt.timedelta(hours=18, minutes=30),
             "custom_delivery_duration": 5400, "custom_delivery_sequence": 2, "woo_order_id": 18001},
            {"name": "S2", "customer_name": "Sara", "custom_courier_party_type": "Employee",
             "custom_courier_party": "HR-EMP-1", "grand_total": 320.0, "outstanding_amount": 0.0,
             "custom_payment_method": "Instapay", "custom_delivery_date": None},
        ]

        def get_all(doctype, **kw):
            if doctype == "Sales Invoice":
                return invoices
            if doctype == "Courier Transaction":
                return [
                    {"party_type": "Employee", "party": "HR-EMP-1", "reference_invoice": "S1", "amount": 600.0},
                    {"party_type": "Employee", "party": "HR-EMP-1", "reference_invoice": "S2", "amount": 0.0},
                ]
            return []

        with patch.object(live_board.frappe, "get_all", side_effect=get_all), patch.object(
            live_board.ledger_read.frappe, "get_all", side_effect=get_all
        ), patch.object(live_board.route_read, "invoice_fields", return_value=["name"]), patch.object(
            live_board.run_sheet, "available_invoice_fields", return_value=["name"]
        ), patch.object(live_board.run_sheet, "load_address_pins", return_value={}):
            orders, _ = live_board._ofd_orders("Dokki")

        cash, paid = orders[KEY]
        self.assertEqual(600.0, cash["amount_to_collect"])
        self.assertEqual("18001", cash["display_id"])
        self.assertEqual("2026-12-18T18:30:00", cash["slot_start"])
        self.assertEqual("2026-12-18T20:00:00", cash["slot_end"])
        self.assertEqual(2, cash["delivery_sequence"])
        self.assertTrue(cash["manual"])
        self.assertEqual(0.0, paid["amount_to_collect"])
        self.assertEqual("Instapay", paid["payment_method"])
        self.assertIsNone(paid["slot_start"])
        self.assertFalse(paid["manual"])


class TestTodayCounters(unittest.TestCase):
    def test_second_call_is_served_from_cache(self) -> None:
        store = {}
        cache = MagicMock()
        cache.get_value.side_effect = lambda k, expires=True: store.get(k)
        cache.set_value.side_effect = lambda k, v, expires_in_sec=None: store.__setitem__(k, v)
        gets = []

        def get_all(doctype, **kw):
            gets.append(doctype)
            return []

        with patch.object(live_board.location_cache, "_cache", return_value=cache), patch.object(
            live_board.frappe, "get_all", side_effect=get_all
        ), patch.object(live_board.route_read, "invoice_fields", return_value=["name"]), patch.object(
            live_board.route_read, "invoice_time_filters", return_value=[]
        ):
            live_board._today_counters("Dokki")
            n = len(gets)
            live_board._today_counters("Dokki")
        self.assertEqual(2, n)
        self.assertEqual(n, len(gets))


class TestBranchPositions(unittest.TestCase):
    def test_duty_courier_without_redis_position_is_listed(self) -> None:
        data = {"on_duty": {KEY: "2026-12-04 14:05:40"}, "orders": {}, "pins": {}, "today": {}, "recent": {}}
        with patch.object(tracking.location_cache, "read_branch_positions", return_value=[]), patch.object(
            tracking.live_board, "gather", return_value=data
        ), patch.object(tracking.live_board, "_fence", return_value=None), patch.object(
            tracking.frappe, "get_all", return_value=[{"name": "HR-EMP-1", "employee_name": "Said"}]
        ):
            out = tracking.branch_positions("Dokki")
        self.assertEqual(1, out["count"])
        row = out["couriers"][0]
        self.assertIsNone(row["lat"])
        self.assertEqual("offline", row["status"])
        self.assertEqual("Said", row["courier_name"])
        self.assertEqual("HR-EMP-1", row["party"])

    def test_enrichment_failure_keeps_plain_positions(self) -> None:
        plain = [{"party_type": "Employee", "party": "HR-EMP-1", "lat": 30.0, "lng": 31.0}]
        with patch.object(tracking.location_cache, "read_branch_positions", return_value=plain), patch.object(
            tracking.live_board, "gather", side_effect=RuntimeError("x")
        ), patch.object(tracking.frappe, "log_error", create=True), patch.object(
            tracking.frappe, "get_traceback", return_value="tb", create=True
        ), patch.object(tracking.frappe, "get_all", return_value=[]):
            out = tracking.branch_positions("Dokki")
        self.assertEqual(1, out["count"])
        self.assertEqual(30.0, out["couriers"][0]["lat"])
        self.assertNotIn("status", out["couriers"][0])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

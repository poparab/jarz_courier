"""What the courier is told to collect at the door.

Found on staging 2026-12-18 with a realistic six-order run: every stop showed
0 to collect and the run total read 0, while the courier owed 600 + 840 + 120 on
the three cash orders. Out-for-Delivery moves a cash order's receivable onto the
courier (Payment Entry + Courier Transaction), so ``outstanding_amount`` is 0 by
the time the courier sees the order. The amount now comes from the courier's own
ledger row; the invoice balance is only a fallback, and only for cash orders.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from jarz_courier.tests import _support

_support.install_stubs()

from jarz_courier.services import duty_session, ledger_read, run_sheet  # noqa: E402


class TestOwedByInvoice(unittest.TestCase):
    def test_sums_the_courier_rows_per_invoice(self) -> None:
        rows = [
            {"reference_invoice": "INV-1", "amount": 600.0},
            {"reference_invoice": "INV-2", "amount": 0.0},
            {"reference_invoice": "INV-3", "amount": 840.0},
            {"reference_invoice": "INV-3", "amount": -140.0},  # a partial-return reversal
        ]
        with patch.object(ledger_read.frappe, "get_all", return_value=rows) as get_all:
            owed = ledger_read.owed_by_invoice("Employee", "HR-EMP-1", ["INV-1", "INV-2", "INV-3", "INV-4"])

        self.assertEqual({"INV-1": 600.0, "INV-2": 0.0, "INV-3": 700.0}, owed)
        self.assertNotIn("INV-4", owed)  # no row is not the same as "owes 0"
        filters = get_all.call_args.kwargs["filters"]
        self.assertEqual("Employee", filters["party_type"])
        self.assertEqual("HR-EMP-1", filters["party"])
        self.assertEqual(["in", [0, None]], filters["is_partner_order"])
        self.assertEqual(["in", ["INV-1", "INV-2", "INV-3", "INV-4"]], filters["reference_invoice"])
        self.assertNotIn("status", filters)  # a settled row is still cash at the door

    def test_nothing_to_look_up_does_not_query(self) -> None:
        with patch.object(ledger_read.frappe, "get_all") as get_all:
            self.assertEqual({}, ledger_read.owed_by_invoice("Employee", "HR-EMP-1", []))
            self.assertEqual({}, ledger_read.owed_by_invoice("", "", ["INV-1"]))
        get_all.assert_not_called()

    def test_a_failed_read_returns_none_so_callers_fall_back(self) -> None:
        with patch.object(ledger_read.frappe, "get_all", side_effect=RuntimeError("db")), patch.object(
            ledger_read.frappe, "log_error"
        ):
            self.assertIsNone(ledger_read.owed_by_invoice("Employee", "HR-EMP-1", ["INV-1"]))


class TestOwedByPartyAndInvoice(unittest.TestCase):
    def test_one_query_grouped_by_the_courier_on_each_row(self) -> None:
        rows = [
            {"party_type": "Employee", "party": "E1", "reference_invoice": "INV-1", "amount": 600.0},
            {"party_type": "Employee", "party": "E2", "reference_invoice": "INV-2", "amount": 120.0},
            {"party_type": "Employee", "party": "E2", "reference_invoice": "INV-2", "amount": -20.0},
        ]
        with patch.object(ledger_read.frappe, "get_all", return_value=rows) as get_all:
            owed = ledger_read.owed_by_party_and_invoice(["INV-1", "INV-2"])
        get_all.assert_called_once()
        self.assertEqual({("Employee", "E1"): {"INV-1": 600.0}, ("Employee", "E2"): {"INV-2": 100.0}}, owed)

    def test_failure_is_none_and_nothing_is_empty(self) -> None:
        with patch.object(ledger_read.frappe, "get_all", side_effect=RuntimeError("db")), patch.object(
            ledger_read.frappe, "log_error"
        ):
            self.assertIsNone(ledger_read.owed_by_party_and_invoice(["INV-1"]))
        self.assertEqual({}, ledger_read.owed_by_party_and_invoice([]))


class TestAmountToCollect(unittest.TestCase):
    def test_a_dispatched_cash_order_collects_the_ledger_amount_not_the_zero_balance(self) -> None:
        row = {"name": "INV-1", "outstanding_amount": 0.0, "custom_payment_method": "Cash"}
        self.assertEqual(600.0, ledger_read.amount_to_collect(row, {"INV-1": 600.0}))

    def test_a_prepaid_order_collects_nothing(self) -> None:
        row = {"name": "INV-2", "outstanding_amount": 0.0, "custom_payment_method": "Instapay"}
        self.assertEqual(0.0, ledger_read.amount_to_collect(row, {"INV-2": 0.0}))

    def test_without_a_row_a_cash_order_falls_back_to_its_balance(self) -> None:
        row = {"name": "INV-3", "outstanding_amount": 450.0, "custom_payment_method": "Cash"}
        self.assertEqual(450.0, ledger_read.amount_to_collect(row, {}))
        self.assertEqual(450.0, ledger_read.amount_to_collect(row, None))

    def test_a_blank_method_is_a_cash_order(self) -> None:
        row = {"name": "INV-3", "outstanding_amount": 450.0}
        self.assertEqual(450.0, ledger_read.amount_to_collect(row, {}))

    def test_an_unconfirmed_online_payment_is_not_the_couriers_to_collect(self) -> None:
        for method in ("Instapay", "Mobile Wallet", "Kashier Card", "Credit"):
            row = {"name": "INV-4", "outstanding_amount": 600.0, "custom_payment_method": method}
            self.assertEqual(0.0, ledger_read.amount_to_collect(row, {}), method)

    def test_a_net_negative_row_never_shows_a_negative_amount(self) -> None:
        row = {"name": "INV-5", "outstanding_amount": 0.0}
        self.assertEqual(0.0, ledger_read.amount_to_collect(row, {"INV-5": -40.0}))


class TestRunSheetUsesTheLedger(unittest.TestCase):
    def test_stops_and_total_carry_what_the_courier_owes(self) -> None:
        rows = [
            {"name": "INV-CASH", "grand_total": 840.0, "outstanding_amount": 0.0, "custom_payment_method": "Cash"},
            {"name": "INV-PAID", "grand_total": 320.0, "outstanding_amount": 0.0, "custom_payment_method": "Instapay"},
        ]
        with patch.object(
            run_sheet, "available_invoice_fields", return_value=["name", "grand_total", "outstanding_amount"]
        ), patch.object(run_sheet.frappe, "get_all", return_value=rows), patch.object(
            run_sheet.ledger_read, "owed_by_invoice", return_value={"INV-CASH": 840.0, "INV-PAID": 0.0}
        ) as owed:
            result = run_sheet.get_run(party_type="Employee", party="HR-EMP-1", branches=["Dokki"])

        owed.assert_called_once_with("Employee", "HR-EMP-1", ["INV-CASH", "INV-PAID"])
        by_invoice = {s["invoice"]: s["amount_to_collect"] for s in result["stops"]}
        self.assertEqual({"INV-CASH": 840.0, "INV-PAID": 0.0}, by_invoice)
        self.assertEqual(840.0, result["totals"]["to_collect"])

    def test_the_stop_screen_reads_the_assigned_couriers_row(self) -> None:
        row = {
            "name": "INV-CASH",
            "outstanding_amount": 0.0,
            "custom_payment_method": "Cash",
            "custom_courier_party_type": "Employee",
            "custom_courier_party": "HR-EMP-1",
        }
        with patch.object(run_sheet, "available_invoice_fields", return_value=list(row)), patch.object(
            run_sheet.frappe, "get_all", return_value=[row]
        ), patch.object(run_sheet.ledger_read, "owed_by_invoice", return_value={"INV-CASH": 600.0}) as owed, patch.object(
            run_sheet, "_item_summary", return_value=[]
        ), patch.object(run_sheet, "_invoice_notes", return_value=[]), patch.object(
            run_sheet, "_proofs", return_value=[]
        ), patch.object(run_sheet, "delivery_code_required", return_value=False):
            stop = run_sheet.get_stop(invoice_id="INV-CASH")

        owed.assert_called_once_with("Employee", "HR-EMP-1", ["INV-CASH"])
        self.assertEqual(600.0, stop["amount_to_collect"])


class TestDutySummaryUsesTheLedger(unittest.TestCase):
    def test_cash_collected_on_delivered_cash_orders_is_counted(self) -> None:
        delivered = [
            {"name": "INV-CASH", "grand_total": 600.0, "outstanding_amount": 0.0},
            {"name": "INV-PAID", "grand_total": 320.0, "outstanding_amount": 0.0},
        ]
        duty = {"name": "DUTY-1", "start_time": "2026-12-18 17:00:00", "end_time": "2026-12-18 23:00:00",
                "party_type": "Employee", "party": "HR-EMP-1", "opening_float": 100.0}
        with patch.object(duty_session, "_delivered_invoices", return_value=delivered), patch.object(
            duty_session, "_declared_deposits", return_value=[]
        ), patch.object(
            duty_session.ledger_read, "owed_by_invoice", return_value={"INV-CASH": 600.0, "INV-PAID": 0.0}
        ):
            summary = duty_session.summarize_duty(duty)

        self.assertEqual(600.0, summary["cod_collected"])
        self.assertEqual(320.0, summary["online_delivered"])
        self.assertEqual(700.0, summary["expected_cash"])

    def test_without_ledger_rows_the_old_balance_rule_still_applies(self) -> None:
        delivered = [{"name": "INV-OLD", "grand_total": 250.0, "outstanding_amount": 250.0}]
        duty = {"name": "DUTY-1", "start_time": "2026-12-18 17:00:00", "party_type": "Employee",
                "party": "HR-EMP-1"}
        with patch.object(duty_session, "_delivered_invoices", return_value=delivered), patch.object(
            duty_session, "_declared_deposits", return_value=[]
        ), patch.object(duty_session.ledger_read, "owed_by_invoice", return_value=None), patch.object(
            duty_session, "now_datetime", return_value="2026-12-18 23:00:00"
        ):
            summary = duty_session.summarize_duty(duty)

        self.assertEqual(250.0, summary["cod_collected"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

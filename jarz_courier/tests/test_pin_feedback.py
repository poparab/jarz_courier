"""courier-pin-feedback (2026-12-10): location-differs finding, failed-delivery photo,
manager approval of a courier's spot, and far-from-pin on pasted-link pins.

All pure mock: no site, no Redis. Every test patches the module under test.
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from jarz_courier.tests import _support

_support.install_stubs()

from jarz_courier.api import alerts, run  # noqa: E402
from jarz_courier.constants import ANOMALY_STATUS, ANOMALY_TYPE, PROOF_TYPES, SEVERITY  # noqa: E402
from jarz_courier.services import (  # noqa: E402
    anomaly,
    consensus_pin,
    failed_delivery,
    geo_track,
    location_report,
    proof_of_delivery,
    run_sheet,
)

INVOICE = "ACC-SINV-2026-00042"
NOW = 1_800_000_000.0
PIN = (30.0444, 31.2357)
#: ~2.2 km north of PIN.
FAR = (30.0644, 31.2357)

ROW = {
    "name": INVOICE,
    "custom_kanban_profile": "Dokki",
    "pos_profile": "Dokki",
    "custom_courier_party_type": "Employee",
    "custom_courier_party": "HR-EMP-00042",
}


class TestConstants(unittest.TestCase):
    def test_new_types_exist(self) -> None:
        self.assertEqual("Customer Location Differs", ANOMALY_TYPE.LOCATION_DIFFERS)
        self.assertIn(ANOMALY_TYPE.LOCATION_DIFFERS, ANOMALY_TYPE.ALL)
        self.assertEqual("Failed Attempt", PROOF_TYPES.FAILED_ATTEMPT)
        self.assertIn(PROOF_TYPES.FAILED_ATTEMPT, PROOF_TYPES.ALL)

    def test_doctype_json_options_match(self) -> None:
        import json
        import pathlib

        base = pathlib.Path(run.__file__).resolve().parent.parent / "doctype"
        anomaly_json = json.loads((base / "courier_anomaly" / "courier_anomaly.json").read_text("utf-8"))
        proof_json = json.loads((base / "delivery_proof" / "delivery_proof.json").read_text("utf-8"))
        fields = {f["fieldname"]: f for f in anomaly_json["fields"]}
        self.assertIn("Customer Location Differs", fields["anomaly_type"]["options"].split("\n"))
        self.assertEqual("Float", fields["accuracy_m"]["fieldtype"])
        proof_type = {f["fieldname"]: f for f in proof_json["fields"]}["proof_type"]
        self.assertIn("Failed Attempt", proof_type["options"].split("\n"))

    def test_failed_attempt_spellings_normalise(self) -> None:
        for spelling in ("Failed Attempt", "failed_attempt", "failed"):
            self.assertEqual("Failed Attempt", proof_of_delivery.normalize_proof_type(spelling))


# ---------------------------------------------------------------------------
# B2 - location_differs
# ---------------------------------------------------------------------------

class TestLocationReport(unittest.TestCase):
    def setUp(self) -> None:
        self.flag = MagicMock(return_value={"anomaly": "CANM-1", "created": True})
        self.server_fix = None
        self.geo = {"custom_latitude": PIN[0], "custom_longitude": PIN[1], "custom_geo_source": "pos_link"}
        for p in (
            patch.object(location_report.anomaly, "flag", self.flag),
            patch.object(location_report.location_cache, "read_position", side_effect=lambda b, p: self.server_fix),
            patch.object(location_report.pos_bridge, "get_address_geo", side_effect=lambda a: self.geo),
            patch.object(
                location_report.frappe.db,
                "get_value",
                return_value={"shipping_address_name": "ADDR-1", "customer_address": "ADDR-0"},
            ),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _file(self, **kw):
        args = dict(latitude=FAR[0], longitude=FAR[1], accuracy_m=12.0, is_mocked=False, now_epoch=NOW)
        args.update(kw)
        return location_report.file_report(INVOICE, ROW, **args)

    def test_a_valid_client_fix_is_filed_with_distance_and_pin_source(self) -> None:
        self.assertEqual("filed", self._file())
        kw = self.flag.call_args.kwargs
        self.assertEqual(ANOMALY_TYPE.LOCATION_DIFFERS, kw["anomaly_type"])
        self.assertEqual(SEVERITY.MEDIUM, kw["severity"])
        self.assertEqual("ADDR-1", kw["address"])
        self.assertEqual("m", kw["unit"])
        self.assertAlmostEqual(FAR[0], kw["latitude"])
        self.assertEqual(12.0, kw["accuracy_m"])
        self.assertEqual(f"location_differs::{INVOICE}", kw["dedupe_key"])
        self.assertGreater(kw["observed"], 2000)
        self.assertIn("pos_link", kw["reason"])
        self.assertEqual("Dokki", kw["branch"])

    def test_no_current_pin_means_observed_is_none(self) -> None:
        self.geo = {}
        self.assertEqual("filed", self._file())
        self.assertIsNone(self.flag.call_args.kwargs["observed"])

    def test_a_mocked_client_fix_falls_back_to_the_server_fix(self) -> None:
        self.server_fix = {"lat": PIN[0] + 0.01, "lng": PIN[1], "accuracy": 8.0, "epoch": NOW - 60}
        self.assertEqual("filed", self._file(is_mocked=True))
        self.assertAlmostEqual(PIN[0] + 0.01, self.flag.call_args.kwargs["latitude"])
        self.assertEqual(8.0, self.flag.call_args.kwargs["accuracy_m"])

    def test_a_vague_client_fix_falls_back_to_the_server_fix(self) -> None:
        self.server_fix = {"lat": 30.1, "lng": 31.3, "accuracy": 8.0, "epoch": NOW - 10}
        self.assertEqual("filed", self._file(accuracy_m=geo_track.MAX_ACCURACY_M + 1))
        self.assertAlmostEqual(30.1, self.flag.call_args.kwargs["latitude"])

    def test_an_unreported_client_accuracy_is_not_trusted(self) -> None:
        self.assertEqual("no_fix", self._file(accuracy_m=None))
        self.flag.assert_not_called()

    def test_no_usable_fix_files_nothing(self) -> None:
        self.assertEqual("no_fix", self._file(is_mocked=True))
        self.flag.assert_not_called()

    def test_a_stale_or_mocked_server_fix_is_refused(self) -> None:
        self.server_fix = {"lat": 30.1, "lng": 31.3, "epoch": NOW - 301}
        self.assertEqual("no_fix", self._file(latitude=None, longitude=None))
        self.server_fix = {"lat": 30.1, "lng": 31.3, "epoch": NOW - 5, "is_mocked": 1}
        self.assertEqual("no_fix", self._file(latitude=None, longitude=None))
        self.flag.assert_not_called()

    def test_a_replay_is_a_duplicate(self) -> None:
        self.flag.return_value = {"anomaly": "CANM-1", "created": False, "reason": "already flagged"}
        self.assertEqual("duplicate", self._file())

    def test_it_never_raises(self) -> None:
        self.flag.side_effect = RuntimeError("db down")
        with patch.object(location_report.frappe, "log_error"):
            self.assertEqual("error", self._file())


class TestMarkDeliveredLocationFlag(unittest.TestCase):
    def setUp(self) -> None:
        self.pos = MagicMock(return_value={"success": True})
        self.report = MagicMock(return_value="filed")
        for p in (
            patch.object(run.frappe, "get_roles", return_value=_support.COURIER_ROLES),
            patch.object(run, "_assert_stop_access", return_value=ROW),
            patch.object(run.action_gate, "is_enabled", return_value=False),
            patch.object(run.pos_bridge, "mark_invoice_delivered", self.pos),
            patch.object(run.location_report, "file_report", self.report),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_the_old_app_sees_no_new_key(self) -> None:
        result = run.mark_delivered(INVOICE)
        self.assertEqual({"success": True}, result)
        self.report.assert_not_called()

    def test_truthy_spellings_file_the_report(self) -> None:
        for value in ("1", "true", True):
            self.report.reset_mock()
            result = run.mark_delivered(INVOICE, latitude="30.1", longitude="31.2", accuracy_m="9",
                                        customer_location_differs=value)
            self.assertEqual("filed", result["location_report"])
            self.assertTrue(result["success"])
            self.assertEqual(9.0, self.report.call_args.kwargs["accuracy_m"])

    def test_false_spellings_do_not(self) -> None:
        for value in ("0", "false", False, None, ""):
            self.assertNotIn("location_report", run.mark_delivered(INVOICE, customer_location_differs=value))

    def test_a_failed_delivery_files_nothing(self) -> None:
        self.pos.return_value = {"success": False, "error": "x"}
        result = run.mark_delivered(INVOICE, customer_location_differs=True)
        self.assertNotIn("location_report", result)
        self.report.assert_not_called()

    def test_the_delivery_is_unchanged_whatever_the_report_says(self) -> None:
        self.report.return_value = "no_fix"
        result = run.mark_delivered(INVOICE, customer_location_differs="1")
        self.assertTrue(result["success"])
        self.assertEqual("no_fix", result["location_report"])


# ---------------------------------------------------------------------------
# B3 - settings block
# ---------------------------------------------------------------------------

class TestRunSettings(unittest.TestCase):
    def test_the_run_payload_carries_both_new_settings(self) -> None:
        with patch.object(run.frappe, "get_roles", return_value=_support.COURIER_ROLES), patch.object(
            run.courier_onboarding, "resolve_active_branch", return_value=dict(_support.COURIER_IDENTITY)
        ), patch.object(
            run.run_sheet, "get_run", return_value={"stops": [], "totals": {}, "branches": ["Dokki"]}
        ), patch.object(run.failed_delivery, "is_required", return_value=True):
            block = run.get_my_run()["action_gate"]
        self.assertEqual(150, block["far_from_pin_m"])
        self.assertIs(True, block["require_failed_photo"])

    def test_the_stop_address_exposes_pin_source(self) -> None:
        stop = run_sheet._stop_summary(
            {"name": INVOICE, "shipping_address_name": "A1"},
            {"A1": {"latitude": 30.0, "longitude": 31.0, "geo_source": "pos_link"}},
        )
        self.assertEqual("pos_link", stop["address"]["pin_source"])


# ---------------------------------------------------------------------------
# B4 - failed-attempt photo
# ---------------------------------------------------------------------------

class TestFailedPhotoGate(unittest.TestCase):
    def setUp(self) -> None:
        self.setting = 1
        self.roles = list(_support.COURIER_ROLES)
        self.proofs = []
        self.get_all = MagicMock(side_effect=lambda *a, **k: self.proofs)
        for p in (
            patch.object(failed_delivery.pos_bridge, "get_pos_setting", side_effect=lambda f, d=None: self.setting),
            patch.object(failed_delivery.frappe, "get_roles", side_effect=lambda *a, **k: self.roles),
            patch.object(failed_delivery.frappe, "get_all", self.get_all),
            patch("jarz_courier.services.stop_events._dispatch_times", return_value={}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_refused_when_on_and_no_photo(self) -> None:
        with self.assertRaises(failed_delivery.FailedDeliveryPhotoRequired):
            failed_delivery.assert_photo_present(INVOICE, ROW)

    def test_refused_when_the_proof_has_no_file(self) -> None:
        self.proofs = [{"name": "DPRF-1", "file": ""}]
        with self.assertRaises(failed_delivery.FailedDeliveryPhotoRequired):
            failed_delivery.assert_photo_present(INVOICE, ROW)

    def test_allowed_with_a_photo_and_the_query_is_scoped(self) -> None:
        self.proofs = [{"name": "DPRF-1", "file": "/private/files/a.jpg"}]
        failed_delivery.assert_photo_present(INVOICE, ROW)
        filters = self.get_all.call_args.kwargs["filters"]
        self.assertEqual("Failed Attempt", filters["proof_type"])
        self.assertEqual("HR-EMP-00042", filters["party"])
        self.assertEqual(INVOICE, filters["sales_invoice"])
        self.assertEqual(">=", filters["creation"][0])

    def test_the_window_starts_at_the_latest_out_for_delivery(self) -> None:
        from datetime import datetime

        stamp = datetime(2026, 12, 10, 14, 0, 0)
        with patch("jarz_courier.services.stop_events._dispatch_times", return_value={INVOICE: stamp}):
            self.proofs = [{"name": "DPRF-1", "file": "/f.jpg"}]
            failed_delivery.assert_photo_present(INVOICE, ROW)
        self.assertEqual(stamp, self.get_all.call_args.kwargs["filters"]["creation"][1])

    def test_supervisors_are_exempt(self) -> None:
        self.roles = ["JARZ Manager"]
        failed_delivery.assert_photo_present(INVOICE, ROW)
        self.get_all.assert_not_called()

    def test_off_means_no_check(self) -> None:
        self.setting = 0
        failed_delivery.assert_photo_present(INVOICE, ROW)
        self.get_all.assert_not_called()


class TestMarkFailedWiring(unittest.TestCase):
    def setUp(self) -> None:
        self.pos = MagicMock(return_value={"success": True})
        self.has_photo = True
        self.required = True
        for p in (
            patch.object(run.frappe, "get_roles", return_value=_support.COURIER_ROLES),
            patch.object(failed_delivery.frappe, "get_roles", return_value=_support.COURIER_ROLES),
            patch.object(run, "_assert_stop_access", return_value=ROW),
            patch.object(run.action_gate, "is_enabled", return_value=False),
            patch.object(run.pos_bridge, "mark_invoice_failed", self.pos),
            patch.object(failed_delivery, "is_required", side_effect=lambda: self.required),
            patch.object(failed_delivery, "has_recent_photo", side_effect=lambda *a, **k: self.has_photo),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_refusal_is_raised_not_flattened_and_nothing_is_written(self) -> None:
        self.has_photo = False
        with self.assertRaises(failed_delivery.FailedDeliveryPhotoRequired):
            run.mark_failed(INVOICE, "CUSTOMER_UNREACHABLE")
        self.pos.assert_not_called()
        self.assertTrue(run._is_structured_refusal(failed_delivery.FailedDeliveryPhotoRequired("x")))

    def test_allowed_with_a_photo(self) -> None:
        self.assertEqual({"success": True}, run.mark_failed(INVOICE, "CUSTOMER_UNREACHABLE"))

    def test_setting_off_allows_without_a_photo(self) -> None:
        self.required = False
        self.has_photo = False
        self.assertEqual({"success": True}, run.mark_failed(INVOICE, "CUSTOMER_UNREACHABLE"))

    def test_supervisor_is_exempt(self) -> None:
        self.has_photo = False
        with patch.object(failed_delivery.frappe, "get_roles", return_value=["JARZ Manager"]):
            self.assertEqual({"success": True}, run.mark_failed(INVOICE, "CUSTOMER_UNREACHABLE"))


class TestFailedAttemptIsNotADelivery(unittest.TestCase):
    def test_stop_detail_keeps_failed_attempts_out_of_proofs(self) -> None:
        proofs = [
            {"name": "P1", "proof_type": "Photo"},
            {"name": "P2", "proof_type": "Failed Attempt"},
        ]
        with patch.object(run_sheet, "available_invoice_fields", return_value=["name"]), patch.object(
            run_sheet.frappe, "get_all", return_value=[{"name": INVOICE}]
        ), patch.object(run_sheet, "_load_addresses", return_value={}), patch.object(
            run_sheet, "delivery_code_required", return_value=False
        ), patch.object(run_sheet, "_item_summary", return_value=[]), patch.object(
            run_sheet, "_invoice_notes", return_value=[]
        ), patch.object(run_sheet, "_proofs", return_value=proofs):
            stop = run_sheet.get_stop(invoice_id=INVOICE)
        self.assertEqual(["P1"], [p["name"] for p in stop["proofs"]])
        self.assertEqual(["P2"], [p["name"] for p in stop["failed_attempt_proofs"]])

    def test_consensus_query_excludes_failed_attempts(self) -> None:
        with patch.object(consensus_pin.frappe, "get_all", return_value=[]) as get_all:
            consensus_pin._candidate_proofs(days=30, limit=100)
        self.assertEqual(["!=", "Failed Attempt"], get_all.call_args.kwargs["filters"]["proof_type"])

    def test_far_from_pin_query_excludes_failed_attempts(self) -> None:
        with patch.object(anomaly.frappe, "get_all", return_value=[]) as get_all:
            anomaly._recent_proofs("2026-12-10")
        self.assertEqual(["!=", "Failed Attempt"], get_all.call_args.kwargs["filters"]["proof_type"])

    def test_far_from_pin_skips_a_failed_attempt_row_even_if_returned(self) -> None:
        proof = {
            "name": "DPRF-9", "sales_invoice": INVOICE, "party_type": "Employee", "party": "E1",
            "latitude": FAR[0], "longitude": FAR[1], "accuracy_m": 10, "is_mocked": 0,
            "proof_type": "Failed Attempt",
        }
        with patch.object(anomaly, "_recent_proofs", return_value=[proof]), patch.object(
            anomaly, "_addresses_for_invoices", return_value={INVOICE: "A1"}
        ), patch.object(anomaly, "flag") as flag:
            result = anomaly.detect_far_from_pin()
        self.assertEqual({"checked": 0, "flagged": 0}, result)
        flag.assert_not_called()


# ---------------------------------------------------------------------------
# B6 - far-from-pin on pasted-link pins
# ---------------------------------------------------------------------------

class TestFarFromPinPins(unittest.TestCase):
    RANKS = {"territory_centroid": 10, "pos_link": 20, "customer_pin": 30}

    def _run(self, source: str):
        proof = {
            "name": "DPRF-1", "sales_invoice": INVOICE, "party_type": "Employee", "party": "E1",
            "latitude": FAR[0], "longitude": FAR[1], "accuracy_m": 14.0, "is_mocked": 0,
            "proof_type": "Photo",
        }
        geo = {
            "custom_latitude": PIN[0], "custom_longitude": PIN[1], "custom_geo_source": source,
            "custom_geo_accuracy_m": 0, "rank": self.RANKS[source],
        }
        with patch.object(anomaly, "_recent_proofs", return_value=[proof]), patch.object(
            anomaly, "_addresses_for_invoices", return_value={INVOICE: "A1"}
        ), patch.object(anomaly.pos_bridge, "get_address_geo", return_value=geo), patch.object(
            anomaly.pos_bridge, "confidence_rank", side_effect=lambda s: self.RANKS.get(s, 0)
        ), patch.object(
            anomaly, "flag", return_value={"created": True}
        ) as flag:
            result = anomaly.detect_far_from_pin()
        return result, flag

    def test_a_pos_link_pin_is_now_measured_and_the_proof_accuracy_is_stored(self) -> None:
        result, flag = self._run("pos_link")
        self.assertEqual({"checked": 1, "flagged": 1}, result)
        self.assertEqual(14.0, flag.call_args.kwargs["accuracy_m"])
        self.assertEqual(ANOMALY_TYPE.FAR_FROM_PIN, flag.call_args.kwargs["anomaly_type"])

    def test_a_customer_pin_still_is(self) -> None:
        self.assertEqual(1, self._run("customer_pin")[0]["checked"])

    def test_a_territory_centroid_is_still_excluded(self) -> None:
        result, flag = self._run("territory_centroid")
        self.assertEqual({"checked": 0, "flagged": 0}, result)
        flag.assert_not_called()


class TestFlagStoresAccuracy(unittest.TestCase):
    def test_accuracy_is_written_to_the_doc(self) -> None:
        doc = MagicMock()
        with patch.object(anomaly.frappe.db, "exists", return_value=None), patch.object(
            anomaly.frappe, "new_doc", return_value=doc
        ), patch.object(anomaly, "_push_new_finding"):
            result = anomaly.flag(
                anomaly_type=ANOMALY_TYPE.LOCATION_DIFFERS, severity=SEVERITY.MEDIUM, reason="r",
                party_type="Employee", party="E1", dedupe_key="k", accuracy_m=12.5,
            )
        self.assertTrue(result["created"])
        self.assertEqual(12.5, doc.accuracy_m)

    def test_should_push_for_the_new_type(self) -> None:
        self.assertTrue(anomaly.should_push(ANOMALY_TYPE.LOCATION_DIFFERS, SEVERITY.MEDIUM))


# ---------------------------------------------------------------------------
# B5 - alerts
# ---------------------------------------------------------------------------

def alert_row(**extra):
    base = {
        "name": "CANM-00007",
        "anomaly_type": ANOMALY_TYPE.LOCATION_DIFFERS,
        "severity": SEVERITY.MEDIUM,
        "detected_on": "2026-12-10 10:00:00",
        "party_type": "Employee",
        "party": "HR-EMP-1",
        "branch": "Dokki",
        "sales_invoice": INVOICE,
        "run": None,
        "reason": "different place",
        "status": ANOMALY_STATUS.OPEN,
        "latitude": FAR[0],
        "longitude": FAR[1],
        "accuracy_m": 9.0,
        "address": "ADDR-1",
        "observed_value": 2200.0,
        "unit": "m",
        "review_notes": None,
    }
    base.update(extra)
    return base


class TestAlertShape(unittest.TestCase):
    PIN_GEO = {"custom_latitude": PIN[0], "custom_longitude": PIN[1], "custom_geo_source": "pos_link"}

    def test_shape_carries_location_fields_and_the_current_pin(self) -> None:
        shaped = alerts._shape(alert_row(), {}, {"ADDR-1": self.PIN_GEO})
        self.assertEqual(FAR[0], shaped["latitude"])
        self.assertEqual(9.0, shaped["accuracy_m"])
        self.assertEqual("ADDR-1", shaped["address"])
        self.assertEqual(2200.0, shaped["observed"])
        self.assertEqual("m", shaped["unit"])
        self.assertEqual(PIN[0], shaped["pin_latitude"])
        self.assertEqual("pos_link", shaped["pin_source"])
        self.assertIs(True, shaped["can_apply_location"])

    def test_no_pin_gives_nulls(self) -> None:
        shaped = alerts._shape(alert_row(), {}, {"ADDR-1": {}})
        self.assertIsNone(shaped["pin_latitude"])
        self.assertIsNone(shaped["pin_source"])

    def test_can_apply_rules(self) -> None:
        self.assertIs(True, alerts._can_apply(alert_row(anomaly_type=ANOMALY_TYPE.FAR_FROM_PIN)))
        self.assertIs(False, alerts._can_apply(alert_row(anomaly_type=ANOMALY_TYPE.DETOUR)))
        self.assertIs(False, alerts._can_apply(alert_row(latitude=None)))
        self.assertIs(False, alerts._can_apply(alert_row(latitude=0, longitude=0)))
        self.assertIs(False, alerts._can_apply(alert_row(address="")))
        self.assertIs(False, alerts._can_apply(alert_row(review_notes="Location applied 30.1,31.2")))

    def test_list_alerts_reads_each_address_pin_once(self) -> None:
        rows = [alert_row(name="A"), alert_row(name="B"), alert_row(name="C", anomaly_type=ANOMALY_TYPE.DETOUR, address="X")]
        with patch.object(alerts.frappe, "get_roles", return_value=["JARZ Manager"]), patch.object(
            alerts.pos_bridge, "get_user_pos_profiles", return_value=["Dokki"]
        ), patch.object(alerts.frappe, "get_all", return_value=rows), patch.object(
            alerts.frappe.db, "count", return_value=1
        ), patch.object(alerts.frappe.db, "get_value", return_value="Mahmoud"), patch.object(
            alerts.pos_bridge, "get_address_geo", return_value=self.PIN_GEO
        ) as geo:
            result = alerts.list_alerts()
        geo.assert_called_once_with("ADDR-1")
        self.assertEqual("pos_link", result["alerts"][0]["pin_source"])
        self.assertIsNone(result["alerts"][2]["pin_source"])


class TestApplyAlertLocation(unittest.TestCase):
    roles = ["JARZ Manager"]

    def setUp(self) -> None:
        self.set_pin = MagicMock(return_value={"success": True, "accepted": True})
        self.values = alert_row()
        self.doc = MagicMock()
        self.doc.branch = "Dokki"
        self.doc.review_notes = None
        self.doc.get.side_effect = lambda k, d=None: self.values.get(k, d)
        for p in (
            patch.object(alerts.frappe, "get_roles", side_effect=lambda *a, **k: self.roles),
            patch.object(alerts.pos_bridge, "get_user_pos_profiles", return_value=["Dokki"]),
            patch.object(alerts.frappe, "get_doc", return_value=self.doc),
            patch.object(alerts.pos_bridge, "set_address_pin", self.set_pin),
            patch.object(alerts.frappe.session, "user", "boss@example.com", create=True),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_a_courier_is_refused(self) -> None:
        self.roles = ["Jarz Courier"]
        with self.assertRaises(alerts.frappe.PermissionError):
            alerts.apply_alert_location("CANM-00007")
        self.set_pin.assert_not_called()

    def test_another_branch_is_refused(self) -> None:
        self.doc.branch = "Maadi"
        with self.assertRaises(alerts.frappe.PermissionError):
            alerts.apply_alert_location("CANM-00007")
        self.set_pin.assert_not_called()

    def test_refused_when_it_cannot_be_applied(self) -> None:
        self.values = alert_row(anomaly_type=ANOMALY_TYPE.DETOUR)
        with self.assertRaises(alerts.frappe.ValidationError):
            alerts.apply_alert_location("CANM-00007")
        self.set_pin.assert_not_called()
        self.doc.save.assert_not_called()

    def test_success_writes_a_manual_override_and_marks_reviewed(self) -> None:
        result = alerts.apply_alert_location("CANM-00007", notes=" ok, checked ")
        kw = self.set_pin.call_args.kwargs
        self.assertEqual(("ADDR-1",), self.set_pin.call_args.args)
        self.assertEqual("manual_override", kw["source"])
        self.assertEqual(9.0, kw["accuracy_m"])
        self.assertIn("CANM-00007", kw["note"])
        self.assertIn("boss@example.com", kw["note"])
        self.assertEqual(ANOMALY_STATUS.REVIEWED, self.doc.status)
        self.assertIn("Location applied 30.064400,31.235700", self.doc.review_notes)
        self.assertIn("ok, checked", self.doc.review_notes)
        self.doc.save.assert_called_once()
        self.assertEqual(
            {"success": True, "address": "ADDR-1", "latitude": FAR[0], "longitude": FAR[1], "source": "manual_override"},
            result,
        )

    def test_jarz_pos_refusal_is_surfaced_and_nothing_is_reviewed(self) -> None:
        self.set_pin.side_effect = alerts.frappe.PermissionError("Only a manager may set a manual override pin.")
        with self.assertRaises(alerts.frappe.PermissionError):
            alerts.apply_alert_location("CANM-00007")
        self.doc.save.assert_not_called()

    def test_a_rejected_write_is_not_reported_as_success(self) -> None:
        self.set_pin.return_value = {"success": True, "accepted": False, "reason": "better pin exists"}
        with self.assertRaises(alerts.frappe.ValidationError):
            alerts.apply_alert_location("CANM-00007")
        self.doc.save.assert_not_called()

    def test_an_already_applied_alert_is_refused(self) -> None:
        self.values = alert_row(review_notes="Location applied 30.1,31.2")
        with self.assertRaises(alerts.frappe.ValidationError):
            alerts.apply_alert_location("CANM-00007")


if __name__ == "__main__":
    unittest.main()

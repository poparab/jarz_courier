"""The courier says "the customer is actually here" (courier-pin-feedback, 2026-12-10).

A wrong customer pin must be FLAGGED, never block a delivery. When the courier app
sends ``customer_location_differs`` with ``mark_delivered``, this module files one
``Customer Location Differs`` finding carrying the spot the courier stood at, so a
manager can approve it as the customer's new location from the POS alerts screen
(``api/alerts.apply_alert_location``).

Never raises and never changes the delivery result: it runs after jarz_pos has already
said the delivery succeeded.

Which coordinates are trusted, in order:

1. The fix that rode along with the call - when it is valid, not mocked and good to
   ``geo_track.MAX_ACCURACY_M`` or better. An unreported accuracy is not good enough: a
   saved customer location should never rest on a fix nobody measured.
2. Otherwise the courier's latest *server-side* fix in the location cache, if it is
   fresher than ``SERVER_FIX_MAX_AGE_SEC`` and not mocked.
3. Otherwise nothing is filed and the caller reports ``no_fix`` - a finding with no
   usable coordinates could not be applied and would only add noise.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional

import frappe
from frappe import _

from jarz_courier.constants import ANOMALY_TYPE, SEVERITY
from jarz_courier.services import anomaly, geo_track, location_cache, pos_bridge

SERVER_FIX_MAX_AGE_SEC = 300

FILED = "filed"
NO_FIX = "no_fix"
DUPLICATE = "duplicate"
ERROR = "error"


def dedupe_key(invoice_id: str) -> str:
    return f"location_differs::{invoice_id}"


def file_report(
    invoice_id: str,
    row: Optional[Dict[str, Any]],
    *,
    latitude: Optional[float],
    longitude: Optional[float],
    accuracy_m: Optional[float],
    is_mocked: bool = False,
    now_epoch: Optional[float] = None,
) -> str:
    """File the finding and return ``filed`` / ``no_fix`` / ``duplicate`` (or ``error``)."""
    try:
        row = row or {}
        party_type = row.get("custom_courier_party_type")
        party = row.get("custom_courier_party")
        branch = row.get("custom_kanban_profile") or row.get("pos_profile")

        fix = _pick_fix(
            latitude, longitude, accuracy_m, is_mocked, branch, party, now_epoch=now_epoch
        )
        if fix is None:
            return NO_FIX

        address_name = _invoice_address(invoice_id)
        distance, source = _current_pin_distance(address_name, fix["lat"], fix["lng"])

        if distance is not None:
            reason = _(
                "The courier reported that the customer is at a different location: "
                "{0} m from the saved pin (pin source {1})."
            ).format(int(round(distance)), source or "unknown")
        else:
            reason = _(
                "The courier reported that the customer is at a different location "
                "(the address has no saved pin to compare against)."
            )

        result = anomaly.flag(
            anomaly_type=ANOMALY_TYPE.LOCATION_DIFFERS,
            severity=SEVERITY.MEDIUM,
            reason=reason,
            party_type=party_type,
            party=party,
            branch=branch,
            sales_invoice=invoice_id,
            address=address_name or None,
            observed=round(distance, 2) if distance is not None else None,
            unit="m",
            latitude=fix["lat"],
            longitude=fix["lng"],
            accuracy_m=fix.get("accuracy"),
            dedupe_key=dedupe_key(invoice_id),
        )
        if result.get("created"):
            return FILED
        if result.get("reason") == "already flagged":
            return DUPLICATE
        return ERROR
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: location-differs finding failed")
        return ERROR


def _pick_fix(
    latitude: Any,
    longitude: Any,
    accuracy_m: Any,
    is_mocked: bool,
    branch: Any,
    party: Any,
    *,
    now_epoch: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    lat, lng, acc = _f(latitude), _f(longitude), _f(accuracy_m)
    if (
        not is_mocked
        and lat is not None
        and lng is not None
        and geo_track.is_valid_coordinate(lat, lng)
        and geo_track.accuracy_is_known(acc)
        and acc <= geo_track.MAX_ACCURACY_M
    ):
        return {"lat": lat, "lng": lng, "accuracy": acc}

    server = location_cache.read_position(branch, party) if (branch and party) else None
    if not isinstance(server, dict) or server.get("is_mocked"):
        return None
    slat, slng, epoch = _f(server.get("lat")), _f(server.get("lng")), _f(server.get("epoch"))
    if slat is None or slng is None or epoch is None:
        return None
    now = float(now_epoch if now_epoch is not None else time.time())
    if now - epoch > SERVER_FIX_MAX_AGE_SEC:
        return None
    if not geo_track.is_valid_coordinate(slat, slng):
        return None
    sacc = _f(server.get("accuracy"))
    return {"lat": slat, "lng": slng, "accuracy": sacc if geo_track.accuracy_is_known(sacc) else None}


def _invoice_address(invoice_id: str) -> str:
    data = frappe.db.get_value(
        "Sales Invoice", invoice_id, ["shipping_address_name", "customer_address"], as_dict=True
    ) or {}
    return str(data.get("shipping_address_name") or data.get("customer_address") or "").strip()


def _current_pin_distance(address_name: str, lat: float, lng: float):
    """``(distance_m or None, pin source)`` against the Address's current pin."""
    if not address_name:
        return None, None
    try:
        geo = pos_bridge.get_address_geo(address_name) or {}
    except Exception:
        return None, None
    pin_lat, pin_lng = geo.get("custom_latitude"), geo.get("custom_longitude")
    if not geo_track.is_valid_coordinate(pin_lat, pin_lng):
        return None, None
    distance = geo_track.haversine_m(lat, lng, float(pin_lat), float(pin_lng))
    return distance, geo.get("custom_geo_source")


def _f(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

"""A failed delivery needs a photo of the door (courier-pin-feedback, 2026-12-10).

When ``Jarz POS Settings.require_photo_on_failed_delivery`` is on,
``mark_failed`` is refused unless this courier already uploaded a ``Failed Attempt``
proof with a file for the order since it last went Out for Delivery. The courier app
uploads that proof through ``api/pod.upload_proof`` right before it calls
``mark_failed``, and the offline queue keeps the two in that order.

The refusal is a structured ``frappe.ValidationError`` subclass so the app can branch
on ``exc_type`` ("take the photo") instead of parsing a sentence. Supervisors are
exempt, as they are at the action gate: they close orders from a desk and have no
door to photograph.

Why the "since" anchor: an order that failed once, was re-dispatched and fails again
must not be satisfied by the first attempt's photo. When the Invoice State Log gives
no Out-for-Delivery time (a jarz_pos one deploy behind) the window is the last
``FALLBACK_WINDOW_HOURS`` hours instead.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import frappe
from frappe import _
from frappe.utils import add_to_date, now_datetime

from jarz_courier.constants import DOCTYPES, PROOF_TYPES, ROLES
from jarz_courier.services import pos_bridge

SETTING_FIELD = "require_photo_on_failed_delivery"
FALLBACK_WINDOW_HOURS = 6


class FailedDeliveryPhotoRequired(frappe.ValidationError):
    """The setting is on and no fresh ``Failed Attempt`` photo exists for the order."""


def is_required() -> bool:
    value = pos_bridge.get_pos_setting(SETTING_FIELD, 0)
    try:
        return int(float(value)) != 0
    except (TypeError, ValueError):
        return str(value).strip().lower() in {"true", "yes", "on"}


def assert_photo_present(invoice_id: str, row: Optional[Dict[str, Any]] = None) -> None:
    """Raise ``FailedDeliveryPhotoRequired`` unless the failed attempt is photographed.

    Does nothing when the setting is off or the caller is a supervisor. ``row`` is the
    invoice row ``_assert_stop_access`` already loaded (it carries the assigned
    courier, which for a non-supervisor is the caller).
    """
    if not is_required():
        return
    roles = {str(r or "").strip() for r in frappe.get_roles(frappe.session.user)}
    if not roles.isdisjoint(ROLES.COURIER_SUPERVISOR):
        return

    row = row or {}
    if has_recent_photo(
        invoice_id, party_type=row.get("custom_courier_party_type"), party=row.get("custom_courier_party")
    ):
        return
    frappe.throw(
        _("Take a photo of the door before reporting this delivery as failed."),
        FailedDeliveryPhotoRequired,
    )


def has_recent_photo(invoice_id: str, *, party_type: Any, party: Any) -> bool:
    since = _since(invoice_id)
    filters: Dict[str, Any] = {
        "sales_invoice": invoice_id,
        "proof_type": PROOF_TYPES.FAILED_ATTEMPT,
        # Server time of the upload, not the phone's captured_at: a handset with a
        # wrong clock must not refuse an honest courier. A re-dispatch still works,
        # because the first attempt's photo was uploaded before the new dispatch.
        "creation": [">=", since],
    }
    if party_type and party:
        filters["party_type"] = party_type
        filters["party"] = party
    try:
        rows = frappe.get_all(
            DOCTYPES.DELIVERY_PROOF, filters=filters, fields=["name", "file"], limit=20
        ) or []
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: failed-attempt photo lookup failed")
        return False
    return any(str(r.get("file") or "").strip() for r in rows)


def _since(invoice_id: str) -> Any:
    """Start of the current attempt: the order's latest Out-for-Delivery time."""
    try:
        from jarz_courier.services import stop_events

        stamp = (stop_events._dispatch_times([invoice_id]) or {}).get(str(invoice_id))
    except Exception:
        stamp = None
    return stamp or add_to_date(now_datetime(), hours=-FALLBACK_WINDOW_HOURS)

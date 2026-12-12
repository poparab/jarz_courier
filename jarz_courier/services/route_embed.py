"""Embed jarz_pos's courier route in the run sheet and the live board.

The planner lives in ``jarz_pos.services.delivery_routing`` (it owns the invoices,
the OSRM client and the customer ETA this has to agree with); this app only asks
for the route through :mod:`jarz_courier.services.pos_bridge` and lays it over what
it already returns. Two consumers:

* the courier's run sheet (``api.run.get_my_run``): a top-level ``route`` block and,
  on every stop, ``route_position`` / ``eta`` / ``eta_minutes`` / ``late_by_s``, with
  the stops returned in route order;
* the manager's live map (``tracking.branch_positions`` via ``live_board``): the same
  four fields on each order in hand plus a per-courier ``route_summary``.

**Routing must never break either screen.** Every entry point here swallows any
failure -- the bridge missing on a server one deploy behind, the planner returning
nothing, a malformed block -- and returns the old behaviour (``route`` is ``None``,
stops keep today's order, the four fields are null). One failure is logged per five
minutes, not one per 15 s poll.

Pure helpers (:func:`annotate_stops`, :func:`annotate_orders`, :func:`summary`) take
plain dicts so they test without a site.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import frappe

from jarz_courier.services import pos_bridge

_ERROR_KEY = "jarz_courier:route_embed:error_logged"
_ERROR_LOG_WINDOW_SEC = 300


def fetch_route(
    party_type: str, party: str, branches: Sequence[str]
) -> dict[str, Any] | None:
    """The route block for one courier, or ``None``. Never raises."""
    try:
        route = pos_bridge.get_courier_route(party_type, party, list(branches))
    except Exception:
        # ``_call`` raises through frappe.throw, which also queues a "Server Out Of
        # Date" popup for the client; a missing route is not worth a toast.
        try:
            frappe.clear_messages()
        except Exception:
            pass
        _log_once("courier route unavailable")
        return None
    if not isinstance(route, dict) or not isinstance(route.get("stops"), list):
        return None
    return route


def annotate_stops(
    stops: list[dict[str, Any]], route: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Add the four route fields to every stop and put the stops in route order.

    Routable stops come first by route position, then everything else (no usable
    pin, or not on the route) in the order it arrived. Without a route the order is
    untouched and the fields are null / zero.
    """
    by_invoice = _by_invoice(route)
    annotated: list[dict[str, Any]] = []
    for stop in stops:
        entry = by_invoice.get(str(stop.get("invoice") or ""))
        annotated.append({**stop, **_fields(entry)})
    if not by_invoice:
        return annotated
    routed = [s for s in annotated if s["route_position"] is not None]
    rest = [s for s in annotated if s["route_position"] is None]
    routed.sort(key=lambda s: s["route_position"])
    return routed + rest


def annotate_orders(
    orders: list[dict[str, Any]], route: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """The live board's orders in hand, with the same four fields. Order unchanged."""
    by_invoice = _by_invoice(route)
    return [{**order, **_fields(by_invoice.get(str(order.get("invoice") or "")))} for order in orders]


def summary(route: dict[str, Any] | None) -> dict[str, Any] | None:
    """``route_summary`` for a courier on the live board, or ``None``."""
    if not route:
        return None
    return {
        "total_duration_s": route.get("total_duration_s"),
        "finish_at": route.get("finish_at"),
        "engine": route.get("engine"),
        "saving_s": route.get("saving_s"),
    }


def _by_invoice(route: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not route:
        return {}
    try:
        return {str(s["invoice"]): s for s in route.get("stops") or [] if s.get("invoice")}
    except Exception:
        return {}


def _fields(entry: dict[str, Any] | None) -> dict[str, Any]:
    if not entry:
        return {"route_position": None, "eta": None, "eta_minutes": None, "late_by_s": 0}
    return {
        "route_position": entry.get("position"),
        "eta": entry.get("eta"),
        "eta_minutes": entry.get("eta_minutes"),
        "late_by_s": int(entry.get("late_by_s") or 0),
    }


def _log_once(title: str) -> None:
    """``frappe.log_error`` at most once per window. Never raises."""
    try:
        cache = frappe.cache()
        if cache.get_value(_ERROR_KEY):
            return
        cache.set_value(_ERROR_KEY, "1", expires_in_sec=_ERROR_LOG_WINDOW_SEC)
    except Exception:
        pass
    try:
        frappe.log_error(frappe.get_traceback(), title)
    except Exception:
        pass

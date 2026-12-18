"""Live courier board enrichment: who is where, doing what, carrying what.

``tracking.branch_positions`` used to return the raw Redis position and nothing else.
The manager's live map needs more than a dot: whether the courier is moving or stood
somewhere, whether they are at the branch or at a customer's door, which orders they
carry, and how their day is going. This module adds that, **additively** — every new key
sits next to the old ones, so an old POS build keeps reading what it always read.

Cost model (the board polls this every few seconds as a fallback for realtime)
------------------------------------------------------------------------------
One query per table for the whole branch, never one per courier:

* Courier Duty (open), Courier Run (open)           — who is working
* Sales Invoice (Out for Delivery)                  — what they carry
* Address, Invoice State Log                        — pins / address text / OFD time
* Courier Track Point (last 10 minutes)             — status
* Sales Invoice + Courier Track Point (today)       — counters, **cached 60 s per branch**

The one unavoidable per-courier read is the branch geofence (Shift Assignment + Shift
Location); it is cached per courier for 5 minutes, so it is bounded by headcount and is
not paid on every poll.

Every step fails open. A query that raises costs that one feature (the counters, say),
never the response; a courier whose row cannot be built is still listed, bare.
"""

from __future__ import annotations

import datetime
import json
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import frappe
from frappe.utils import flt, get_datetime, getdate

from jarz_courier.constants import (
    DOCTYPES,
    DUTY_STATUS,
    INVOICE_STATE,
    RUN_STATUS,
    TRACK,
)
from jarz_courier.services import (
    geo_track,
    ledger_read,
    location_cache,
    route_embed,
    route_read,
    run_sheet,
    stop_events,
    track_points,
)

#: No position newer than this and the courier is shown as offline.
OFFLINE_AFTER_SEC = 5 * 60
#: How far back the status query looks. Must exceed ``TRACK.STOP_MIN_SECONDS``.
RECENT_WINDOW_SEC = 10 * 60
#: "Today" counters / distance are recomputed at most this often per branch.
TODAY_CACHE_SEC = 60
#: Branch geofence lookup per courier.
FENCE_CACHE_SEC = 5 * 60
#: Row caps. They only stop a runaway table from turning a poll into a scan.
MAX_OFD_INVOICES = 500
MAX_RECENT_FIXES = 5000
MAX_TODAY_INVOICES = 5000
MAX_TODAY_FIXES = 60000

CourierKey = Tuple[str, str]


def _logger():
    log = frappe.logger("jarz_courier")
    try:
        log.setLevel(logging.INFO)
    except Exception:
        pass
    return log


# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

def gather(branch: str) -> Dict[str, Any]:
    """Everything the board needs beyond Redis, for one branch. Never raises.

    Returns ``{"on_duty": {key: last_ping_on}, "orders": {key: [...]}, "today": {...},
    "recent": {key: [fix...]}, "pins": {key: [{invoice, lat, lng}]}}``.
    """
    on_duty = _safe(_open_couriers, {}, "duty/run lookup", branch)
    orders, pins = _safe(_ofd_orders, ({}, {}), "out-for-delivery lookup", branch)
    return {
        "on_duty": on_duty,
        "orders": orders,
        "pins": pins,
        "today": _safe(_today_counters, {}, "today counters", branch),
        "recent": _safe(_recent_fixes, {}, "recent fixes", branch),
    }


def build_courier(
    position: Optional[Dict[str, Any]],
    key: CourierKey,
    branch: str,
    data: Dict[str, Any],
    *,
    now_epoch: float,
    epoch_to_str: Callable[[float], Optional[str]],
) -> Dict[str, Any]:
    """The additive fields for one courier. Never raises: falls back to a bare row."""
    base = {
        "party_type": key[0],
        "party": key[1],
        "status": "offline",
        "status_since": None,
        "on_duty": key in data["on_duty"],
        "last_ping_on": _str_or_none(data["on_duty"].get(key)),
        "orders": [],
        "route_summary": None,
        "today": {"delivered": 0, "failed": 0, "distance_m": 0},
    }
    try:
        orders = data["orders"].get(key, [])
        base["orders"] = orders
        if orders:
            # Route position + arrival time per order and a per-courier summary, from
            # jarz_pos's planner. Additive and fail-open: no route leaves the orders
            # exactly as they were and ``route_summary`` null.
            route = route_embed.fetch_route(key[0], key[1], [branch])
            if route:
                base["orders"] = _in_route_order(route_embed.annotate_orders(orders, route))
                base["route_summary"] = {
                    **(route_embed.summary(route) or {}),
                    # Manager follow-up (2026-12-18): where the round starts, whether a
                    # manager fixed the order, and the cash the courier is bringing back.
                    "origin_source": str((route.get("origin") or {}).get("source") or "none"),
                    "manual_order": bool(route.get("manual_order")),
                    "to_collect": round(sum(flt(o.get("amount_to_collect")) for o in orders), 2),
                }
        base["today"] = {
            "delivered": 0,
            "failed": 0,
            "distance_m": 0,
            **(data["today"].get(key) or {}),
        }
        status, since = compute_status(
            position,
            data["recent"].get(key, []),
            fence=_fence(key),
            pins=data["pins"].get(key, []),
            now_epoch=now_epoch,
            epoch_to_str=epoch_to_str,
            fallback_since=base["last_ping_on"],
        )
        base["status"], base["status_since"] = status, since
    except Exception:
        _logger().warning(
            f"jarz_courier: live board row failed for {key[0]} {key[1]} on {branch}: "
            + frappe.get_traceback()
        )
    return base


# ─────────────────────────────────────────────────────────────────────────────
# Status — pure given its inputs
# ─────────────────────────────────────────────────────────────────────────────

def compute_status(
    position: Optional[Dict[str, Any]],
    fixes: Sequence[Dict[str, Any]],
    *,
    fence: Optional[Dict[str, float]],
    pins: Sequence[Dict[str, Any]],
    now_epoch: float,
    epoch_to_str: Callable[[float], Optional[str]],
    fallback_since: Optional[str] = None,
) -> Tuple[str, Optional[str]]:
    """``(status, status_since)``.

    offline  — no position, or none newer than ``OFFLINE_AFTER_SEC``;
    at_branch — inside the branch geofence;
    at_customer — within ``TRACK.CUSTOMER_STOP_RADIUS_M`` of a carried order's pin;
    stopped  — stationary (<= ``STOP_RADIUS_M``) for >= ``STOP_MIN_SECONDS``;
    moving   — anything else.
    """
    epoch = _num((position or {}).get("epoch"))
    lat, lng = (position or {}).get("lat"), (position or {}).get("lng")
    if epoch is None or now_epoch - epoch > OFFLINE_AFTER_SEC or not geo_track.is_valid_coordinate(lat, lng):
        return "offline", epoch_to_str(epoch) if epoch is not None else fallback_since
    lat, lng = float(lat), float(lng)

    usable = [f for f in fixes if geo_track.is_valid_coordinate(f.get("lat"), f.get("lng"))]
    segments = geo_track.idle_segments(
        usable, min_seconds=TRACK.STOP_MIN_SECONDS, radius_m=TRACK.STOP_RADIUS_M
    )
    last_fix_epoch = float(usable[-1]["epoch"]) if usable else None
    ongoing = None
    if segments and last_fix_epoch is not None and segments[-1]["to_epoch"] >= last_fix_epoch:
        ongoing = segments[-1]

    def inside_branch(a: float, b: float) -> bool:
        return bool(
            fence
            and geo_track.haversine_m(a, b, float(fence["latitude"]), float(fence["longitude"]))
            <= float(fence.get("radius_m") or 0)
        )

    def near_customer(a: float, b: float) -> bool:
        return any(
            geo_track.is_valid_coordinate(p.get("lat"), p.get("lng"))
            and geo_track.haversine_m(a, b, float(p["lat"]), float(p["lng"]))
            <= TRACK.CUSTOMER_STOP_RADIUS_M
            for p in pins
        )

    def since_inside(predicate: Callable[[float, float], bool]) -> Optional[str]:
        """Start of the unbroken run of recent fixes that satisfy *predicate*."""
        earliest = None
        for fix in reversed(usable):
            if not predicate(float(fix["lat"]), float(fix["lng"])):
                break
            earliest = float(fix["epoch"])
        if ongoing is not None and earliest is not None:
            earliest = min(earliest, float(ongoing["from_epoch"]))
        return epoch_to_str(earliest if earliest is not None else epoch)

    if inside_branch(lat, lng):
        return "at_branch", since_inside(inside_branch)
    if near_customer(lat, lng):
        return "at_customer", since_inside(near_customer)
    if ongoing is not None:
        return "stopped", epoch_to_str(float(ongoing["from_epoch"]))
    if segments:
        return "moving", epoch_to_str(float(segments[-1]["to_epoch"]))
    return "moving", None


# ─────────────────────────────────────────────────────────────────────────────
# Batch reads — one query per table
# ─────────────────────────────────────────────────────────────────────────────

def _open_couriers(branch: str) -> Dict[CourierKey, Optional[Any]]:
    """Couriers with an open duty or open run on *branch* → run ``last_ping_on``.

    The same union ``assignment_watch.active_couriers`` uses (a courier can be tracking
    before Start Duty, or on duty with location denied), scoped to one branch.
    """
    found: Dict[CourierKey, Optional[Any]] = {}
    for doctype, status, fields in (
        (DOCTYPES.COURIER_DUTY, DUTY_STATUS.OPEN, ["party_type", "party"]),
        (DOCTYPES.COURIER_RUN, RUN_STATUS.OPEN, ["party_type", "party", "last_ping_on"]),
    ):
        try:
            rows = frappe.get_all(
                doctype,
                filters={"status": status, "branch": branch},
                fields=fields,
                limit=500,
            ) or []
        except Exception:
            frappe.log_error(frappe.get_traceback(), f"jarz_courier: live board {doctype} lookup failed")
            continue
        for row in rows:
            key = (str(row.get("party_type") or "").strip(), str(row.get("party") or "").strip())
            if not (key[0] and key[1]):
                continue
            ping = row.get("last_ping_on")
            previous = found.get(key)
            if key not in found or (ping and (not previous or str(ping) > str(previous))):
                found[key] = ping or previous
    return found


def _ofd_orders(branch: str) -> Tuple[Dict[CourierKey, List[Dict[str, Any]]], Dict[CourierKey, List[Dict[str, Any]]]]:
    """Out-for-Delivery invoices on the branch, grouped by courier.

    Returns ``(orders, pins)``: *orders* is the payload list, *pins* the
    ``{invoice, lat, lng}`` list used for the at-customer test.
    """
    # The run sheet's fields too: money, slot, Woo number and the manager's sequence.
    fields = list(dict.fromkeys([*route_read.invoice_fields(), *run_sheet.available_invoice_fields()]))
    rows = frappe.get_all(
        "Sales Invoice",
        filters={
            "docstatus": 1,
            "custom_kanban_profile": branch,
            "custom_sales_invoice_state": INVOICE_STATE.OUT_FOR_DELIVERY,
            "custom_courier_party": ["is", "set"],
        },
        fields=fields,
        order_by="creation asc",
        limit=MAX_OFD_INVOICES,
    ) or []
    if not rows:
        return {}, {}

    try:
        addresses = run_sheet.load_address_pins(rows)
    except Exception:
        addresses = {}

    out_since: Dict[str, Any] = {}
    try:
        for log in frappe.get_all(
            "Invoice State Log",
            filters={
                "sales_invoice": ["in", [r["name"] for r in rows]],
                "to_state": INVOICE_STATE.OUT_FOR_DELIVERY,
            },
            fields=["sales_invoice", "changed_at"],
            order_by="changed_at asc",
            limit=MAX_OFD_INVOICES * 4,
        ) or []:
            out_since[log["sales_invoice"]] = log["changed_at"]  # last dispatch wins
    except Exception:
        pass  # a site one deploy behind has no log; out_since stays null

    orders: Dict[CourierKey, List[Dict[str, Any]]] = {}
    pins: Dict[CourierKey, List[Dict[str, Any]]] = {}
    for row in rows:
        key = (str(row.get("custom_courier_party_type") or ""), str(row.get("custom_courier_party") or ""))
        if not key[1]:
            continue
        address = addresses.get(row.get("shipping_address_name") or row.get("customer_address") or "") or {}
        lat = lng = None
        if geo_track.is_valid_coordinate(address.get("latitude"), address.get("longitude")):
            lat, lng = float(address["latitude"]), float(address["longitude"])
        orders.setdefault(key, []).append(
            {
                "invoice": row["name"],
                "customer_name": row.get("customer_name") or row.get("customer"),
                "address": _short_address(address),
                "lat": lat,
                "lng": lng,
                "out_since": _str_or_none(out_since.get(row["name"])),
                "arrived_at": _str_or_none(row.get("custom_arrived_at")),
                "leg_started_at": _str_or_none(row.get("custom_leg_started_at")),
                **_money_and_slot(row),
            }
        )
        if lat is not None:
            pins.setdefault(key, []).append({"invoice": row["name"], "lat": lat, "lng": lng})
    _fill_amount_to_collect(orders, rows)
    return orders, pins


def _money_and_slot(row: Dict[str, Any]) -> Dict[str, Any]:
    """Per-order fields the manager's follow-up screen shows. Never raises."""
    try:
        sequence = max(0, int(row.get("custom_delivery_sequence") or 0))
    except (TypeError, ValueError):
        sequence = 0
    start, end = _slot_bounds(row)
    return {
        "display_id": run_sheet._display_id(row),
        "grand_total": flt(row.get("grand_total")),
        "payment_method": row.get("custom_payment_method") or "",
        "slot_start": start,
        "slot_end": end,
        "delivery_sequence": sequence,
        "manual": sequence > 0,
        "amount_to_collect": 0.0,  # filled per courier by _fill_amount_to_collect
    }


def _slot_bounds(row: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """``(start, end)`` of the delivery slot as ``YYYY-MM-DDTHH:MM:SS``, or ``(None, None)``.

    Same reading as jarz_pos ``tracking._slot_window``: the Time field arrives as a
    ``timedelta``; a blank or zero duration means one hour.
    """
    day = row.get("custom_delivery_date")
    start_time = row.get("custom_delivery_time_from")
    if not day or start_time in (None, ""):
        return None, None
    try:
        midnight = get_datetime(day).replace(hour=0, minute=0, second=0, microsecond=0)
        if isinstance(start_time, datetime.timedelta):
            start = midnight + start_time
        elif isinstance(start_time, datetime.time):
            start = midnight.replace(hour=start_time.hour, minute=start_time.minute, second=start_time.second)
        else:
            start = get_datetime(f"{midnight.date()} {start_time}")
        duration = row.get("custom_delivery_duration")
        seconds = duration.total_seconds() if isinstance(duration, datetime.timedelta) else flt(duration)
        end = start + datetime.timedelta(seconds=seconds if seconds > 0 else 3600)
        return start.strftime("%Y-%m-%dT%H:%M:%S"), end.strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:
        return None, None


def _fill_amount_to_collect(
    orders: Dict[CourierKey, List[Dict[str, Any]]], rows: Sequence[Dict[str, Any]]
) -> None:
    """Cash at the door per order, from each courier's ledger rows (as the run sheet)."""
    by_name = {str(row.get("name")): row for row in rows}
    try:
        # One ledger query for the whole branch, however many couriers.
        owed_all = ledger_read.owed_by_party_and_invoice(list(by_name))
        for key, items in orders.items():
            owed = None if owed_all is None else owed_all.get(key, {})
            for order in items:
                row = by_name.get(str(order["invoice"])) or {"name": order["invoice"]}
                order["amount_to_collect"] = ledger_read.amount_to_collect(row, owed)
    except Exception:
        _logger().warning("jarz_courier: live board cash-to-collect failed: " + frappe.get_traceback())


def _in_route_order(orders: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Route position first; orders the route could not place keep their order, last."""
    routed = [o for o in orders if o.get("route_position") is not None]
    rest = [o for o in orders if o.get("route_position") is None]
    routed.sort(key=lambda o: o["route_position"])
    return routed + rest


def _recent_fixes(branch: str) -> Dict[CourierKey, List[Dict[str, Any]]]:
    """Fixes of the last ``RECENT_WINDOW_SEC`` for the whole branch, oldest first."""
    since = float(time.time()) - RECENT_WINDOW_SEC
    rows = frappe.get_all(
        DOCTYPES.COURIER_TRACK_POINT,
        filters=[["branch", "=", branch], ["epoch", ">=", since], ["is_mocked", "=", 0]],
        fields=["party_type", "party", *track_points._READ_FIELDS],
        order_by="epoch desc",
        limit=MAX_RECENT_FIXES,
    ) or []
    return _group_fixes(rows)


def _today_counters(branch: str) -> Dict[CourierKey, Dict[str, Any]]:
    """delivered / failed / distance_m per courier for today. Cached per branch."""
    cache_key = f"jarz_courier:live:today:{branch}:{getdate()}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return {tuple(k.split("|", 1)): v for k, v in cached.items()}  # type: ignore[misc]

    start, end = track_points.day_bounds(getdate())
    counters: Dict[CourierKey, Dict[str, Any]] = {}

    try:
        fields = route_read.invoice_fields()
        invoices = frappe.get_all(
            "Sales Invoice",
            filters={
                "docstatus": 1,
                "custom_courier_party": ["is", "set"],
                "custom_kanban_profile": branch,
            },
            or_filters=route_read.invoice_time_filters(fields, start, end),
            fields=fields,
            limit=MAX_TODAY_INVOICES,
        ) or []
        by_courier: Dict[CourierKey, List[Dict[str, Any]]] = {}
        for row in invoices:
            if not route_read.invoice_in_window(row, start, end):
                continue
            key = (str(row.get("custom_courier_party_type") or ""), str(row.get("custom_courier_party") or ""))
            if key[1]:
                by_courier.setdefault(key, []).append(row)
        for key, rows in by_courier.items():
            counts = route_read.count_orders(rows, day=start)
            counters[key] = {"delivered": counts["delivered"], "failed": counts["failed"], "distance_m": 0}
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: live board today counters failed")

    try:
        rows = frappe.get_all(
            DOCTYPES.COURIER_TRACK_POINT,
            filters=[
                ["branch", "=", branch],
                ["recorded_at", ">=", start],
                ["recorded_at", "<", end],
                ["is_mocked", "=", 0],
            ],
            fields=["party_type", "party", *track_points._READ_FIELDS],
            order_by="epoch desc",
            limit=MAX_TODAY_FIXES,
        ) or []
        for key, fixes in _group_fixes(rows).items():
            entry = counters.setdefault(key, {"delivered": 0, "failed": 0, "distance_m": 0})
            entry["distance_m"] = int(round(route_read.summarise_track(fixes)["distance_m"]))
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: live board today distance failed")

    _cache_set(cache_key, {"|".join(k): v for k, v in counters.items()}, TODAY_CACHE_SEC)
    return counters


def _group_fixes(rows: Sequence[Dict[str, Any]]) -> Dict[CourierKey, List[Dict[str, Any]]]:
    grouped: Dict[CourierKey, List[Dict[str, Any]]] = {}
    for row in reversed(list(rows)):  # rows arrive newest first
        key = (str(row.get("party_type") or ""), str(row.get("party") or ""))
        try:
            grouped.setdefault(key, []).append(track_points.row_to_fix(row))
        except Exception:
            continue
    return grouped


def _fence(key: CourierKey) -> Optional[Dict[str, float]]:
    """Branch geofence, cached per courier (a Shift Assignment does not change by the minute)."""
    cache_key = f"jarz_courier:live:fence:{key[0]}:{key[1]}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached or None
    try:
        fence = stop_events.branch_geofence(key[0], key[1])
    except Exception:
        return None
    _cache_set(cache_key, fence or {}, FENCE_CACHE_SEC)
    return fence


# ─────────────────────────────────────────────────────────────────────────────
# Small helpers
# ─────────────────────────────────────────────────────────────────────────────

def _safe(func: Callable[..., Any], default: Any, label: str, *args: Any) -> Any:
    try:
        return func(*args)
    except Exception:
        frappe.log_error(frappe.get_traceback(), f"jarz_courier: live board {label} failed")
        return default


def _cache_get(key: str) -> Optional[Any]:
    try:
        raw = location_cache._cache().get_value(key, expires=True)
    except Exception:
        return None
    if raw in (None, ""):
        return None
    try:
        return json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except Exception:
        return None


def _cache_set(key: str, value: Any, ttl: int) -> None:
    try:
        location_cache._cache().set_value(key, json.dumps(value, default=str), expires_in_sec=ttl)
    except Exception:
        pass


def _short_address(address: Dict[str, Any]) -> str:
    parts = [str(address.get(k) or "").strip() for k in ("address_line1", "city")]
    return ", ".join(p for p in parts if p)


def _str_or_none(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    return str(value)[:19]


def _num(value: Any) -> Optional[float]:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None

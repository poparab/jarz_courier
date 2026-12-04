"""Route history for managers: one courier's day on a map, and the fleet's day in a table.

Read-only and **database-only**. Everything here comes from ``Courier Track Point``
plus tables that already exist (Courier Stop Event, Courier Anomaly, Sales Invoice,
Invoice State Log); nothing touches Redis, so it answers for yesterday and for last
month as well as for the last hour, and costs the ingest path nothing.

The measurements deliberately reuse ``geo_track`` — the same noise filter, the same
haversine, the same idle segmentation — so the distance on the screen is the number
the run-close polyline would have produced, and a stop on the map is the same
object an Excessive Idle finding is raised from, just at a lower display threshold.

Branch scope is the caller's job (``api/tracking``); every function here takes the
already-validated branch list and never widens it.
"""

from __future__ import annotations

import datetime
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

import frappe
from frappe.utils import get_datetime, getdate, now_datetime

from jarz_courier.constants import (
    DOCTYPES,
    INVOICE_STATE,
    QUERY_LIMITS,
    TRACK,
)
from jarz_courier.services import geo_track, run_sheet, stop_events, track_points

_TS_FORMAT = "%Y-%m-%d %H:%M:%S"


# ─────────────────────────────────────────────────────────────────────────────
# Pure measurements — no frappe, trivially testable
# ─────────────────────────────────────────────────────────────────────────────

def summarise_track(fixes: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Distance, first/last fix and moving / stationary / gap seconds.

    * ``distance_m`` — ``geo_track.filter_fixes`` (accuracy, speed and jitter filter),
      the same figure a closed run stores.
    * Time is accumulated over each hop between consecutive fixes: **moving** when the
      implied speed is at least ``TRACK.MOVING_SPEED_MPS``, **stationary** below it,
      and **gap** when the hop is longer than ``TRACK.GAP_SECONDS`` (a silence is not
      evidence of either). A teleport (``inf`` speed) is counted as neither.
    """
    usable = [f for f in fixes or [] if geo_track.is_valid_coordinate(f.get("lat"), f.get("lng"))]
    moving = stationary = gap = 0.0
    for previous, current in zip(usable, usable[1:]):
        dt = float(current.get("epoch") or 0) - float(previous.get("epoch") or 0)
        if dt <= 0:
            continue
        if dt > TRACK.GAP_SECONDS:
            gap += dt
            continue
        distance = geo_track.distance_between(previous, current)
        if distance is None:
            continue
        speed = distance / dt
        if speed > geo_track.MAX_SPEED_KMH / 3.6:
            continue
        if speed >= TRACK.MOVING_SPEED_MPS:
            moving += dt
        else:
            stationary += dt

    return {
        "distance_m": round(geo_track.filter_fixes(usable)["distance_m"], 1),
        "point_count": len(usable),
        "first_epoch": float(usable[0]["epoch"]) if usable else None,
        "last_epoch": float(usable[-1]["epoch"]) if usable else None,
        "moving_seconds": int(round(moving)),
        "stationary_seconds": int(round(stationary)),
        "gap_seconds": int(round(gap)),
    }


def classify_stop(
    stop: Dict[str, Any],
    *,
    fence: Optional[Dict[str, float]],
    order_pins: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """``{"kind": "branch" | "customer" | "other", "invoice": name | None}`` for a stop.

    Branch wins over customer: a courier standing in the branch car park is waiting
    for dispatch even if an address pin happens to be a few metres away. ``order_pins``
    is ``[{"invoice", "lat", "lng"}, ...]``; the nearest pin within
    ``TRACK.CUSTOMER_STOP_RADIUS_M`` is the stop's customer.
    """
    lat, lng = stop["lat"], stop["lng"]
    if fence and geo_track.is_valid_coordinate(fence.get("latitude"), fence.get("longitude")):
        inside = geo_track.haversine_m(
            float(lat), float(lng), float(fence["latitude"]), float(fence["longitude"])
        ) <= float(fence.get("radius_m") or 0)
        if inside:
            return {"kind": "branch", "invoice": None}

    best: Optional[Tuple[float, str]] = None
    for pin in order_pins or []:
        if not geo_track.is_valid_coordinate(pin.get("lat"), pin.get("lng")):
            continue
        distance = geo_track.haversine_m(float(lat), float(lng), float(pin["lat"]), float(pin["lng"]))
        if distance <= TRACK.CUSTOMER_STOP_RADIUS_M and (best is None or distance < best[0]):
            best = (distance, str(pin.get("invoice") or ""))
    if best:
        return {"kind": "customer", "invoice": best[1] or None}
    return {"kind": "other", "invoice": None}


def build_stops(
    fixes: Sequence[Dict[str, Any]],
    *,
    fence: Optional[Dict[str, float]],
    order_pins: Sequence[Dict[str, Any]],
    epoch_to_iso,
) -> List[Dict[str, Any]]:
    """Display stops: stationary >= ``STOP_MIN_SECONDS`` inside ``STOP_RADIUS_M``.

    ``geo_track.idle_segments`` includes the unterminated tail, so a courier who is
    standing somewhere right now appears as a stop with ``ongoing = True``.
    """
    segments = geo_track.idle_segments(
        fixes, min_seconds=TRACK.STOP_MIN_SECONDS, radius_m=TRACK.STOP_RADIUS_M
    )
    last_epoch = float(fixes[-1]["epoch"]) if fixes else None
    stops: List[Dict[str, Any]] = []
    for segment in segments:
        verdict = classify_stop(segment, fence=fence, order_pins=order_pins)
        stops.append(
            {
                "start": epoch_to_iso(segment["from_epoch"]),
                "end": epoch_to_iso(segment["to_epoch"]),
                "minutes": round(segment["seconds"] / 60.0, 1),
                "lat": segment["lat"],
                "lng": segment["lng"],
                "kind": verdict["kind"],
                "invoice": verdict["invoice"],
                "ongoing": bool(last_epoch is not None and segment["to_epoch"] >= last_epoch),
            }
        )
    return stops


def iso(value: Any) -> Optional[str]:
    """Any datetime-ish → ``YYYY-MM-DDTHH:MM:SS`` (site-local, no offset), or None."""
    if value in (None, ""):
        return None
    try:
        stamp = value if isinstance(value, datetime.datetime) else get_datetime(value)
        return stamp.replace(microsecond=0, tzinfo=None).isoformat()
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Scope helpers
# ─────────────────────────────────────────────────────────────────────────────

def window_for_day(day: Any) -> Tuple[datetime.datetime, datetime.datetime]:
    return track_points.day_bounds(day)


def load_run_window(run_name: str) -> Optional[Dict[str, Any]]:
    """The run row and its time window ``[started_on, ended_on or now)``."""
    row = frappe.db.get_value(
        DOCTYPES.COURIER_RUN,
        run_name,
        ["name", "party_type", "party", "branch", "status", "started_on", "ended_on"],
        as_dict=True,
    )
    if not row:
        return None
    start = get_datetime(row["started_on"])
    end = get_datetime(row["ended_on"]) if row.get("ended_on") else now_datetime()
    # +1 s so a fix stamped at the exact close instant is inside the half-open window.
    row["window"] = (start, end + datetime.timedelta(seconds=1))
    return row


def courier_branches_in_window(
    party_type: str, party: str, start: Any, end: Any
) -> List[str]:
    """Branches this courier has track points for inside the window."""
    try:
        rows = frappe.get_all(
            DOCTYPES.COURIER_TRACK_POINT,
            filters=[
                ["party_type", "=", party_type],
                ["party", "=", party],
                ["recorded_at", ">=", start],
                ["recorded_at", "<", end],
            ],
            fields=["branch"],
            group_by="branch",
            limit=20,
        ) or []
    except Exception:
        return []
    return [str(r["branch"]) for r in rows if r.get("branch")]


# ─────────────────────────────────────────────────────────────────────────────
# Orders
# ─────────────────────────────────────────────────────────────────────────────

_BASE_INVOICE_FIELDS = (
    "name",
    "customer",
    "customer_name",
    "posting_date",
    "creation",
    "pos_profile",
    "custom_kanban_profile",
    "custom_sales_invoice_state",
    "custom_courier_party_type",
    "custom_courier_party",
    "shipping_address_name",
    "customer_address",
)
_OPTIONAL_INVOICE_FIELDS = (
    "custom_accepted_on",
    "custom_arrived_at",
    "custom_delivered_at",
    "custom_leg_started_at",
    "custom_leg_ended_at",
    "custom_delivery_failure_reason",
    "custom_delivery_latitude",
    "custom_delivery_longitude",
)


def invoice_fields() -> List[str]:
    """Base fields plus whichever optional ones this site's Sales Invoice has."""
    fields = list(_BASE_INVOICE_FIELDS)
    try:
        meta = frappe.get_meta("Sales Invoice")
    except Exception:
        return fields
    for fieldname in _OPTIONAL_INVOICE_FIELDS:
        try:
            if meta.get_field(fieldname):
                fields.append(fieldname)
        except Exception:
            continue
    return fields


def invoice_time_filters(fields: Sequence[str], start: datetime.datetime, end: datetime.datetime):
    """``or_filters`` selecting invoices a courier carried inside ``[start, end)``.

    Posted that day, or delivered / dispatched / finished a leg inside the window —
    an order posted at 23:50 and delivered at 00:20 belongs to both days' routes.
    """
    last_day = getdate(end - datetime.timedelta(seconds=1))
    or_filters: List[List[Any]] = [["posting_date", "between", [getdate(start), last_day]]]
    for fieldname in ("custom_delivered_at", "custom_leg_started_at", "custom_leg_ended_at"):
        if fieldname in fields:
            # Inclusive upper bound is fine: ``invoice_in_window`` trims to the
            # half-open interval, and a bounded ``between`` keeps a past date from
            # pulling in every later order the courier ever carried.
            or_filters.append([fieldname, "between", [start, end]])
    return or_filters


def load_courier_invoices(
    party_type: str,
    party: str,
    start: datetime.datetime,
    end: datetime.datetime,
    *,
    branches: Sequence[str],
) -> List[Dict[str, Any]]:
    """Submitted invoices assigned to this courier that touch the window. Never raises."""
    fields = invoice_fields()
    try:
        rows = frappe.get_all(
            "Sales Invoice",
            filters={
                "docstatus": 1,
                "custom_courier_party_type": party_type,
                "custom_courier_party": party,
                "custom_kanban_profile": ["in", list(branches)],
            },
            or_filters=invoice_time_filters(fields, start, end),
            fields=fields,
            order_by="creation asc",
            limit=QUERY_LIMITS.ROUTE_ORDERS * 3,
        ) or []
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: route invoice lookup failed")
        return []
    kept = [r for r in rows if invoice_in_window(r, start, end)]
    return kept[: QUERY_LIMITS.ROUTE_ORDERS]


def invoice_in_window(row: Dict[str, Any], start: datetime.datetime, end: datetime.datetime) -> bool:
    """The Python half of :func:`invoice_time_filters`: trims its inclusive ``between``."""
    for fieldname in ("custom_delivered_at", "custom_leg_started_at", "custom_leg_ended_at"):
        value = row.get(fieldname)
        if value:
            try:
                if start <= get_datetime(value) < end:
                    return True
            except Exception:
                continue
    posted = row.get("posting_date")
    if posted:
        try:
            return getdate(start) <= getdate(posted) <= getdate(end - datetime.timedelta(seconds=1))
        except Exception:
            return False
    return False


def order_pins(invoices: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Invoice name → ``{lat, lng}`` of its delivery address pin, where there is one."""
    try:
        by_address = run_sheet.load_address_pins(invoices)
    except Exception:
        by_address = {}
    pins: Dict[str, Dict[str, Any]] = {}
    for row in invoices:
        address = row.get("shipping_address_name") or row.get("customer_address") or ""
        pin = by_address.get(address) or {}
        if geo_track.is_valid_coordinate(pin.get("latitude"), pin.get("longitude")):
            pins[row["name"]] = {"lat": float(pin["latitude"]), "lng": float(pin["longitude"])}
    return pins


def order_stages(invoice: Dict[str, Any]) -> Dict[str, str]:
    """Stage timestamps for one invoice, via the order-timeline reader.

    Reuses ``api.timeline._build_events`` (state log + stop events + invoice stamps)
    instead of a second copy of that SQL. Imported lazily because ``api.timeline``
    imports ``api.tracking``, which imports this module's caller.
    """
    from jarz_courier.api import timeline

    try:
        events = timeline._build_events(invoice["name"], invoice)
    except Exception:
        return {}
    return {e["key"]: e["at"] for e in events}


# ─────────────────────────────────────────────────────────────────────────────
# Route
# ─────────────────────────────────────────────────────────────────────────────

def build_route(
    *,
    party_type: str,
    party: str,
    start: datetime.datetime,
    end: datetime.datetime,
    branches: Sequence[str],
    run: Optional[str] = None,
) -> Dict[str, Any]:
    """The full route payload for one courier over ``[start, end)``.

    ``branches`` is the caller's validated scope and filters every query, so a
    courier who worked two branches shows a manager only the part inside theirs.
    """
    from jarz_courier.services import tracking  # lazy: tracking imports anomaly -> stop_events

    filters = [
        ["party_type", "=", party_type],
        ["party", "=", party],
        ["recorded_at", ">=", start],
        ["recorded_at", "<", end],
        ["branch", "in", list(branches)],
    ]
    if run:
        filters.append(["run", "=", run])
    fixes = track_points.load_fixes(
        filters=filters, limit=QUERY_LIMITS.SUMMARY_POINTS, include_mocked=False
    )
    totals = summarise_track(fixes)

    invoices = load_courier_invoices(party_type, party, start, end, branches=branches)
    pins = order_pins(invoices)
    pin_list = [{"invoice": name, **pin} for name, pin in pins.items()]
    fence = _fence(party_type, party)

    def epoch_to_iso(epoch: Any) -> Optional[str]:
        return iso(tracking._epoch_to_site_datetime_string(float(epoch)))

    points = [
        {
            "t": iso(f.get("ts")),
            "lat": round(f["lat"], 6),
            "lng": round(f["lng"], 6),
            "acc": round(f.get("accuracy") or 0.0, 1),
            "speed": round(f["speed"], 2) if f.get("speed") is not None else None,
            "mocked": 0,
        }
        for f in track_points.thin(fixes, QUERY_LIMITS.ROUTE_POINTS)
    ]

    orders = []
    for row in invoices:
        pin = pins.get(row["name"]) or {}
        orders.append(
            {
                "invoice": row["name"],
                "customer": row.get("customer_name") or row.get("customer"),
                "state": row.get("custom_sales_invoice_state"),
                "lat": pin.get("lat"),
                "lng": pin.get("lng"),
                "failure_reason": row.get("custom_delivery_failure_reason") or None,
                "stages": order_stages(row),
            }
        )

    return {
        "party_type": party_type,
        "party": party,
        "run": run,
        "from": iso(start),
        "to": iso(end),
        "points": points,
        "points_truncated": len(fixes) > QUERY_LIMITS.ROUTE_POINTS,
        "totals": {
            "distance_m": totals["distance_m"],
            "point_count": totals["point_count"],
            "first": epoch_to_iso(totals["first_epoch"]) if totals["first_epoch"] else None,
            "last": epoch_to_iso(totals["last_epoch"]) if totals["last_epoch"] else None,
            "moving_seconds": totals["moving_seconds"],
            "stationary_seconds": totals["stationary_seconds"],
            "gap_seconds": totals["gap_seconds"],
        },
        "stops": build_stops(fixes, fence=fence, order_pins=pin_list, epoch_to_iso=epoch_to_iso),
        "events": _stop_event_rows(party_type, party, start, end),
        "anomalies": _anomaly_rows(party_type, party, start, end, branches),
        "orders": orders,
    }


def _fence(party_type: str, party: str) -> Optional[Dict[str, float]]:
    """Today's branch geofence. For a past day this is *today's* Shift Location, which
    is the same place unless the courier was reassigned — an acceptable approximation
    for a display label, and the reason ``kind = branch`` is a guess, not a verdict."""
    try:
        return stop_events.branch_geofence(party_type, party)
    except Exception:
        return None


def _stop_event_rows(party_type: str, party: str, start: Any, end: Any) -> List[Dict[str, Any]]:
    try:
        rows = frappe.get_all(
            DOCTYPES.COURIER_STOP_EVENT,
            filters=[
                ["party_type", "=", party_type],
                ["party", "=", party],
                ["at", ">=", start],
                ["at", "<", end],
            ],
            fields=["invoice", "event", "at", "latitude", "longitude", "source"],
            order_by="at asc",
            limit=QUERY_LIMITS.ROUTE_EVENTS,
        ) or []
    except Exception:
        return []
    return [{**r, "at": iso(r.get("at"))} for r in rows]


def _anomaly_rows(
    party_type: str, party: str, start: Any, end: Any, branches: Sequence[str]
) -> List[Dict[str, Any]]:
    try:
        rows = frappe.get_all(
            DOCTYPES.COURIER_ANOMALY,
            filters=[
                ["party_type", "=", party_type],
                ["party", "=", party],
                ["detected_on", ">=", start],
                ["detected_on", "<", end],
            ],
            or_filters=[["branch", "in", list(branches)], ["branch", "is", "not set"]],
            fields=[
                "name",
                "anomaly_type",
                "severity",
                "status",
                "reason",
                "detected_on",
                "latitude",
                "longitude",
                "sales_invoice",
            ],
            order_by="detected_on asc",
            limit=QUERY_LIMITS.ROUTE_EVENTS,
        ) or []
    except Exception:
        return []
    return [{**r, "detected_on": iso(r.get("detected_on"))} for r in rows]


# ─────────────────────────────────────────────────────────────────────────────
# Day summary
# ─────────────────────────────────────────────────────────────────────────────

def count_orders(invoices: Sequence[Dict[str, Any]], *, day: Any) -> Dict[str, int]:
    """``delivered`` / ``failed`` / ``out`` for one courier's invoices on *day*.

    * delivered — state Delivered and stamped delivered on that day;
    * failed — a failure reason is recorded, the leg ended that day and it did not end
      Delivered;
    * out — still Out for Delivery and posted that day.
    """
    target = getdate(day)
    counts = {"delivered": 0, "failed": 0, "out": 0}
    for row in invoices:
        state = row.get("custom_sales_invoice_state")
        delivered_at = row.get("custom_delivered_at")
        if state == INVOICE_STATE.DELIVERED and delivered_at and _same_day(delivered_at, target):
            counts["delivered"] += 1
        elif row.get("custom_delivery_failure_reason") and state != INVOICE_STATE.DELIVERED:
            ended = row.get("custom_leg_ended_at")
            if ended and _same_day(ended, target):
                counts["failed"] += 1
        elif state == INVOICE_STATE.OUT_FOR_DELIVERY and row.get("posting_date") and _same_day(
            row["posting_date"], target
        ):
            counts["out"] += 1
    return counts


def _same_day(value: Any, target: datetime.date) -> bool:
    try:
        return getdate(value) == target
    except Exception:
        return False


def build_day_summary(*, day: Any, branches: Sequence[str]) -> Dict[str, Any]:
    """One row per courier active on *day* across *branches*."""
    from jarz_courier.services import tracking  # lazy, see build_route

    start, end = window_for_day(day)
    branch_list = list(branches)
    if not branch_list:
        return {"date": str(getdate(day)), "couriers": []}

    couriers: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def entry(party_type: str, party: str, branch: Optional[str]) -> Dict[str, Any]:
        row = couriers.setdefault(
            (party_type, party),
            {
                "party_type": party_type,
                "party": party,
                "branch": branch,
                "courier_name": party,
                "orders": {"delivered": 0, "failed": 0, "out": 0},
                "distance_m": 0.0,
                "first_ping": None,
                "last_ping": None,
                "moving_minutes": 0.0,
                "stationary_minutes": 0.0,
                "anomalies": {},
            },
        )
        if branch and not row.get("branch"):
            row["branch"] = branch
        return row

    # Who was tracked.
    try:
        tracked = frappe.get_all(
            DOCTYPES.COURIER_TRACK_POINT,
            filters=[
                ["branch", "in", branch_list],
                ["recorded_at", ">=", start],
                ["recorded_at", "<", end],
            ],
            fields=["party_type", "party", "branch"],
            group_by="party_type, party, branch",
            limit=QUERY_LIMITS.SUMMARY_COURIERS,
        ) or []
    except Exception:
        tracked = []
    for r in tracked:
        entry(r["party_type"], r["party"], r.get("branch"))

    # Who carried orders (may include a courier with no GPS at all — worth showing).
    fields = invoice_fields()
    try:
        invoices = frappe.get_all(
            "Sales Invoice",
            filters={
                "docstatus": 1,
                "custom_courier_party": ["is", "set"],
                "custom_kanban_profile": ["in", branch_list],
            },
            or_filters=invoice_time_filters(fields, start, end),
            fields=fields,
            limit=QUERY_LIMITS.SUMMARY_POINTS,
        ) or []
    except Exception:
        invoices = []
    invoices = [r for r in invoices if invoice_in_window(r, start, end)]
    by_courier: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for r in invoices:
        key = (r.get("custom_courier_party_type") or "", r.get("custom_courier_party") or "")
        if key[1]:
            by_courier.setdefault(key, []).append(r)
            if len(couriers) < QUERY_LIMITS.SUMMARY_COURIERS or key in couriers:
                entry(key[0], key[1], r.get("custom_kanban_profile"))

    for key, row in couriers.items():
        row["orders"] = count_orders(by_courier.get(key, []), day=day)
        fixes = track_points.load_fixes(
            filters=[
                ["party_type", "=", key[0]],
                ["party", "=", key[1]],
                ["recorded_at", ">=", start],
                ["recorded_at", "<", end],
                ["branch", "in", branch_list],
            ],
            limit=QUERY_LIMITS.SUMMARY_POINTS,
        )
        totals = summarise_track(fixes)
        row["distance_m"] = totals["distance_m"]
        row["moving_minutes"] = round(totals["moving_seconds"] / 60.0, 1)
        row["stationary_minutes"] = round(totals["stationary_seconds"] / 60.0, 1)
        if totals["first_epoch"]:
            row["first_ping"] = iso(tracking._epoch_to_site_datetime_string(totals["first_epoch"]))
            row["last_ping"] = iso(tracking._epoch_to_site_datetime_string(totals["last_epoch"]))

    _attach_anomaly_counts(couriers, start, end, branch_list)
    _attach_names(couriers)

    ordered = sorted(couriers.values(), key=lambda r: (str(r.get("courier_name") or ""), r["party"]))
    return {"date": str(getdate(day)), "couriers": ordered}


def _attach_anomaly_counts(
    couriers: Dict[Tuple[str, str], Dict[str, Any]], start: Any, end: Any, branches: Sequence[str]
) -> None:
    if not couriers:
        return
    try:
        rows = frappe.get_all(
            DOCTYPES.COURIER_ANOMALY,
            filters=[
                ["detected_on", ">=", start],
                ["detected_on", "<", end],
                ["branch", "in", list(branches)],
            ],
            fields=["party_type", "party", "anomaly_type"],
            limit=QUERY_LIMITS.SUMMARY_POINTS,
        ) or []
    except Exception:
        return
    counters: Dict[Tuple[str, str], Counter] = {}
    for r in rows:
        counters.setdefault((r.get("party_type") or "", r.get("party") or ""), Counter())[
            r.get("anomaly_type") or ""
        ] += 1
    for key, counter in counters.items():
        if key in couriers:
            couriers[key]["anomalies"] = dict(counter)


def _attach_names(couriers: Dict[Tuple[str, str], Dict[str, Any]]) -> None:
    employees = sorted(p for (t, p) in couriers if t == "Employee")
    if not employees:
        return
    try:
        rows = frappe.get_all(
            "Employee",
            filters={"name": ["in", employees]},
            fields=["name", "employee_name"],
            limit_page_length=0,
        ) or []
    except Exception:
        return
    for r in rows:
        key = ("Employee", r["name"])
        if key in couriers and r.get("employee_name"):
            couriers[key]["courier_name"] = r["employee_name"]

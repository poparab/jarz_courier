"""Durable GPS history: ``Courier Track Point`` writes, reads and retention.

Why this exists next to the Redis trail
---------------------------------------
``location_cache`` keeps the live trail for 12 hours and ``courier_run.close_run``
condenses it into ONE polyline with no timestamps and then drops it. That is right
for the hot path and wrong for the questions the owner now asks: *where did this
courier go at 14:10, where did he stop, how long did he wait at the branch*. Those
need the time axis the polyline throws away, and — later — enough history to learn
which courier is fastest to which area. So every normalised fix is also written
here, in bulk, with the handset's own timestamp.

Cost discipline
---------------
Ingest runs every few seconds per courier on a CPU-tight host, so :func:`persist`
is **one multi-row ``INSERT IGNORE`` per batch**: no ``get_doc``, no hooks, no
read-before-write. The unique ``(party_type, party, epoch)`` index is what makes a
replayed offline queue a no-op instead of a duplicate. It never raises: a failed
history write must not cost the courier the live position that is already stored.

Mocked fixes
------------
They are stored (``is_mocked = 1``) — the record of *attempted* spoofing is evidence
— but every reader here excludes them by default, preserving the ingest rule that a
mocked fix never becomes a position, a distance or a stop.
"""

from __future__ import annotations

import datetime
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

import frappe
from frappe.utils import add_to_date, now, now_datetime

from jarz_courier.constants import DOCTYPES, QUERY_LIMITS, TRACK

DOCTYPE = DOCTYPES.COURIER_TRACK_POINT

#: Columns written by :func:`persist`. ``name`` and the standard audit columns are
#: set by hand because ``bulk_insert`` bypasses ``Document.insert`` (and with it
#: ``autoname``).
_STANDARD_COLUMNS = ("name", "creation", "modified", "modified_by", "owner", "docstatus", "idx")
_DATA_COLUMNS = (
    "run",
    "party_type",
    "party",
    "branch",
    "recorded_at",
    "epoch",
    "latitude",
    "longitude",
    "accuracy_m",
    "speed_mps",
    "heading",
    "is_mocked",
    "source",
)

#: Rows per INSERT. Matches ``QUERY_LIMITS.PINGS_PER_BATCH`` so a full offline-queue
#: flush is still one statement.
_INSERT_CHUNK = QUERY_LIMITS.PINGS_PER_BATCH


def _logger():
    log = frappe.logger("jarz_courier")
    try:
        log.setLevel(logging.INFO)
    except Exception:
        pass
    return log


# ─────────────────────────────────────────────────────────────────────────────
# Write
# ─────────────────────────────────────────────────────────────────────────────

def build_rows(
    fixes: Sequence[Dict[str, Any]],
    *,
    recorded_at_for,
    source: str = "",
    stamp: Optional[str] = None,
    owner: str = "Administrator",
) -> List[Tuple[Any, ...]]:
    """Normalised fixes → value tuples in ``_STANDARD_COLUMNS + _DATA_COLUMNS`` order.

    Pure apart from ``frappe.generate_hash`` (row names), so it is unit-testable.
    ``recorded_at_for`` converts an epoch to the site-local datetime string; it is
    injected rather than imported because the converter lives in ``services.tracking``
    and importing it here would close an import cycle.

    A fix with no usable whole-second epoch is skipped: without it the unique key is
    meaningless and the row could never be deduplicated.
    """
    stamp = stamp or now()
    rows: List[Tuple[Any, ...]] = []
    for fix in fixes or []:
        try:
            epoch = int(float(fix.get("epoch")))
        except (TypeError, ValueError):
            continue
        rows.append(
            (
                frappe.generate_hash(length=10),
                stamp,
                stamp,
                owner,
                owner,
                0,
                0,
                fix.get("run"),
                fix.get("party_type"),
                fix.get("party"),
                fix.get("branch"),
                recorded_at_for(epoch) or fix.get("ts"),
                epoch,
                float(fix.get("lat")),
                float(fix.get("lng")),
                _num(fix.get("accuracy")),
                _num(fix.get("speed")),
                _num(fix.get("heading")),
                1 if fix.get("is_mocked") else 0,
                str(source or "")[:20],
            )
        )
    return rows


def persist(
    fixes: Sequence[Dict[str, Any]], *, recorded_at_for, source: str = ""
) -> int:
    """Write one ingest batch. Returns the rows submitted; **never raises**.

    ``frappe.db.bulk_insert(doctype, fields, values, ignore_duplicates=True)`` — in
    v16 the signature is ``(doctype, fields, values, ignore_duplicates=False, *,
    chunk_size=1000)`` and ``ignore_duplicates`` becomes ``INSERT IGNORE`` on
    MariaDB, which is what turns the unique key into replay-safety.

    The submitted count is not the inserted count (duplicates are silently ignored);
    ``bulk_insert`` returns nothing, and a follow-up ``COUNT`` would cost more than
    the insert it measures.
    """
    try:
        rows = build_rows(fixes, recorded_at_for=recorded_at_for, source=source)
        if not rows:
            return 0
        frappe.db.bulk_insert(
            DOCTYPE,
            list(_STANDARD_COLUMNS + _DATA_COLUMNS),
            rows,
            ignore_duplicates=True,
            chunk_size=_INSERT_CHUNK,
        )
        return len(rows)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: track point insert failed")
        return 0


# ─────────────────────────────────────────────────────────────────────────────
# Read
# ─────────────────────────────────────────────────────────────────────────────

_READ_FIELDS = [
    "epoch",
    "recorded_at",
    "latitude",
    "longitude",
    "accuracy_m",
    "speed_mps",
    "heading",
    "is_mocked",
    "run",
]


def row_to_fix(row: Dict[str, Any]) -> Dict[str, Any]:
    """A DB row → the fix shape every ``geo_track`` function consumes.

    ``speed`` of 0 becomes ``None``. The column is a Float (``NOT NULL DEFAULT 0``)
    so "the handset sent no speed" and "stationary" both read 0; handing the 0 to
    ``geo_track.speeding_events`` would stop it falling back to the implied speed
    between two fixes, and a courier on a handset without a Doppler speed could never
    be flagged. A genuine 0 costs nothing: the implied speed of a parked phone is ~0.
    """
    speed = row.get("speed_mps")
    try:
        speed = float(speed) if speed not in (None, "") and float(speed) > 0 else None
    except (TypeError, ValueError):
        speed = None
    return {
        "lat": float(row["latitude"]),
        "lng": float(row["longitude"]),
        "epoch": float(row["epoch"]),
        "ts": row.get("recorded_at"),
        "accuracy": float(row.get("accuracy_m") or 0.0),
        "speed": speed,
        "heading": row.get("heading"),
        "is_mocked": 1 if row.get("is_mocked") else 0,
        "run": row.get("run"),
    }


def load_fixes(
    *,
    filters: Sequence[Sequence[Any]],
    limit: int,
    include_mocked: bool = False,
) -> List[Dict[str, Any]]:
    """Fixes matching *filters*, oldest first, as ``geo_track`` fixes. Never raises.

    Fetched newest-first and reversed so that, when the cap bites, what is kept is the
    **end** of the window — for live detection the current stretch is the whole point.
    """
    query = [list(f) for f in filters]
    if not include_mocked:
        query.append(["is_mocked", "=", 0])
    try:
        rows = frappe.get_all(
            DOCTYPE,
            filters=query,
            fields=_READ_FIELDS,
            order_by="epoch desc",
            limit=int(limit),
        ) or []
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: track point read failed")
        return []
    rows.reverse()
    return [row_to_fix(r) for r in rows]


def load_run_fixes(run: str, *, limit: int = QUERY_LIMITS.LIVE_FIXES_PER_RUN) -> List[Dict[str, Any]]:
    if not run:
        return []
    return load_fixes(filters=[["run", "=", run]], limit=limit)


def load_courier_window(
    party_type: str,
    party: str,
    start: Any,
    end: Any,
    *,
    limit: int = QUERY_LIMITS.SUMMARY_POINTS,
    include_mocked: bool = False,
) -> List[Dict[str, Any]]:
    """One courier's fixes whose ``recorded_at`` lies in ``[start, end)``."""
    if not (party_type and party):
        return []
    return load_fixes(
        # Two explicit conditions, not ``between``: for a Datetime field Frappe's
        # ``between`` stretches a date-only upper bound to end-of-day, and the
        # half-open interval here is exact on purpose.
        filters=[
            ["party_type", "=", party_type],
            ["party", "=", party],
            ["recorded_at", ">=", start],
            ["recorded_at", "<", end],
        ],
        limit=limit,
        include_mocked=include_mocked,
    )


def thin(fixes: Sequence[Dict[str, Any]], cap: int) -> List[Dict[str, Any]]:
    """At most *cap* fixes, evenly sampled, always keeping the first and the last.

    Thinning rather than truncating keeps the route spanning the whole day when a
    courier somehow exceeds the cap (a 1 s tracker left running).
    """
    items = list(fixes or [])
    if cap <= 1 or len(items) <= cap:
        return items
    step = (len(items) - 1) / float(cap - 1)
    picked = [items[int(round(i * step))] for i in range(cap)]
    picked[-1] = items[-1]
    return picked


# ─────────────────────────────────────────────────────────────────────────────
# Retention
# ─────────────────────────────────────────────────────────────────────────────

def purge_expired(*, days: int = TRACK.RETENTION_DAYS) -> Dict[str, Any]:
    """Delete points older than *days*, in bounded batches. **Never raises.**

    ``DELETE ... LIMIT`` batches (not one huge delete) keep each statement short so
    it does not hold row locks against the ingest path or balloon the binlog. At most
    ``TRACK_PURGE_BATCHES`` batches run per call: a backlog (first run after a long
    outage) drains over a few daily runs rather than in one long job; nothing is lost
    by it, the rows are merely a little older than the nominal retention.
    """
    deleted = 0
    batches = 0
    try:
        cutoff = add_to_date(now_datetime(), days=-int(days))
        for _batch in range(QUERY_LIMITS.TRACK_PURGE_BATCHES):
            names = frappe.get_all(
                DOCTYPE,
                filters={"recorded_at": ["<", cutoff]},
                pluck="name",
                limit=QUERY_LIMITS.TRACK_PURGE_BATCH,
            ) or []
            if not names:
                break
            frappe.db.delete(DOCTYPE, {"name": ["in", names]})
            frappe.db.commit()
            deleted += len(names)
            batches += 1
            if len(names) < QUERY_LIMITS.TRACK_PURGE_BATCH:
                break
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: track point purge failed")
    _logger().info(f"jarz_courier: purged {deleted} track point(s) in {batches} batch(es)")
    return {"deleted": deleted, "batches": batches}


def scheduled_purge() -> Dict[str, Any]:
    """Scheduler entry point (daily). Swallows everything."""
    try:
        return purge_expired()
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: scheduled_purge failed")
        return {"deleted": 0, "batches": 0, "error": True}


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _num(value: Any) -> float:
    """A float, with ``None`` as 0.0.

    The Float columns are ``NOT NULL DEFAULT 0``; sending NULL under ``INSERT IGNORE``
    would be silently coerced anyway, so say it explicitly.
    """
    try:
        return float(value) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def day_bounds(day: Any) -> Tuple[datetime.datetime, datetime.datetime]:
    """``[00:00, next 00:00)`` of a site-local day."""
    from frappe.utils import getdate

    start = datetime.datetime.combine(getdate(day), datetime.time.min)
    return start, start + datetime.timedelta(days=1)

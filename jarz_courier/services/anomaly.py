"""Anomaly detection over a courier's own GPS data. **Flags only, never charges.**

COURIER_APP_SPEC B9. Every detector here runs off data this app already collected —
the trail in Redis, ``Delivery Proof`` rows, the Address pins jarz_pos owns. No
routing API, no map matching, no external call, no API key, no per-request cost, and
nothing that stops working when a quota runs out.

The one rule that shapes all of it
----------------------------------
**Do not compute money penalties.** Not "do not apply them" — do not *compute* them.
``Courier Anomaly`` carries no monetary field at all (there is a test asserting that),
so there is nowhere for a number to be parked "just for reference". The reason is
that every finding here is derived from consumer GPS, and consumer GPS is
confidently wrong on a regular basis: a 300 m accuracy fix in a covered market, a
tunnel that eats four minutes of pings, an Android that sleeps the app to save
battery. Each of those produces a finding indistinguishable from misconduct. As long
as a finding is a prompt to ask a question, being wrong costs a conversation. The
moment a number on it could reach a payslip, "ask the courier" silently becomes
"deduct unless they appeal", and the appeal is against a black box.

So each finding carries a severity, the measurement, the threshold it crossed, and a
sentence a manager can read out loud. That is the deliverable.

Thresholds and why they are where they are
------------------------------------------
The numbers below are first-pass and expected to move once there is a week of
production data. They are named constants for exactly that reason. Two of them are
load-bearing rather than arbitrary and are documented at their definition: the
speeding band's upper bound, and the detour ratio's baseline.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

import frappe
from frappe import _
from frappe.utils import add_to_date, flt, now_datetime

from jarz_courier.constants import (
    ANOMALY_STATUS,
    ANOMALY_TYPE,
    DOCTYPES,
    GEO_SOURCE_POS_LINK,
    PROOF_TYPES,
    QUERY_LIMITS,
    RUN_STATUS,
    SEVERITY,
    TRACK,
)
from jarz_courier.services import (
    courier_run,
    geo_track,
    location_cache,
    pos_bridge,
    run_sheet,
    stop_events,
    track_points,
)

DOCTYPE = DOCTYPES.COURIER_ANOMALY

# ─────────────────────────────────────────────────────────────────────────────
# Thresholds
# ─────────────────────────────────────────────────────────────────────────────

#: Detour ratio = actual ridden distance / planned straight-line chain.
#:
#: The denominator is straight-line, so the ratio for a courier who rode the
#: shortest legal route is NOT 1.0 — a road network typically costs 1.2-1.4x the
#: crow-flight distance. That baseline is the reason the medium threshold sits at
#: 1.8 rather than anywhere near 1.0: below it, the number is measuring the street
#: grid, not the courier.
DETOUR_RATIO_MEDIUM = 1.8
DETOUR_RATIO_HIGH = 2.6

#: Below this planned distance the ratio is dominated by GPS error and by where the
#: first fix happened to land, so the run is skipped rather than judged.
DETOUR_MIN_PLANNED_M = 1000.0

#: A stop takes minutes. Twenty of them in a 60 m circle is a break, a queue, or
#: something worth asking about — it is not a delivery.
IDLE_MIN_SECONDS = 20 * 60
IDLE_HIGH_SECONDS = 45 * 60
IDLE_RADIUS_M = 60.0

#: Speeding severity bands, in km/h. The top of the range is capped by
#: ``geo_track.MAX_SPEED_KMH``: anything above that is a bad fix, not riding, and
#: reporting bad fixes as speeding is how a report becomes something nobody opens.
SPEEDING_MEDIUM_KMH = 95.0
SPEEDING_HIGH_KMH = 110.0

#: A gap this long between fixes is worth noticing. It is not proof of anything —
#: an underground car park does it — which is why severity scales with the longest
#: gap rather than the mere existence of one.
PING_GAP_SECONDS = 10 * 60
PING_GAP_MEDIUM_SECONDS = 20 * 60
PING_GAP_HIGH_SECONDS = 45 * 60

#: How far from the Address pin a "Delivered" tap may happen before it is a finding.
#: Widened by the pin's own accuracy when the pin reports one — a pin that is itself
#: only good to 80 m cannot convict anybody of standing 100 m away.
FAR_FROM_PIN_M = 150.0
FAR_FROM_PIN_HIGH_M = 500.0

#: An idle stop this long, this far from every delivered address, is a stop nobody
#: ordered.
UNEXPECTED_STOP_MIN_SECONDS = 15 * 60
UNEXPECTED_STOP_MIN_DISTANCE_M = 250.0

#: Stale-ping watchdog. The alert IS the mitigation: if the courier force-stopped
#: the app, no push, no socket and no server-side trick can wake it, so the only
#: available response is to tell a human that a run went quiet.
STALE_PING_MINUTES = 20
STALE_PING_HIGH_MINUTES = 60
#: After this long with no ping the run is closed as Abandoned so it stops being
#: "open" forever and its polyline gets written while the trail still exists.
STALE_ABANDON_MINUTES = 180

#: Windows the scheduled passes look back over. Generous overlap on purpose — a
#: pass that skipped a run because the scheduler was down for ten minutes would
#: never come back for it. The unique ``dedupe_key`` is what makes overlap free.
PROOF_LOOKBACK_HOURS = 36
RUN_LOOKBACK_HOURS = 48


def _logger():
    log = frappe.logger("jarz_courier")
    try:
        log.setLevel(logging.INFO)
    except Exception:
        pass
    return log


# ─────────────────────────────────────────────────────────────────────────────
# Filing a finding
# ─────────────────────────────────────────────────────────────────────────────

def flag(
    *,
    anomaly_type: str,
    severity: str,
    reason: str,
    party_type: str,
    party: str,
    dedupe_key: str,
    branch: Optional[str] = None,
    run: Optional[str] = None,
    sales_invoice: Optional[str] = None,
    address: Optional[str] = None,
    observed: Optional[float] = None,
    threshold: Optional[float] = None,
    unit: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    accuracy_m: Optional[float] = None,
) -> Dict[str, Any]:
    """Record one finding, at most once per ``dedupe_key``. Never raises.

    Idempotency is the point of ``dedupe_key`` and it is enforced twice: a cheap
    ``exists`` check first, then the doctype's unique index as the real guarantee.
    The check alone loses to two scheduler workers running the same pass; the index
    alone would fill the Error Log with duplicate-entry tracebacks on every overlap.
    """
    key = str(dedupe_key or "").strip()
    if not key:
        _logger().warning("jarz_courier: refusing to file an anomaly with no dedupe key")
        return {"anomaly": None, "created": False, "reason": "missing dedupe key"}

    try:
        existing = frappe.db.exists(DOCTYPE, {"dedupe_key": key})
        if existing:
            return {"anomaly": existing, "created": False, "reason": "already flagged"}

        doc = frappe.new_doc(DOCTYPE)
        doc.anomaly_type = anomaly_type
        doc.severity = severity
        doc.reason = reason
        doc.party_type = party_type
        doc.party = party
        doc.branch = branch
        doc.run = run
        doc.sales_invoice = sales_invoice
        doc.address = address
        doc.observed_value = flt(observed) if observed is not None else None
        doc.threshold_value = flt(threshold) if threshold is not None else None
        doc.unit = unit
        doc.latitude = flt(latitude) if latitude is not None else None
        doc.longitude = flt(longitude) if longitude is not None else None
        doc.accuracy_m = flt(accuracy_m) if accuracy_m is not None else None
        doc.status = ANOMALY_STATUS.OPEN
        doc.detected_on = now_datetime()
        doc.dedupe_key = key
        doc.insert(ignore_permissions=True)

        _logger().info(f"jarz_courier: anomaly {doc.name} {anomaly_type}/{severity} key={key}")
        _push_new_finding(doc)
        return {"anomaly": doc.name, "created": True}
    except frappe.DuplicateEntryError:
        return {"anomaly": None, "created": False, "reason": "already flagged"}
    except Exception:
        frappe.log_error(frappe.get_traceback(), f"jarz_courier: anomaly flag failed ({key})")
        return {"anomaly": None, "created": False, "reason": "error"}


def should_push(anomaly_type: Any, severity: Any) -> bool:
    """Contract F7: push a NEW finding of Medium or worse.

    Stale Ping is excluded because ``watch_stale_pings`` already pushes its own
    ``courier_stale_ping`` for the same event.
    """
    if anomaly_type == ANOMALY_TYPE.STALE_PING:
        return False
    return SEVERITY.RANK.get(str(severity or ""), 0) >= SEVERITY.RANK[SEVERITY.MEDIUM]


def _push_new_finding(doc: Any) -> None:
    """Fan a freshly inserted finding out to the branch's ops. Never raises.

    Deferred to after the transaction commits when Frappe offers the hook: a caller
    that files a finding and then raises (the scan-to-deliver refusal does) has its
    insert rolled back, and a push for a row that no longer exists would send ops to
    an alert they cannot open.
    """
    try:
        if not should_push(doc.anomaly_type, doc.severity):
            return
        from jarz_courier.services import push  # local: push imports pos_bridge too

        def _send() -> None:
            push.notify_anomaly(doc)

        after_commit = getattr(getattr(frappe.db, "after_commit", None), "add", None)
        if callable(after_commit):
            after_commit(_send)
        else:
            _send()
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: anomaly push scheduling failed")


# ─────────────────────────────────────────────────────────────────────────────
# Pure severity decisions — no frappe, trivially testable
# ─────────────────────────────────────────────────────────────────────────────

def detour_ratio(actual_m: Any, planned_m: Any) -> Optional[float]:
    """actual / planned, or None when the question cannot be asked.

    Returns None rather than 0 or inf for a missing planned distance. A detour
    ratio of "infinity" would sort to the top of every report and mean nothing.
    """
    try:
        actual = float(actual_m or 0)
        planned = float(planned_m or 0)
    except (TypeError, ValueError):
        return None
    if planned < DETOUR_MIN_PLANNED_M or actual <= 0:
        return None
    return round(actual / planned, 3)


def detour_severity(ratio: Optional[float]) -> Optional[str]:
    if ratio is None:
        return None
    if ratio >= DETOUR_RATIO_HIGH:
        return SEVERITY.HIGH
    if ratio >= DETOUR_RATIO_MEDIUM:
        return SEVERITY.MEDIUM
    return None


def idle_severity(seconds: float) -> Optional[str]:
    if seconds >= IDLE_HIGH_SECONDS:
        return SEVERITY.HIGH
    if seconds >= IDLE_MIN_SECONDS:
        return SEVERITY.MEDIUM
    return None


def speeding_severity(max_kmh: float) -> Optional[str]:
    if max_kmh > geo_track.MAX_SPEED_KMH:
        # Above the physical plausibility ceiling this is a bad fix, and the noise
        # filter has already discarded it from every distance. Refusing to grade it
        # keeps a tower hand-off out of a conduct report.
        return None
    if max_kmh >= SPEEDING_HIGH_KMH:
        return SEVERITY.HIGH
    if max_kmh >= SPEEDING_MEDIUM_KMH:
        return SEVERITY.MEDIUM
    if max_kmh > geo_track.SPEEDING_LIMIT_KMH:
        return SEVERITY.LOW
    return None


def ping_gap_severity(longest_seconds: float) -> Optional[str]:
    if longest_seconds >= PING_GAP_HIGH_SECONDS:
        return SEVERITY.HIGH
    if longest_seconds >= PING_GAP_MEDIUM_SECONDS:
        return SEVERITY.MEDIUM
    if longest_seconds >= PING_GAP_SECONDS:
        return SEVERITY.LOW
    return None


def pin_distance_allowance(pin_accuracy_m: Any) -> float:
    """How far from the pin counts as "at the pin".

    ``FAR_FROM_PIN_M`` plus the pin's own accuracy radius, but only when that radius
    is a real measurement. ``custom_geo_accuracy_m`` is ``NOT NULL DEFAULT 0``, so a
    stored 0 means "not reported" — reading it as "accurate to 0 m" would widen
    nothing and quietly convict couriers whose customer pin came from a maps link
    that never carried an accuracy at all. The question is asked of jarz_pos
    (contract §3) rather than by comparing the raw number.
    """
    if pos_bridge.accuracy_is_known(pin_accuracy_m):
        try:
            return FAR_FROM_PIN_M + max(0.0, float(pin_accuracy_m))
        except (TypeError, ValueError):
            return FAR_FROM_PIN_M
    return FAR_FROM_PIN_M


def far_from_pin_severity(distance_m: float, allowance_m: float) -> Optional[str]:
    if distance_m <= allowance_m:
        return None
    if distance_m >= FAR_FROM_PIN_HIGH_M + max(0.0, allowance_m - FAR_FROM_PIN_M):
        return SEVERITY.HIGH
    return SEVERITY.MEDIUM


# ─────────────────────────────────────────────────────────────────────────────
# Per-run analysis
# ─────────────────────────────────────────────────────────────────────────────

def analyse_run(run: Dict[str, Any], *, fixes: Optional[Sequence[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Run every trail-based detector over one closed run.

    ``fixes`` is the **raw, unfiltered** trail, and it must be. The jitter filter
    deletes exactly the fixes that prove somebody stood still, so an idle detector
    fed filtered data can only see gaps and has to guess what happened inside them.
    Distance uses the filtered track; behaviour uses the raw one. They are different
    questions and they want different inputs.

    Returns ``{"ok": bool, "findings": [...]}``. ``ok`` is False when a detector
    raised — the caller uses that to keep the trail in Redis for a retry instead of
    deleting the only copy of the evidence.
    """
    findings: List[Dict[str, Any]] = []
    ok = True

    branch = str(run.get("branch") or "")
    party = str(run.get("party") or "")
    if fixes is None:
        fixes = location_cache.read_trail(branch, party)
    raw = list(fixes or [])

    for detector in (
        _detect_detour,
        _detect_mock_gps,
        _detect_idle_and_unexpected_stops,
        _detect_speeding,
        _detect_ping_gaps,
    ):
        try:
            findings.extend(detector(run, raw) or [])
        except Exception:
            ok = False
            frappe.log_error(
                frappe.get_traceback(),
                f"jarz_courier: detector {detector.__name__} failed on {run.get('name')}",
            )

    return {"ok": ok, "findings": findings}


def _detect_detour(run: Dict[str, Any], fixes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Actual ridden distance against the planned straight-line chain.

    Reads the two numbers already stored on the run rather than recomputing them, so
    the flag and the report can never disagree about the distance.
    """
    ratio = detour_ratio(run.get("total_distance_m"), run.get("planned_distance_m"))
    severity = detour_severity(ratio)
    if not severity:
        return []

    actual_km = flt(run.get("total_distance_m")) / 1000.0
    planned_km = flt(run.get("planned_distance_m")) / 1000.0
    result = flag(
        anomaly_type=ANOMALY_TYPE.DETOUR,
        severity=severity,
        reason=_(
            "Rode {0} km against a {1} km planned route through {2} stops "
            "(ratio {3}, flagged above {4})."
        ).format(
            round(actual_km, 2),
            round(planned_km, 2),
            int(run.get("stops_delivered") or 0),
            ratio,
            DETOUR_RATIO_MEDIUM,
        ),
        party_type=run.get("party_type"),
        party=run.get("party"),
        branch=run.get("branch"),
        run=run.get("name"),
        observed=ratio,
        threshold=DETOUR_RATIO_MEDIUM,
        unit="ratio",
        dedupe_key=f"detour::{run.get('name')}",
    )
    return [result] if result.get("created") else []


def _detect_mock_gps(run: Dict[str, Any], fixes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The handset admitted its position came from a mock provider.

    ``mock_ping_count`` is stamped at ingest, not derived here, because a mocked fix
    never enters the trail — that is what "refuse to treat it as a real position"
    means in practice. This detector exists so a run whose mock pings all arrived
    while nobody was looking still produces a finding at close.
    """
    count = int(run.get("mock_ping_count") or 0)
    if count <= 0:
        return []

    result = flag(
        anomaly_type=ANOMALY_TYPE.MOCK_GPS,
        severity=SEVERITY.HIGH,
        reason=_(
            "The handset reported {0} position(s) from a mock location provider during "
            "this run. Mocked fixes are excluded from the distance, so the recorded "
            "route is incomplete rather than wrong."
        ).format(count),
        party_type=run.get("party_type"),
        party=run.get("party"),
        branch=run.get("branch"),
        run=run.get("name"),
        observed=float(count),
        threshold=0.0,
        unit="fixes",
        dedupe_key=f"mock_gps::{run.get('name')}",
    )
    return [result] if result.get("created") else []


def idle_dedupe_key(kind: str, run_name: Any, bucket: int, severity: str) -> str:
    """Stable key for one idle / unexpected-stop finding at one severity.

    ``bucket`` is the segment's start minute, so the key survives every 5-minute tick
    of the live pass even as the segment grows. **Severity is part of the key on
    purpose**: a Medium finding at 20 minutes must not shadow the High one the same
    stop earns at 45, or the escalation (and its fresh push) would be swallowed by the
    "already flagged" check. The run-close pass uses this same function, so a stop the
    live pass already reported at a given severity is not filed twice at close.
    """
    return f"{kind}::{run_name}::{bucket}::{severity}"


def classify_idle_segments(
    segments: Sequence[Dict[str, Any]],
    *,
    customer_points: Sequence[Tuple[Any, Any]],
    fence: Optional[Dict[str, float]] = None,
    holding_orders: bool = False,
) -> List[Dict[str, Any]]:
    """Turn raw stationary segments into findings-to-file. Pure — no frappe, no I/O.

    Per segment, in this order:

    1. **Inside the branch geofence.** With no Out-for-Delivery orders it is the
       courier waiting for the next dispatch — normal, never flagged. With orders in
       hand it is "dispatched but not leaving", which IS worth a flag, filed as an
       idle (not an unexpected stop: the branch is where he is meant to be) and
       labelled as such. No fence (no Shift Location) means no exclusion.
    2. **Far from every known customer** (>= ``UNEXPECTED_STOP_MIN_DISTANCE_M``) → an
       unexpected stop; otherwise a plain idle ("a slow delivery").

    A segment below the idle threshold yields nothing. ``customer_points`` is
    whatever the caller considers a legitimate stopping place: delivered stops at run
    close; delivered plus Out-for-Delivery pins live.
    """
    decisions: List[Dict[str, Any]] = []
    for segment in segments or []:
        severity = idle_severity(segment["seconds"])
        if not severity:
            continue

        minutes = round(segment["seconds"] / 60.0, 1)
        bucket = int(float(segment["from_epoch"]) // 60)
        base = {
            "severity": severity,
            "minutes": minutes,
            "bucket": bucket,
            "lat": segment["lat"],
            "lng": segment["lng"],
            "nearest": None,
            "at_branch": False,
            "holding_orders": bool(holding_orders),
        }

        if fence and geo_track.is_valid_coordinate(fence.get("latitude"), fence.get("longitude")):
            inside = (
                geo_track.haversine_m(
                    float(segment["lat"]),
                    float(segment["lng"]),
                    float(fence["latitude"]),
                    float(fence["longitude"]),
                )
                <= float(fence.get("radius_m") or 0)
            )
            if inside:
                if not holding_orders:
                    continue
                decisions.append({**base, "kind": "idle", "at_branch": True})
                continue

        nearest = geo_track.nearest_distance_m(segment["lat"], segment["lng"], customer_points)
        far_from_customers = (
            nearest is not None and nearest >= UNEXPECTED_STOP_MIN_DISTANCE_M
        ) or (nearest is None and bool(customer_points))
        base["nearest"] = nearest

        if far_from_customers and segment["seconds"] >= UNEXPECTED_STOP_MIN_SECONDS:
            decisions.append({**base, "kind": "unexpected_stop"})
        else:
            decisions.append({**base, "kind": "idle"})
    return decisions


def _detect_idle_and_unexpected_stops(
    run: Dict[str, Any], fixes: Sequence[Dict[str, Any]], *, live: bool = False
) -> List[Dict[str, Any]]:
    """Long stationary periods, split by whether a customer was there.

    One traversal, two findings, because they are the same measurement asked about
    twice: an idle segment near a delivered address is a slow delivery, the same
    segment 800 m from every address is a stop nobody ordered. Reporting both from
    one pass keeps them consistent — two independent detectors would eventually
    disagree about whether a given stop was "at" an address.

    ``live=True`` is the 5-minute pass over an OPEN run. ``geo_track.idle_segments``
    already returns the **unterminated tail** segment (the loop's ``at_end`` branch
    closes the final anchor), so a courier who has been parked for 25 minutes *right
    now* is seen without waiting for him to move or the shift to end. The only
    differences live are the customer set (Out-for-Delivery pins are legitimate
    stopping places too) and that the segment can still grow — which the severity in
    the dedupe key handles.

    Work is skipped entirely (no extra queries) when there is no segment to judge.
    """
    segments = geo_track.idle_segments(
        fixes, min_seconds=IDLE_MIN_SECONDS, radius_m=IDLE_RADIUS_M
    )
    if not segments:
        return []

    out_for_delivery = _out_for_delivery_stops(run)
    customer_points = list(_delivered_stop_points(run))
    if live:
        customer_points += [
            pin for pin in (stop_events._stop_pin(s) for s in out_for_delivery) if pin
        ]
    fence = _branch_fence(run)

    decisions = classify_idle_segments(
        segments,
        customer_points=customer_points,
        fence=fence,
        holding_orders=bool(out_for_delivery),
    )

    findings: List[Dict[str, Any]] = []
    for decision in decisions:
        minutes = decision["minutes"]
        nearest = decision["nearest"]
        common = dict(
            severity=decision["severity"],
            party_type=run.get("party_type"),
            party=run.get("party"),
            branch=run.get("branch"),
            run=run.get("name"),
            latitude=decision["lat"],
            longitude=decision["lng"],
        )

        if decision["kind"] == "unexpected_stop":
            result = flag(
                anomaly_type=ANOMALY_TYPE.UNEXPECTED_STOP,
                reason=_(
                    "Stopped for {0} minutes at a location {1} m from the nearest "
                    "delivered address."
                ).format(minutes, int(nearest) if nearest is not None else "?"),
                observed=float(nearest) if nearest is not None else None,
                threshold=UNEXPECTED_STOP_MIN_DISTANCE_M,
                unit="m",
                dedupe_key=idle_dedupe_key(
                    "unexpected_stop", run.get("name"), decision["bucket"], decision["severity"]
                ),
                **common,
            )
        else:
            if decision["at_branch"]:
                reason = _(
                    "Stationary for {0} minutes at the branch while holding "
                    "out-for-delivery orders (dispatched but not leaving)."
                ).format(minutes)
            else:
                reason = _("Stationary for {0} minutes within a {1} m circle.").format(
                    minutes, int(IDLE_RADIUS_M)
                )
            result = flag(
                anomaly_type=ANOMALY_TYPE.IDLE,
                reason=reason,
                observed=minutes,
                threshold=round(IDLE_MIN_SECONDS / 60.0, 1),
                unit="minutes",
                dedupe_key=idle_dedupe_key(
                    "idle", run.get("name"), decision["bucket"], decision["severity"]
                ),
                **common,
            )

        if result.get("created"):
            findings.append(result)

    return findings


def _branch_fence(run: Dict[str, Any]) -> Optional[Dict[str, float]]:
    """The courier's branch geofence (HRMS Shift Location), or ``None``. Never raises.

    ``None`` — no Shift Location, a Supplier courier, HRMS absent — means "no
    exclusion": the detector then behaves exactly as before rather than guessing a
    branch position it does not have.
    """
    try:
        return stop_events.branch_geofence(str(run.get("party_type") or ""), str(run.get("party") or ""))
    except Exception:
        return None


def _out_for_delivery_stops(run: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The courier's current Out-for-Delivery stops, or ``[]``. Never raises."""
    branch = str(run.get("branch") or "").strip()
    if not branch:
        return []
    try:
        sheet = run_sheet.get_run(
            party_type=str(run.get("party_type") or ""),
            party=str(run.get("party") or ""),
            branches=[branch],
        )
        return list((sheet or {}).get("stops") or [])
    except Exception:
        return []


def _detect_speeding(run: Dict[str, Any], fixes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One finding per run, graded on the fastest plausible reading."""
    events = geo_track.speeding_events(fixes)
    if not events:
        return []

    fastest = max(events, key=lambda e: e["speed_kmh"])
    severity = speeding_severity(fastest["speed_kmh"])
    if not severity:
        return []

    result = flag(
        anomaly_type=ANOMALY_TYPE.SPEEDING,
        severity=severity,
        reason=_(
            "Reached {0} km/h ({1} reading) and exceeded {2} km/h on {3} occasion(s)."
        ).format(
            fastest["speed_kmh"],
            fastest["source"],
            int(geo_track.SPEEDING_LIMIT_KMH),
            len(events),
        ),
        party_type=run.get("party_type"),
        party=run.get("party"),
        branch=run.get("branch"),
        run=run.get("name"),
        observed=fastest["speed_kmh"],
        threshold=geo_track.SPEEDING_LIMIT_KMH,
        unit="km/h",
        latitude=fastest["lat"],
        longitude=fastest["lng"],
        # Severity in the key so a Low reading early in a shift cannot shadow the
        # High one later in it (same escalation rule as idle).
        dedupe_key=f"speeding::{run.get('name')}::{severity}",
    )
    return [result] if result.get("created") else []


def _detect_ping_gaps(run: Dict[str, Any], fixes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Holes in the track. One finding per run, graded on the longest hole."""
    gaps = geo_track.ping_gaps(fixes, max_gap_seconds=PING_GAP_SECONDS)
    if not gaps:
        return []

    longest = max(gaps, key=lambda g: g["seconds"])
    severity = ping_gap_severity(longest["seconds"])
    if not severity:
        return []

    result = flag(
        anomaly_type=ANOMALY_TYPE.PING_GAP,
        severity=severity,
        reason=_(
            "Sent no position for {0} minutes (longest of {1} gap(s) over {2} minutes). "
            "Signal loss looks identical to a closed app, so this is a prompt to check, "
            "not a conclusion."
        ).format(
            round(longest["seconds"] / 60.0, 1),
            len(gaps),
            round(PING_GAP_SECONDS / 60.0, 1),
        ),
        party_type=run.get("party_type"),
        party=run.get("party"),
        branch=run.get("branch"),
        run=run.get("name"),
        observed=round(longest["seconds"] / 60.0, 1),
        threshold=round(PING_GAP_SECONDS / 60.0, 1),
        unit="minutes",
        latitude=longest.get("lat"),
        longitude=longest.get("lng"),
        dedupe_key=f"ping_gap::{run.get('name')}",
    )
    return [result] if result.get("created") else []


def _delivered_stop_points(run: Dict[str, Any]) -> List[Tuple[Any, Any]]:
    """Pins of the addresses this run actually delivered to."""
    try:
        route = courier_run.planned_route(run, [])
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: stop pin lookup failed")
        return []
    return [
        (stop["latitude"], stop["longitude"])
        for stop in route.get("stops") or []
        if stop.get("latitude") is not None and stop.get("longitude") is not None
    ]


# ─────────────────────────────────────────────────────────────────────────────
# Delivered-far-from-pin — a proof-level detector, not a run-level one
# ─────────────────────────────────────────────────────────────────────────────

def detect_far_from_pin(*, hours: int = PROOF_LOOKBACK_HOURS) -> Dict[str, Any]:
    """Compare each recent POD coordinate against its Address pin.

    Deliberately compared against ``Address.custom_latitude`` and not against
    ``Sales Invoice.custom_delivery_latitude``: the invoice field records where the
    courier stood, which is the same number the proof carries, so comparing them
    would only ever measure the two writes agreeing.

    Skips a proof when the pin's confidence is below ``pos_link``. A pin derived
    from a territory centroid is a district, not a door — measuring a delivery
    against it produces a 2 km "anomaly" for every address that has never been
    pinned properly, which is most of them.
    """
    since = add_to_date(now_datetime(), hours=-int(hours))
    proofs = _recent_proofs(since)
    if not proofs:
        return {"checked": 0, "flagged": 0}

    address_by_invoice = _addresses_for_invoices([p.get("sales_invoice") for p in proofs])
    minimum_rank = pos_bridge.confidence_rank(GEO_SOURCE_POS_LINK)

    checked = 0
    flagged = 0
    geo_cache: Dict[str, Dict[str, Any]] = {}

    for proof in proofs:
        if proof.get("is_mocked"):
            continue
        if proof.get("proof_type") == PROOF_TYPES.FAILED_ATTEMPT:
            continue
        if not geo_track.is_valid_coordinate(proof.get("latitude"), proof.get("longitude")):
            continue

        address_name = address_by_invoice.get(proof.get("sales_invoice")) or ""
        if not address_name:
            continue

        if address_name not in geo_cache:
            try:
                geo_cache[address_name] = pos_bridge.get_address_geo(address_name)
            except Exception:
                geo_cache[address_name] = {}
        geo = geo_cache[address_name]
        if not geo:
            continue

        pin_lat = geo.get("custom_latitude")
        pin_lng = geo.get("custom_longitude")
        if not geo_track.is_valid_coordinate(pin_lat, pin_lng):
            continue
        if minimum_rank and int(geo.get("rank") or 0) < minimum_rank:
            continue

        checked += 1
        distance = geo_track.haversine_m(
            float(proof["latitude"]), float(proof["longitude"]), float(pin_lat), float(pin_lng)
        )
        allowance = pin_distance_allowance(geo.get("custom_geo_accuracy_m"))
        severity = far_from_pin_severity(distance, allowance)
        if not severity:
            continue

        result = flag(
            anomaly_type=ANOMALY_TYPE.FAR_FROM_PIN,
            severity=severity,
            reason=_(
                "Proof of delivery was captured {0} m from the address pin "
                "(allowed {1} m, pin source {2}). Either the delivery happened "
                "elsewhere or the pin is wrong."
            ).format(int(distance), int(allowance), geo.get("custom_geo_source") or "unknown"),
            party_type=proof.get("party_type"),
            party=proof.get("party"),
            sales_invoice=proof.get("sales_invoice"),
            address=address_name,
            observed=round(distance, 2),
            threshold=round(allowance, 2),
            unit="m",
            latitude=proof.get("latitude"),
            longitude=proof.get("longitude"),
            accuracy_m=proof.get("accuracy_m") if geo_track.accuracy_is_known(proof.get("accuracy_m")) else None,
            dedupe_key=f"far_from_pin::{proof.get('name')}",
        )
        if result.get("created"):
            flagged += 1

    return {"checked": checked, "flagged": flagged}


def _recent_proofs(since: Any) -> List[Dict[str, Any]]:
    try:
        return frappe.get_all(
            DOCTYPES.DELIVERY_PROOF,
            # A Failed Attempt photo is taken at the door of an order that was NOT
            # delivered; measuring it against the pin would flag a courier for
            # photographing a failure from the wrong place.
            filters={"captured_at": [">=", since], "proof_type": ["!=", PROOF_TYPES.FAILED_ATTEMPT]},
            fields=[
                "name",
                "sales_invoice",
                "party_type",
                "party",
                "latitude",
                "longitude",
                "accuracy_m",
                "is_mocked",
                "captured_at",
                "proof_type",
            ],
            order_by="captured_at desc",
            limit=QUERY_LIMITS.PROOFS_PER_CONSENSUS_PASS,
        ) or []
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: recent proof lookup failed")
        return []


def _addresses_for_invoices(invoice_names: Sequence[Any]) -> Dict[str, str]:
    """Invoice → delivery address, in one query."""
    names = sorted({str(n).strip() for n in invoice_names if str(n or "").strip()})
    if not names:
        return {}
    try:
        rows = frappe.get_all(
            "Sales Invoice",
            filters={"name": ["in", names]},
            fields=["name", "shipping_address_name", "customer_address"],
            limit=len(names),
        ) or []
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: invoice address lookup failed")
        return {}
    return {
        row["name"]: str(row.get("shipping_address_name") or row.get("customer_address") or "")
        for row in rows
    }


# ─────────────────────────────────────────────────────────────────────────────
# Stale-ping watchdog
# ─────────────────────────────────────────────────────────────────────────────

def watch_stale_pings() -> Dict[str, Any]:
    """Flag, alert on, and eventually close runs that have gone quiet.

    **The alert is the mitigation, not a step towards one.** If a courier
    force-stopped the app, Android will not deliver a data message to it, the socket
    is gone, and there is no server-side trick that brings it back. Nothing here
    tries. What it can do is make the silence visible to a person on the branch
    within twenty minutes, which is the actual control.

    Escalation is deliberately two-stage: alert at :data:`STALE_PING_MINUTES` so
    someone can phone the courier, and close as ``Abandoned`` at
    :data:`STALE_ABANDON_MINUTES` so the run stops being open forever *and* its
    polyline gets written while the trail is still in Redis.
    """
    from jarz_courier.services import push  # local: push imports nothing from here
    # Also local, and for a stronger reason than push: duty_session imports
    # courier_run, and courier_run.close_run calls into this module, so a
    # module-level import here would close an import cycle at load time.
    from jarz_courier.services import duty_session

    alerted = 0
    abandoned = 0
    runs = courier_run.stale_open_runs(minutes=STALE_PING_MINUTES)

    for run in runs:
        try:
            silent_minutes = _silent_minutes(run)

            if silent_minutes >= STALE_ABANDON_MINUTES:
                courier_run.close_run(run, status=RUN_STATUS.ABANDONED)
                abandoned += 1
                continue

            if run.get("stale_alert_on"):
                # Already raised for this run. Re-alerting every five minutes for
                # three hours would train ops to ignore the alert entirely.
                continue

            severity = (
                SEVERITY.HIGH if silent_minutes >= STALE_PING_HIGH_MINUTES else SEVERITY.MEDIUM
            )
            reason = _(
                "No position for {0} minutes on an open run. If the app was "
                "force-stopped nothing can wake it remotely — call the courier."
            ).format(int(silent_minutes))

            flag(
                anomaly_type=ANOMALY_TYPE.STALE_PING,
                severity=severity,
                reason=reason,
                party_type=run.get("party_type"),
                party=run.get("party"),
                branch=run.get("branch"),
                run=run.get("name"),
                observed=float(int(silent_minutes)),
                threshold=float(STALE_PING_MINUTES),
                unit="minutes",
                dedupe_key=f"stale_ping::{run.get('name')}",
            )
            push.notify_stale_ping(run=run, silent_minutes=int(silent_minutes), reason=reason)
            courier_run.mark_stale_alerted(run.get("name"))
            alerted += 1
        except Exception:
            frappe.log_error(
                frappe.get_traceback(), f"jarz_courier: stale watch failed for {run.get('name')}"
            )

    # Duties last, and that order matters: end_duty closes any still-open run as
    # Closed, so sweeping duties first would overwrite the Abandoned verdict the
    # loop above just recorded and erase the distinction between "the courier
    # finished" and "the app went dark".
    duties = duty_session.close_stale_duties(minutes=STALE_ABANDON_MINUTES)

    return {
        "examined": len(runs),
        "alerted": alerted,
        "abandoned": abandoned,
        "duties_examined": duties.get("examined", 0),
        "duties_closed": duties.get("closed", 0),
    }


def _silent_minutes(run: Dict[str, Any]) -> float:
    from frappe.utils import time_diff_in_seconds

    marker = run.get("last_ping_on") or run.get("started_on")
    if not marker:
        return 0.0
    try:
        return max(0.0, float(time_diff_in_seconds(now_datetime(), marker)) / 60.0)
    except Exception:
        return 0.0


# ─────────────────────────────────────────────────────────────────────────────
# Live behaviour — the same detectors, run while the courier is still out
# ─────────────────────────────────────────────────────────────────────────────

def open_live_runs(*, window_minutes: int = TRACK.LIVE_ACTIVE_WINDOW_MIN) -> List[Dict[str, Any]]:
    """Open runs that pinged within the last *window_minutes*. Never raises.

    Runs that have gone quieter than that are the stale-ping watchdog's, not this
    pass's: judging behaviour from a trail that ended an hour ago would flag where
    the courier *was*, not what he is doing.
    """
    cutoff = add_to_date(now_datetime(), minutes=-int(window_minutes))
    try:
        return frappe.get_all(
            DOCTYPES.COURIER_RUN,
            filters={"status": RUN_STATUS.OPEN, "last_ping_on": [">=", cutoff]},
            fields=list(courier_run.RUN_FIELDS),
            order_by="last_ping_on desc",
            limit=QUERY_LIMITS.LIVE_RUNS_PER_TICK,
        ) or []
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: live run lookup failed")
        return []


def _live_fixes(run: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The run's raw fixes: durable table first, Redis trail as the fallback.

    The table is preferred because it outlives the 12 h trail and the 5 000-point
    trim; Redis covers a site where ingest has not yet written a row for this run
    (first tick after deploy, or a failed history insert).
    """
    fixes = track_points.load_run_fixes(str(run.get("name") or ""))
    if fixes:
        return fixes
    try:
        return [
            f
            for f in location_cache.read_trail(str(run.get("branch") or ""), str(run.get("party") or ""))
            if not f.get("is_mocked")
        ]
    except Exception:
        return []


def detect_live_behaviour() -> Dict[str, Any]:
    """Idle, unexpected-stop and speeding detection over every open, recently-active run.

    Closes the gap where a courier idling *now* was not noticed until his shift
    ended. Detour, ping-gap and mock stay close-time: a detour ratio is meaningless
    before the route is complete, and the stale-ping watchdog already owns "no data".

    Every finding goes through :func:`flag`, so the dedupe key, the Medium+ push to
    branch ops and the realtime alert are exactly the existing behaviour. One bad run
    is logged and skipped — it cannot stop the others — and the whole pass is bounded
    by ``QUERY_LIMITS.LIVE_RUNS_PER_TICK`` runs x ``LIVE_FIXES_PER_RUN`` fixes.
    """
    runs = open_live_runs()
    findings = 0
    failed = 0
    for run in runs:
        try:
            fixes = _live_fixes(run)
            if len(fixes) < 2:
                continue
            findings += len(_detect_idle_and_unexpected_stops(run, fixes, live=True))
            findings += len(_detect_speeding(run, fixes))
        except Exception:
            failed += 1
            frappe.log_error(
                frappe.get_traceback(), f"jarz_courier: live detection failed for {run.get('name')}"
            )
    return {"examined": len(runs), "findings": findings, "failed": failed}


# ─────────────────────────────────────────────────────────────────────────────
# Scheduled entry points — must never raise (they run inside the scheduler)
# ─────────────────────────────────────────────────────────────────────────────

def sweep_unchecked_runs() -> Dict[str, Any]:
    """Retry analysis for closed runs whose detector pass never completed.

    ``close_run`` normally analyses inline while the trail is in hand. This is the
    catch-up for the case where it did not — a detector raised, or the run was
    closed by a path that skipped it. Runs whose trail has since expired still get
    the detour and mock findings, which are computed from stored numbers rather than
    from fixes; the behavioural detectors simply find nothing, which is honest.
    """
    since = add_to_date(now_datetime(), hours=-RUN_LOOKBACK_HOURS)
    try:
        runs = frappe.get_all(
            DOCTYPES.COURIER_RUN,
            filters={
                "status": ["in", [RUN_STATUS.CLOSED, RUN_STATUS.ABANDONED]],
                "anomalies_checked_on": ["is", "not set"],
                "ended_on": [">=", since],
            },
            fields=list(courier_run.RUN_FIELDS),
            order_by="ended_on asc",
            limit=QUERY_LIMITS.RUNS_PER_SWEEP,
        ) or []
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: unchecked run lookup failed")
        return {"examined": 0, "findings": 0}

    findings = 0
    for run in runs:
        try:
            result = analyse_run(run)
            findings += len(result.get("findings") or [])
            if result.get("ok"):
                courier_run.mark_anomalies_checked(run.get("name"))
                location_cache.drop_trail(run.get("branch"), run.get("party"))
        except Exception:
            frappe.log_error(
                frappe.get_traceback(), f"jarz_courier: analysis retry failed for {run.get('name')}"
            )

    return {"examined": len(runs), "findings": findings}


def scheduled_detect() -> Dict[str, Any]:
    """Scheduler entry point. Swallows everything.

    A scheduled job that raises writes a traceback into the Scheduled Job Log on
    every tick and, on some Frappe versions, gets disabled after repeated failures —
    which would silently switch off anomaly detection entirely. Each stage is
    isolated so one bad detector cannot take the others down with it.
    """
    summary: Dict[str, Any] = {}
    for name, step in (
        ("stale", watch_stale_pings),
        ("live", detect_live_behaviour),
        ("runs", sweep_unchecked_runs),
        ("proofs", detect_far_from_pin),
    ):
        try:
            summary[name] = step()
        except Exception:
            summary[name] = {"error": True}
            frappe.log_error(frappe.get_traceback(), f"jarz_courier: scheduled_detect/{name} failed")
    return summary

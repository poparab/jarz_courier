"""Constants for the courier app.

Event names are re-exported from ``jarz_pos.constants.WS_EVENTS`` rather than
redeclared. COURIER_CONTRACTS.md §7 froze that file as the single source of the
six courier event names and their Dart mirror; a private copy here would drift
the day someone renames one on the jarz_pos side.
"""

from __future__ import annotations

from jarz_pos.constants import ROLES as POS_ROLES
from jarz_pos.constants import WS_EVENTS

# ── DocType names owned by this app ────────────────────────────────────

class DOCTYPES:
    COURIER_DEVICE = "Courier Device"
    COURIER_DUTY = "Courier Duty"
    DELIVERY_PROOF = "Delivery Proof"
    COURIER_DEPOSIT_DECLARATION = "Courier Deposit Declaration"
    #: B7 cold path — one row per tracked run, holding ONE encoded polyline.
    COURIER_RUN = "Courier Run"
    #: B9 — a flag, never a charge. See the doctype's own docstring.
    COURIER_ANOMALY = "Courier Anomaly"
    #: Left Branch / Arrived / Back At Branch milestones, one row per (invoice, event).
    COURIER_STOP_EVENT = "Courier Stop Event"
    #: One row per GPS fix, kept for TRACK.RETENTION_DAYS. The durable counterpart of
    #: the 12 h Redis trail: the route history the owner reads, and the dataset a
    #: later dispatch-suggestion phase learns from.
    COURIER_TRACK_POINT = "Courier Track Point"


# ── Roles ───────────────────────────────────────────────────────────────

class ROLES:
    #: Seeded by ``setup.courier_app_setup``. Held by every courier user.
    COURIER = "Jarz Courier"
    ADMINISTRATOR = POS_ROLES.ADMINISTRATOR
    SYSTEM_MANAGER = POS_ROLES.SYSTEM_MANAGER
    JARZ_MANAGER = POS_ROLES.JARZ_MANAGER
    JARZ_LINE_MANAGER = POS_ROLES.JARZ_LINE_MANAGER

    #: May act as a courier on their own run / device / duty / statement.
    COURIER_SELF = {COURIER, ADMINISTRATOR, SYSTEM_MANAGER, JARZ_MANAGER}
    #: May confirm or reject a courier's cash deposit declaration, force-unbind a
    #: device, and read any courier's pending declarations. Deliberately excludes
    #: COURIER: a courier confirming their own hand-over is the whole failure mode
    #: the declaration exists to prevent.
    COURIER_SUPERVISOR = {ADMINISTRATOR, SYSTEM_MANAGER, JARZ_MANAGER, JARZ_LINE_MANAGER}
    #: May watch the live courier map (read-only). The line manager's real Role
    #: record is the capitalised "JARZ line manager", which COURIER_SUPERVISOR
    #: does not name, so line managers were refused the map. The owner opened
    #: the map to them (2026-09-26) WITHOUT widening COURIER_SUPERVISOR, which
    #: also confirms cash deposits and unbinds devices.
    COURIER_MAP_VIEWER = COURIER_SUPERVISOR | {POS_ROLES.JARZ_LINE_MANAGER_ALT}


# ── Sales Invoice state strings (read-only mirror) ─────────────────────
#
# COURIER_CONTRACTS.md §1: the seven options on
# ``Sales Invoice.custom_sales_invoice_state`` are frozen and owned by jarz_pos.
# The misspelling of "Recieved" is live production data and is NOT corrected
# here. This app only ever reads these; it adds no state.

class INVOICE_STATE:
    OUT_FOR_DELIVERY = "Out for Delivery"
    DELIVERED = "Delivered"
    RETURNED = "Returned"
    CANCELLED = "Cancelled"


# ── Party types a courier can be ───────────────────────────────────────

COURIER_PARTY_TYPES = ("Employee", "Supplier")


# ── Proof of delivery ──────────────────────────────────────────────────

class PROOF_TYPES:
    PHOTO = "Photo"
    SIGNATURE = "Signature"
    OTP = "OTP"
    #: A photo taken at the door of a delivery that FAILED. Never evidence that the
    #: order was delivered: every reader that means "delivered here" must skip it.
    FAILED_ATTEMPT = "Failed Attempt"

    ALL = (PHOTO, SIGNATURE, OTP, FAILED_ATTEMPT)


# ── Deposit declaration ────────────────────────────────────────────────

class DEPOSIT_METHODS:
    CASH_HANDOVER = "Cash Handover"
    INSTAPAY = "InstaPay"

    ALL = (CASH_HANDOVER, INSTAPAY)


class DEPOSIT_STATUS:
    PENDING = "Pending"
    CONFIRMED = "Confirmed"
    REJECTED = "Rejected"

    ALL = (PENDING, CONFIRMED, REJECTED)


class DUTY_STATUS:
    OPEN = "Open"
    CLOSED = "Closed"
    CANCELLED = "Cancelled"

    ALL = (OPEN, CLOSED, CANCELLED)


# ── Tracked run (B7 cold path) ─────────────────────────────────────────

class RUN_STATUS:
    OPEN = "Open"
    CLOSED = "Closed"
    #: The watchdog closed it: no ping for hours and nobody ended the duty.
    #: Distinguished from ``Closed`` so "the courier force-stopped the app" is
    #: visible in a report rather than looking like a normal end of day.
    ABANDONED = "Abandoned"

    ALL = (OPEN, CLOSED, ABANDONED)


# ── Anomalies (B9) ─────────────────────────────────────────────────────

class ANOMALY_TYPE:
    DETOUR = "Detour"
    IDLE = "Excessive Idle"
    SPEEDING = "Speeding"
    FAR_FROM_PIN = "Delivered Far From Pin"
    PING_GAP = "Ping Gap"
    MOCK_GPS = "Mock GPS"
    UNEXPECTED_STOP = "Unexpected Stop"
    STALE_PING = "Stale Ping"
    # Launch hardening (courier-launch, 2026-10-14)
    TRACKER_MODE_CHANGED = "Tracker Mode Changed"
    TRACKING_LOST = "Tracking Lost"
    ACTION_REFUSED = "Action Refused"
    DELIVERY_CODE_FAILED = "Delivery Code Failed"
    # courier-pin-feedback (2026-12-10)
    LOCATION_DIFFERS = "Customer Location Differs"

    ALL = (
        DETOUR,
        IDLE,
        SPEEDING,
        FAR_FROM_PIN,
        PING_GAP,
        MOCK_GPS,
        UNEXPECTED_STOP,
        STALE_PING,
        TRACKER_MODE_CHANGED,
        TRACKING_LOST,
        ACTION_REFUSED,
        DELIVERY_CODE_FAILED,
        LOCATION_DIFFERS,
    )


# ── Order timeline stop events (courier-launch) ────────────────────────

class STOP_EVENT:
    LEFT_BRANCH = "Left Branch"
    ARRIVED = "Arrived"
    BACK_AT_BRANCH = "Back At Branch"

    ALL = (LEFT_BRANCH, ARRIVED, BACK_AT_BRANCH)


class SEVERITY:
    LOW = "Low"
    MEDIUM = "Medium"
    HIGH = "High"

    ALL = (LOW, MEDIUM, HIGH)
    #: Ordered worst-first, for "does this new finding outrank the stored one?".
    RANK = {LOW: 10, MEDIUM: 20, HIGH: 30}


class ANOMALY_STATUS:
    OPEN = "Open"
    REVIEWED = "Reviewed"
    DISMISSED = "Dismissed"

    ALL = (OPEN, REVIEWED, DISMISSED)


# ── Address geo source labels (read-only mirror) ────────────────────────
#
# COURIER_CONTRACTS.md §4 owns the confidence ladder and §3 names its two
# authorised writers — this app is not one of them. It therefore does NOT carry a
# copy of ``CONFIDENCE_RANK``: every rank question is asked of
# ``jarz_pos.utils.geo.confidence_rank`` through ``services.pos_bridge``, so there
# is nothing here that can drift out of step with §4.
#
# Two literals are unavoidable: the label this app asks jarz_pos to *write* when a
# consensus forms, and the label naming the floor below which a stored pin is too
# vague to measure a delivery against. Both are asserted against the §4 strings by
# ``tests/test_consensus_pin``.

GEO_SOURCE_COURIER_VERIFIED = "courier_verified"

#: The label for a consensus formed *only* from web-build captures. Contract §4
#: ranks it 35 — above the customer's own pin, below a native capture — because the
#: browser exposes no mock-location flag, so such evidence is unverifiable by
#: construction rather than merely unverified.
GEO_SOURCE_COURIER_WEB = "courier_web"

#: The weakest pin worth comparing a delivery position to. Anything below this on the
#: ladder (``territory_centroid``, ``pos_link``) describes a district or a viewport,
#: not a door — measuring a POD against one produces a 2 km "anomaly" for every
#: address that has never been pinned properly, which is most of them.
GEO_SOURCE_CUSTOMER_PIN = "customer_pin"

#: The weakest pin Delivered-Far-From-Pin measures against (courier-pin-feedback,
#: 2026-12-10). A pasted maps link is about half of all pins; excluding them left the
#: detector blind on half the addresses. ``territory_centroid`` stays excluded - it is
#: a district. The pin's own accuracy already widens the radius for vague links.
GEO_SOURCE_POS_LINK = "pos_link"


# ── Realtime events declared by THIS app ───────────────────────────────
#
# COURIER_CONTRACTS.md §7 appended six courier events to ``jarz_pos/constants.py``
# and then FROZE that file for this project, so a seventh name cannot be added
# there. Location streaming and courier alerts had no name in the frozen six, so
# they are declared here.
#
# The ``jarz_pos_`` prefix is deliberate and is not a layering violation: the
# socket event namespace is per-site, not per-app, and every consumer is the same
# POS client that already listens for the frozen six. When the freeze lifts these
# two should move into ``jarz_pos/constants.py`` and its Dart mirror, which is the
# only place a *Flutter-consumed* event name belongs long term.

class LOCAL_WS_EVENTS:
    #: Per-branch live position feed for the ops board.
    COURIER_LOCATION_UPDATED = "jarz_pos_courier_location_updated"
    #: Stale-ping watchdog and anomaly detector findings, to the branch's ops.
    COURIER_ALERT = "jarz_pos_courier_alert"


# ── Push message types (FCM ``data.type``) ─────────────────────────────
#
# The client switches on ``data["type"]``. Kept as constants because a typo here
# is silent: FCM happily delivers a payload the handset then ignores.

class PUSH_TYPE:
    NEW_ASSIGNMENT = "courier_new_assignment"
    RUN_CHANGED = "courier_run_changed"
    DEPOSIT_CONFIRMED = "courier_deposit_confirmed"
    STALE_PING = "courier_stale_ping"
    #: Contract F7: a new Medium-or-higher Courier Anomaly, pushed to the branch ops.
    COURIER_ALERT = "courier_alert"


# ── Query limits ────────────────────────────────────────────────────────

class QUERY_LIMITS:
    RUN_STOPS = 200
    STATEMENT_ROWS = 200
    SETTLEMENT_HISTORY = 50
    PENDING_DEPOSITS = 100
    PROOFS_PER_STOP = 20
    #: One flush of an offline ping queue. A courier who spent a morning in a
    #: dead zone at one fix / 5 s has ~700 fixes to hand over; the cap is above
    #: that but far below "a client can make the server chew on 100k points".
    PINGS_PER_BATCH = 1000
    #: Rows a single scheduled detector pass will look at.
    RUNS_PER_SWEEP = 200
    #: Open duties a single stale sweep will consider. One per courier on shift, so
    #: this is bounded by headcount rather than by traffic — 200 is far above any
    #: plausible fleet and exists only so a corrupted status column cannot turn the
    #: sweep into a full-table scan.
    STALE_DUTIES_PER_SWEEP = 200
    PROOFS_PER_CONSENSUS_PASS = 2000
    PUSH_TOKENS_PER_SEND = 200
    #: Points one ``get_route`` call returns. A courier pinging every 5 s for a
    #: 12 h shift is ~8.6k fixes, so the cap sits above a real day; beyond it the
    #: response is thinned (every Nth point) rather than cut, so the route still
    #: spans the whole day.
    ROUTE_POINTS = 10000
    #: Fixes the day summary reads PER COURIER, and couriers it covers per call. Four
    #: couriers x ~9k fixes is the real size; the caps only stop a bad date or a
    #: runaway tracker from turning a manager's screen into a table scan.
    SUMMARY_POINTS = 20000
    SUMMARY_COURIERS = 50
    #: Invoices one ``get_route`` response carries (a courier does ~15-30 a day).
    ROUTE_ORDERS = 60
    #: Open runs one live-behaviour tick will examine, and fixes read per run.
    LIVE_RUNS_PER_TICK = 100
    LIVE_FIXES_PER_RUN = 5000
    #: Track points one retention batch deletes, and how many batches one job runs.
    TRACK_PURGE_BATCH = 5000
    TRACK_PURGE_BATCHES = 40
    #: Courier Stop Event / Anomaly / invoice rows read into one route response.
    ROUTE_EVENTS = 500


class TRACK:
    """Knobs for the durable track history and its read API."""

    #: Points older than this are deleted by the daily job. 120 days covers a full
    #: quarter of dispatch history plus a month of slack for a late review.
    RETENTION_DAYS = 120
    #: Display threshold for a "stop" on the route map: stationary >= 3 min inside a
    #: 60 m circle. Deliberately lower than anomaly.IDLE_MIN_SECONDS (20 min): a map
    #: should show every door and every cigarette break; only the long ones are flags.
    STOP_MIN_SECONDS = 3 * 60
    STOP_RADIUS_M = 60.0
    #: A stop within this of an invoice's address pin is attributed to that customer.
    CUSTOMER_STOP_RADIUS_M = 150.0
    #: A run whose last ping is older than this is not "live" and is left to the
    #: stale-ping watchdog.
    LIVE_ACTIVE_WINDOW_MIN = 30
    #: Between two fixes this slow the courier is "stationary", this fast "moving".
    #: 1 m/s (3.6 km/h) sits above GPS drift on a parked phone (~0.5 m/s at a 5 s
    #: cadence) and below a slow walk.
    MOVING_SPEED_MPS = 1.0
    #: A silence longer than this between two fixes is counted as a gap, not as
    #: moving or stationary time — nobody knows what happened inside it.
    GAP_SECONDS = 10 * 60


class OWNTRACKS:
    """Knobs for the iPhone tracker (OwnTracks), steered from the server.

    Safari cannot track in the background, so an iPhone courier's positions come
    from the OwnTracks app posting to ``api/tracking.ingest_owntracks``. OwnTracks
    accepts commands in the HTTP *response* — ``setConfiguration``, ``setWaypoints``,
    ``reportLocation`` — which is the only lever we have over a device we do not
    build software for. Every value here is a trade between coverage and the
    courier's battery, and is only ever applied while they are carrying orders.
    """

    #: OwnTracks ``monitoring`` values. Move is a timer/displacement stream; Significant
    #: is Apple's "moved ~500 m or ~5 min" service; Quiet reports nothing.
    MODE_QUIET = -1
    MODE_MANUAL = 0
    MODE_SIGNIFICANT = 1
    MODE_MOVE = 2

    #: Move-mode cadence while the courier has stops out. 30 s / 25 m is dense
    #: enough to draw a street-level trail and coarse enough to survive a shift.
    MOVE_INTERVAL_SEC = 30
    MOVE_DISPLACEMENT_M = 25

    #: A fix worse than this is a cell-tower guess, and the anomaly detectors would
    #: read it as a 300 m jump. Suppressed on the device rather than server-side so
    #: it never costs the battery of an upload.
    IGNORE_INACCURATE_M = 200
    IGNORE_STALE_DAYS = 1

    #: Geofence radius pushed for each stop. Wide enough for consumer GPS at a door
    #: in a dense street, narrow enough that "entered" means "arrived", not "drove
    #: past the block".
    WAYPOINT_RADIUS_M = 100

    #: How often the server re-evaluates mode/waypoints for one courier. Every ping
    #: would mean a run-sheet query per 30 s per courier for a decision that changes
    #: a few times a day.
    STEER_THROTTLE_SEC = 300
    #: How long a remembered waypoint fingerprint lives. After this the set is pushed
    #: again even if unchanged — a device that lost them (reinstall, cleared) gets
    #: them back without anyone noticing it needed to.
    WAYPOINTS_TTL_SEC = 6 * 60 * 60
    #: How long a remembered device mode lives.
    MODE_TTL_SEC = 60 * 60

    #: Tracker id length OwnTracks displays on its map (exactly two characters).
    TID_LENGTH = 2


__all__ = [
    "ANOMALY_STATUS",
    "ANOMALY_TYPE",
    "COURIER_PARTY_TYPES",
    "DEPOSIT_METHODS",
    "DEPOSIT_STATUS",
    "DOCTYPES",
    "DUTY_STATUS",
    "GEO_SOURCE_COURIER_VERIFIED",
    "GEO_SOURCE_CUSTOMER_PIN",
    "GEO_SOURCE_POS_LINK",
    "INVOICE_STATE",
    "LOCAL_WS_EVENTS",
    "OWNTRACKS",
    "PROOF_TYPES",
    "PUSH_TYPE",
    "QUERY_LIMITS",
    "ROLES",
    "RUN_STATUS",
    "SEVERITY",
    "TRACK",
    "WS_EVENTS",
]

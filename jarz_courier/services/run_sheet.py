"""The courier's run sheet — a QUERY, not a document.

COURIER_APP_SPEC.md §3: the Sales Invoice is already the unit of work. The
courier is assigned on ``Sales Invoice.custom_courier_party``, and both the trip
path and the individual path write that same field, so the run sheet is simply::

    Sales Invoice
    WHERE custom_courier_party      = <me>
      AND custom_sales_invoice_state = 'Out for Delivery'
      AND custom_kanban_profile      IN <my branches>

No ``Courier Run`` doctype, no stop model, no refactor of ``Delivery Trip``. A
persistent work-unit document arrives in P2 only when the GPS polyline needs an
anchor — something a query genuinely cannot provide.

Two things this module must not do, and does not:

* **It does not write invoice state.** Arrived / Delivered / Failed all go through
  ``jarz_pos.services.courier_delivery.mark_invoice_*`` (contract §5), which owns
  the meta assertion, the dual idempotency, the access gate, the feature flag and
  the realtime publish.
* **It does not assume lane A1 has shipped.** The delivery-outcome fields are
  selected only when ``frappe.get_meta`` says they exist, mirroring how
  ``api/kanban.py`` guards its pickup fields. A hard-coded field list turns
  "jarz_pos is one deploy behind" into an SQL error on the courier's home screen.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

import frappe
from frappe import _
from frappe.utils import flt

from jarz_courier.constants import DOCTYPES, INVOICE_STATE, PROOF_TYPES, QUERY_LIMITS
from jarz_courier.services import ledger_read, pos_bridge, route_embed

#: Fields that exist on every ERPNext Sales Invoice plus jarz_pos fixtures that
#: predate this project. Safe to select unconditionally.
_BASE_FIELDS = (
    "name",
    "customer",
    "customer_name",
    "posting_date",
    "posting_time",
    "grand_total",
    "outstanding_amount",
    "status",
    "docstatus",
    "territory",
    "pos_profile",
    "custom_kanban_profile",
    "custom_sales_invoice_state",
    "custom_courier_party_type",
    "custom_courier_party",
    "shipping_address_name",
    "customer_address",
    "remarks",
)

#: Selected only when present. `custom_delivery_*` / `custom_arrived_at` /
#: `custom_delivered_at` are jarz_pos lane A1 (contract §2); `custom_sub_territory`,
#: `woo_order_id` and the delivery-slot fields predate this project but are not
#: guaranteed on every site.
_OPTIONAL_FIELDS = (
    "custom_delivery_sequence",
    "custom_arrived_at",
    "custom_delivered_at",
    "custom_delivery_latitude",
    "custom_delivery_longitude",
    "custom_delivery_accuracy_m",
    "custom_delivery_attempt_no",
    "custom_delivery_failure_reason",
    "custom_leg_started_at",
    "custom_leg_ended_at",
    "custom_sub_territory",
    "custom_delivery_date",
    "custom_delivery_time_from",
    "custom_delivery_duration",
    "custom_payment_method",
    "custom_payment_confirmation_status",
    "woo_order_id",
)


def available_invoice_fields() -> List[str]:
    """``_BASE_FIELDS`` plus whichever optional fields this site actually has."""
    fields = list(_BASE_FIELDS)
    try:
        meta = frappe.get_meta("Sales Invoice")
    except Exception:
        return fields

    for fieldname in _OPTIONAL_FIELDS:
        try:
            if meta.get_field(fieldname):
                fields.append(fieldname)
        except Exception:
            continue
    return fields


def get_run(
    *,
    party_type: str,
    party: str,
    branches: Sequence[str],
    state: str = INVOICE_STATE.OUT_FOR_DELIVERY,
    limit: int = QUERY_LIMITS.RUN_STOPS,
    with_route: bool = False,
) -> Dict[str, Any]:
    """Every stop currently assigned to this courier, in run order.

    ``with_route`` (the courier's run sheet only) asks jarz_pos for the optimised
    round: the result gains a top-level ``route`` (``None`` when planning fails or
    the run is not the Out-for-Delivery one), every stop gains ``route_position`` /
    ``eta`` / ``eta_minutes`` / ``late_by_s``, and ``stops`` comes back in route
    order. Off by default: the other callers (anomaly watch, tamper watch, assignment
    watch, stop events, the route read) want the plain list and must not pay for a
    planner call.

    ``branches`` is the caller's validated POS Profile list — passing it in rather
    than resolving it here keeps the branch decision in one place
    (``services.courier_onboarding``) and makes this function trivially testable.
    An empty ``branches`` returns an empty run rather than an unscoped query: a
    missing branch must never widen the result set.
    """
    branch_list = [str(b).strip() for b in (branches or []) if str(b or "").strip()]
    if not branch_list or not party_type or not party:
        empty: Dict[str, Any] = {"stops": [], "totals": _totals([]), "branches": branch_list}
        if with_route:
            empty["route"] = None
        return empty

    fields = available_invoice_fields()
    filters = {
        "docstatus": 1,
        "custom_courier_party_type": party_type,
        "custom_courier_party": party,
        "custom_sales_invoice_state": state,
        "custom_kanban_profile": ["in", branch_list],
    }

    # Ordered in Python, not SQL.
    #
    # The rule is that 0 means "unsequenced" (contract §2) and must sort LAST,
    # not first — which in SQL wants a CASE expression. Frappe rejects one
    # outright:
    #
    #   Invalid field format in Order By: CASE WHEN IFNULL(custom_delivery_...
    #   Use 'field', 'link_field.field', or 'child_table.field'.
    #
    # get_all() validates order_by against a field-name grammar precisely to stop
    # SQL reaching the ORDER BY clause, so there is no phrasing of this that gets
    # through. Sorting after the fetch is correct here anyway: a run is one
    # courier's stops for one day — tens of rows, already bounded by `limit` — so
    # there is nothing to gain from pushing it into the database.
    rows = frappe.get_all(
        "Sales Invoice",
        filters=filters,
        fields=fields,
        order_by="posting_date asc, creation asc",
        limit=limit,
    ) or []

    if "custom_delivery_sequence" in fields:
        def _sequence_key(row):
            seq = _coerce_sequence(row.get("custom_delivery_sequence"))
            # (1, 0) for unsequenced pushes them after every sequenced stop while
            # keeping their relative posting_date/creation order from the query.
            return (1, 0) if seq <= 0 else (0, seq)

        rows = sorted(rows, key=_sequence_key)

    address_map = _load_addresses(rows)
    code_required = delivery_code_required()
    owed = ledger_read.owed_by_invoice(party_type, party, [row.get("name") for row in rows])
    stops = [_stop_summary(row, address_map, code_required=code_required, owed=owed) for row in rows]

    result: Dict[str, Any] = {"stops": stops, "totals": _totals(stops), "branches": branch_list}
    if with_route:
        route = None
        if state == INVOICE_STATE.OUT_FOR_DELIVERY and stops:
            route = route_embed.fetch_route(party_type, party, branch_list)
        # Route order first, then anything unroutable in the old order; with no
        # route the list is untouched and the four fields are null.
        result["stops"] = route_embed.annotate_stops(stops, route)
        result["route"] = route
    return result


def get_stop(*, invoice_id: str) -> Dict[str, Any]:
    """Full detail for one stop, including proofs already captured.

    Branch and courier authorisation are the caller's job — ``api/run.py`` runs
    ``pos_bridge.ensure_profile_scoped_invoice_access`` before calling this, and a
    courier-identity check on top of it.
    """
    name = str(invoice_id or "").strip()
    if not name:
        frappe.throw(_("Invoice is required"))

    fields = available_invoice_fields()
    rows = frappe.get_all("Sales Invoice", filters={"name": name}, fields=fields, limit=1) or []
    if not rows:
        frappe.throw(_("Sales Invoice {0} not found").format(name))

    row = rows[0]
    address_map = _load_addresses([row])
    owed = ledger_read.owed_by_invoice(
        row.get("custom_courier_party_type"), row.get("custom_courier_party"), [name]
    )
    stop = _stop_summary(row, address_map, code_required=delivery_code_required(), owed=owed)
    stop["items"] = _item_summary(name)
    stop["notes"] = _invoice_notes(name)
    all_proofs = _proofs(name)
    # A Failed Attempt photo is not proof the order was delivered: keep it out of
    # ``proofs`` (which the app reads as "POD captured") and expose it on its own.
    stop["proofs"] = [p for p in all_proofs if p.get("proof_type") != PROOF_TYPES.FAILED_ATTEMPT]
    stop["failed_attempt_proofs"] = [
        p for p in all_proofs if p.get("proof_type") == PROOF_TYPES.FAILED_ATTEMPT
    ]
    return stop


# ---------------------------------------------------------------------------
# Payload builders
# ---------------------------------------------------------------------------

def _coerce_sequence(value: Any) -> int:
    """Stop sequence as an int, or 0 ("unsequenced") for anything unparseable.

    Shared by the sort key and the stop payload deliberately. They used to differ —
    the sort guarded, the payload called ``int()`` bare — so one hand-edited or
    half-synced value raised ``ValueError`` and 500'd the entire run sheet for that
    courier, mid-shift, rather than mis-ordering one stop.
    """
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def delivery_code_required() -> bool:
    """Whether jarz_pos asks the courier for the customer's 4-digit code on delivery.

    Read once per payload rather than per stop. The flag lives on ``Jarz POS Settings``
    and is enforced by jarz_pos; this only tells the app whether to show the field.
    """
    return bool(pos_bridge.get_pos_setting("require_delivery_code", 0))


def _stop_summary(
    row: Dict[str, Any],
    address_map: Dict[str, Dict[str, Any]],
    *,
    code_required: bool = False,
    owed: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    address_name = row.get("shipping_address_name") or row.get("customer_address") or ""
    address = address_map.get(address_name, {})

    return {
        "invoice": row.get("name"),
        # The Woo number is what the customer, the call centre and every screen
        # call this order. The ERPNext name is internal.
        "display_id": _display_id(row),
        "customer": row.get("customer"),
        "customer_name": row.get("customer_name"),
        "phone": address.get("phone") or _customer_phone(row.get("customer")),
        "state": row.get("custom_sales_invoice_state"),
        "branch": row.get("custom_kanban_profile") or row.get("pos_profile"),
        "sequence": _coerce_sequence(row.get("custom_delivery_sequence")),
        "territory": row.get("custom_sub_territory") or row.get("territory") or "",
        "address": {
            "name": address_name,
            "line1": address.get("address_line1") or "",
            "line2": address.get("address_line2") or "",
            "city": address.get("city") or "",
            "latitude": address.get("latitude"),
            "longitude": address.get("longitude"),
            "geo_source": address.get("geo_source") or "",
            "pin_source": address.get("geo_source") or "",
            "geo_confidence": address.get("geo_confidence"),
        },
        # From the courier's ledger row, not the invoice balance: a cash order
        # reads fully paid once it is Out for Delivery (ledger_read.owed_by_invoice).
        "amount_to_collect": ledger_read.amount_to_collect(row, owed),
        "grand_total": flt(row.get("grand_total")),
        "payment_method": row.get("custom_payment_method") or "",
        "payment_confirmation": row.get("custom_payment_confirmation_status") or "",
        "slot": {
            "date": row.get("custom_delivery_date"),
            "from": row.get("custom_delivery_time_from"),
            "duration": row.get("custom_delivery_duration"),
        },
        "arrived_at": row.get("custom_arrived_at"),
        "delivered_at": row.get("custom_delivered_at"),
        # The open leg is what the app needs to decide whether to offer "Start
        # delivery" or "Stop sharing" on this stop. Sent as the two raw
        # timestamps rather than a computed boolean so the client can show WHEN
        # the drive began, and so the open/closed rule stays defined in exactly
        # one place server-side.
        "leg_started_at": row.get("custom_leg_started_at"),
        "leg_ended_at": row.get("custom_leg_ended_at"),
        "attempt_no": int(row.get("custom_delivery_attempt_no") or 0),
        "failure_reason": row.get("custom_delivery_failure_reason") or "",
        "remarks": row.get("remarks") or "",
        "delivery_code_required": bool(code_required),
    }


def _totals(stops: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "stops": len(stops),
        "to_collect": sum(flt(s.get("amount_to_collect")) for s in stops),
        "failed_attempts": sum(1 for s in stops if int(s.get("attempt_no") or 0) > 0),
    }


def _display_id(row: Dict[str, Any]) -> str:
    """The WooCommerce order number when there is one, else the ERPNext name.

    The Int field's ``0`` is not an id — it is the column default for orders that
    never came from Woo, and rendering it produces a screen full of "#0".
    """
    raw = row.get("woo_order_id")
    try:
        value = int(raw) if raw not in (None, "") else 0
    except (TypeError, ValueError):
        value = 0
    return str(value) if value > 0 else str(row.get("name") or "")


def load_address_pins(rows: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Public entry point to the batch address loader below.

    Exists so ``services/courier_run`` (which needs stop pins to compute a planned
    route) can share this one meta-guarded query instead of writing a second one.
    Two loaders would mean two places to remember that the geo fields are jarz_pos
    lane A4 and may not exist yet on a given site.
    """
    return _load_addresses(rows)


def _load_addresses(rows: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Batch-load the addresses for a run in one query.

    Geo fields are jarz_pos lane A4 (contract §3) and are read here, never written
    — ``services/geo_resolution.py`` on the jarz_pos side is their sole writer.
    ``address_line2`` is read as-is and never rewritten: it carries the
    ``"Location: <url>"`` maps link, and it is part of the Woo address-dedup
    signature and outbound-push trigger set (spec §3.4).
    """
    names = sorted(
        {
            str(r.get("shipping_address_name") or r.get("customer_address") or "").strip()
            for r in rows
        }
        - {""}
    )
    if not names:
        return {}

    fields = ["name", "address_line1", "address_line2", "city", "phone"]
    for optional in ("custom_latitude", "custom_longitude", "custom_geo_source", "custom_geo_confidence"):
        try:
            if frappe.get_meta("Address").get_field(optional):
                fields.append(optional)
        except Exception:
            continue

    try:
        rows_out = frappe.get_all("Address", filters={"name": ["in", names]}, fields=fields) or []
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: address batch load failed")
        return {}

    return {
        r["name"]: {
            "address_line1": r.get("address_line1"),
            "address_line2": r.get("address_line2"),
            "city": r.get("city"),
            "phone": r.get("phone"),
            "latitude": r.get("custom_latitude"),
            "longitude": r.get("custom_longitude"),
            "geo_source": r.get("custom_geo_source"),
            "geo_confidence": r.get("custom_geo_confidence"),
        }
        for r in rows_out
    }


def _customer_phone(customer: Optional[str]) -> str:
    """Fallback phone from the Customer record.

    jarz_pos has a richer resolver (``api.kanban._resolve_customer_phone``, which
    also walks Contacts), but it is private to that module's API layer. Reaching
    into another app's underscore-prefixed helper makes this app break on a
    refactor it cannot see; the Address phone above covers the delivery case,
    which is the one a courier actually needs.
    """
    if not customer:
        return ""
    try:
        return str(frappe.db.get_value("Customer", customer, "mobile_no") or "")
    except Exception:
        return ""


def _item_summary(invoice_id: str) -> List[Dict[str, Any]]:
    try:
        return frappe.get_all(
            "Sales Invoice Item",
            filters={"parent": invoice_id, "parenttype": "Sales Invoice"},
            fields=["item_code", "item_name", "qty", "uom"],
            order_by="idx asc",
            limit=200,
        ) or []
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: item summary failed")
        return []


def _invoice_notes(invoice_id: str) -> List[Dict[str, Any]]:
    """Operational notes staff added on the Kanban card."""
    try:
        return frappe.get_all(
            "Jarz Invoice Note",
            filters={"sales_invoice": invoice_id},
            fields=["name", "note", "added_by_full_name", "added_on"],
            order_by="added_on desc",
            limit=20,
        ) or []
    except Exception:
        # The doctype belongs to jarz_pos; a site without it is not an error here.
        return []


def _proofs(invoice_id: str) -> List[Dict[str, Any]]:
    try:
        return frappe.get_all(
            DOCTYPES.DELIVERY_PROOF,
            filters={"sales_invoice": invoice_id},
            fields=[
                "name",
                "proof_type",
                "file",
                "recipient_name",
                "captured_at",
                "latitude",
                "longitude",
                "accuracy_m",
                "is_mocked",
            ],
            order_by="captured_at desc",
            limit=QUERY_LIMITS.PROOFS_PER_STOP,
        ) or []
    except Exception:
        frappe.log_error(frappe.get_traceback(), "jarz_courier: proof lookup failed")
        return []

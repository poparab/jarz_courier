"""Controller for Courier Track Point.

One row per GPS fix. Rows are never created through ``Document.insert``: the ping
path uses ``frappe.db.bulk_insert`` (one statement per batch, no hooks, no document
machinery) because this runs every few seconds per courier on a CPU-tight host. That
is also why the controller has no ``validate`` — nothing would call it.

**Permissions.** Courier Run is readable by System Manager only at the DocType level;
this doctype mirrors that. Managers and line managers read tracks through the
whitelisted ``api/tracking.get_route`` / ``get_courier_day_summary``, which check the
caller's branch scope and read with ``frappe.get_all`` (no DocPerm check), so the
history stays behind the same door as the live map. The courier role has no access:
a courier sees their own run, not a surveillance dataset.

**Indexes** are created in :func:`on_doctype_update`, which Frappe runs after every
schema sync (``bench migrate``). Both calls are idempotent:

* ``unique (party_type, party, epoch)`` — makes a replayed offline queue a no-op
  (``INSERT IGNORE``), so ingest needs no read-before-write.
* ``(run, epoch)`` — "this run's track in order" (live detection, route by run).
* ``(party, recorded_at)`` — "this courier on this day" and the retention sweep's
  range delete.
"""

from __future__ import annotations

import frappe
from frappe.model.document import Document

DOCTYPE = "Courier Track Point"


class CourierTrackPoint(Document):
    pass


def on_doctype_update() -> None:
    frappe.db.add_unique(
        DOCTYPE,
        ["party_type", "party", "epoch"],
        constraint_name="unique_courier_fix",
    )
    frappe.db.add_index(DOCTYPE, ["run", "epoch"], index_name="run_epoch_index")
    frappe.db.add_index(DOCTYPE, ["party", "recorded_at"], index_name="party_recorded_at_index")
    # The retention sweep deletes by age alone.
    frappe.db.add_index(DOCTYPE, ["recorded_at"], index_name="recorded_at_index")

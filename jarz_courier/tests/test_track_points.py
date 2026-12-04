"""``Courier Track Point`` — the durable GPS history.

Pinned here:

* the doctype's shape (unique replay key columns, courier role has no access);
* ``persist`` is ONE ``bulk_insert`` per batch with ``ignore_duplicates=True``, writes
  mocked fixes too (flagged), and **never raises**;
* ``ingest`` calls it and carries on when it fails — the live position must not depend
  on the history table;
* ``row_to_fix`` hands geo_track a fix it can use, including the "speed 0 means
  unknown" rule that keeps the implied-speed fallback alive;
* retention deletes in bounded batches and never raises.
"""

from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from jarz_courier.tests import _support

_support.install_stubs()

import frappe  # noqa: E402

from jarz_courier.services import track_points, tracking  # noqa: E402

DOCTYPE_JSON = (
    Path(track_points.__file__).resolve().parents[1]
    / "doctype"
    / "courier_track_point"
    / "courier_track_point.json"
)


def fix(epoch=1_800_000_000.0, **extra):
    base = {
        "lat": 30.0444,
        "lng": 31.2357,
        "heading": 90.0,
        "speed": 5.0,
        "accuracy": 8.0,
        "ts": "2026-12-04 10:00:00",
        "epoch": epoch,
        "is_mocked": 0,
        "party_type": "Employee",
        "party": "HR-EMP-1",
        "branch": "Dokki",
        "run": "CRUN-1",
    }
    base.update(extra)
    return base


def site_time(epoch):
    return f"T{int(epoch)}"


class TestDoctypeShape(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = json.loads(DOCTYPE_JSON.read_text(encoding="utf-8"))
        cls.names = {f["fieldname"] for f in cls.schema["fields"]}

    def test_it_declares_every_column_persist_writes(self) -> None:
        self.assertTrue(set(track_points._DATA_COLUMNS) <= self.names)

    def test_the_replay_key_columns_exist(self) -> None:
        self.assertTrue({"party_type", "party", "epoch", "run", "recorded_at"} <= self.names)

    def test_it_is_a_plain_hash_named_non_submittable_doctype(self) -> None:
        self.assertEqual("hash", self.schema["autoname"])
        self.assertFalse(self.schema.get("is_submittable"))
        self.assertEqual(0, self.schema.get("track_changes"))

    def test_only_system_manager_has_a_doctype_permission(self) -> None:
        """Mirrors Courier Run. Managers read through the branch-scoped API."""
        roles = {p["role"] for p in self.schema["permissions"]}
        self.assertEqual({"System Manager"}, roles)

    def test_it_holds_no_money(self) -> None:
        self.assertEqual([], [f for f in self.schema["fields"] if f["fieldtype"] == "Currency"])

    def test_the_controller_creates_the_three_indexes(self) -> None:
        from jarz_courier.doctype.courier_track_point import courier_track_point as ctl

        db = MagicMock()
        with patch.object(ctl.frappe, "db", db, create=True):
            ctl.on_doctype_update()
        unique = db.add_unique.call_args
        self.assertEqual(["party_type", "party", "epoch"], unique.args[1])
        indexed = [c.args[1] for c in db.add_index.call_args_list]
        self.assertIn(["run", "epoch"], indexed)
        self.assertIn(["party", "recorded_at"], indexed)


class TestBuildRows(unittest.TestCase):
    def build(self, fixes, **kw):
        with patch.object(track_points.frappe, "generate_hash", create=True, side_effect=lambda **k: "h"):
            return track_points.build_rows(fixes, recorded_at_for=site_time, stamp="2026-12-04 10:00:00", **kw)

    def columns(self):
        return list(track_points._STANDARD_COLUMNS + track_points._DATA_COLUMNS)

    def test_a_row_matches_the_column_order(self) -> None:
        row = self.build([fix()], source="app")[0]
        data = dict(zip(self.columns(), row))
        self.assertEqual("CRUN-1", data["run"])
        self.assertEqual(1_800_000_000, data["epoch"])
        self.assertEqual("T1800000000", data["recorded_at"])
        self.assertEqual("app", data["source"])
        self.assertEqual(0, data["docstatus"])
        self.assertEqual(len(self.columns()), len(row))

    def test_the_epoch_is_whole_seconds(self) -> None:
        row = self.build([fix(epoch=1_800_000_000.987)])[0]
        self.assertEqual(1_800_000_000, dict(zip(self.columns(), row))["epoch"])

    def test_missing_speed_and_heading_are_stored_as_zero_not_none(self) -> None:
        row = self.build([fix(speed=None, heading=None)])[0]
        data = dict(zip(self.columns(), row))
        self.assertEqual(0.0, data["speed_mps"])
        self.assertEqual(0.0, data["heading"])

    def test_a_mocked_fix_is_stored_flagged(self) -> None:
        data = dict(zip(self.columns(), self.build([fix(is_mocked=1)])[0]))
        self.assertEqual(1, data["is_mocked"])

    def test_a_fix_without_an_epoch_is_skipped(self) -> None:
        self.assertEqual([], self.build([fix(epoch=None)]))

    def test_the_recorded_at_falls_back_to_the_fix_ts(self) -> None:
        with patch.object(track_points.frappe, "generate_hash", create=True, return_value="h"):
            row = track_points.build_rows([fix()], recorded_at_for=lambda e: None, stamp="s")[0]
        self.assertEqual("2026-12-04 10:00:00", dict(zip(self.columns(), row))["recorded_at"])


class TestPersist(unittest.TestCase):
    def setUp(self) -> None:
        self.db = MagicMock()
        for p in (
            patch.object(track_points.frappe, "db", self.db, create=True),
            patch.object(track_points.frappe, "generate_hash", create=True, return_value="h"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_one_bulk_insert_per_batch_ignoring_duplicates(self) -> None:
        fixes = [fix(epoch=1_800_000_000 + i) for i in range(50)]
        count = track_points.persist(fixes, recorded_at_for=site_time, source="owntracks")
        self.assertEqual(50, count)
        self.db.bulk_insert.assert_called_once()
        args, kwargs = self.db.bulk_insert.call_args
        self.assertEqual("Courier Track Point", args[0])
        self.assertTrue(kwargs["ignore_duplicates"])
        self.assertEqual(50, len(args[2]))

    def test_nothing_is_written_for_an_empty_batch(self) -> None:
        self.assertEqual(0, track_points.persist([], recorded_at_for=site_time))
        self.db.bulk_insert.assert_not_called()

    def test_a_database_error_is_swallowed_and_logged(self) -> None:
        self.db.bulk_insert.side_effect = RuntimeError("deadlock")
        with patch.object(track_points.frappe, "log_error") as log:
            self.assertEqual(0, track_points.persist([fix()], recorded_at_for=site_time))
        log.assert_called_once()


class TestIngestPersistsTheHistory(unittest.TestCase):
    def setUp(self) -> None:
        self.points = MagicMock()
        self.cache = MagicMock()
        self.cache.append_fixes.return_value = {"added": 1, "duplicate": 0, "trimmed": 0}
        self.cache.read_position.return_value = None
        self.cache.should_publish.return_value = False
        self.cache.write_position.return_value = True
        self.runs = MagicMock()
        self.runs.ensure_open_run.return_value = {"run": {"name": "CRUN-1"}, "created": False}
        for name, value in (
            ("track_points", self.points),
            ("location_cache", self.cache),
            ("courier_run", self.runs),
            ("pos_bridge", MagicMock()),
            ("anomaly", MagicMock()),
        ):
            p = patch.object(tracking, name, value)
            p.start()
            self.addCleanup(p.stop)

    def ingest(self, pings, **extra):
        return tracking.ingest(
            party_type="Employee", party="HR-EMP-1", branch="Dokki", pings=pings, **extra
        )

    @staticmethod
    def ping(**extra):
        payload = {"lat": 30.0444, "lng": 31.2357, "epoch": time.time()}
        payload.update(extra)
        return payload

    def test_every_normalised_fix_real_and_mocked_is_handed_to_the_history(self) -> None:
        now = time.time()
        self.ingest(
            [self.ping(epoch=now - 5), self.ping(epoch=now - 2, is_mocked=True), {"lat": "bad"}],
            source="owntracks",
        )
        self.points.persist.assert_called_once()
        fixes = self.points.persist.call_args.args[0]
        self.assertEqual([0, 1], [f["is_mocked"] for f in fixes])
        self.assertEqual("owntracks", self.points.persist.call_args.kwargs["source"])

    def test_the_live_path_still_runs_when_the_history_write_fails(self) -> None:
        """persist() swallows its own errors; ingest must not depend on it succeeding."""
        self.points.persist.return_value = 0
        result = self.ingest([self.ping()])
        self.cache.append_fixes.assert_called_once()
        self.assertEqual(1, result["accepted"])

    def test_a_whole_batch_is_one_persist_call(self) -> None:
        now = time.time()
        self.ingest([self.ping(epoch=now - i) for i in range(20)])
        self.assertEqual(1, self.points.persist.call_count)


class TestRowToFix(unittest.TestCase):
    ROW = {
        "epoch": 1_800_000_000,
        "recorded_at": "2026-12-04 10:00:00",
        "latitude": 30.0,
        "longitude": 31.0,
        "accuracy_m": 0.0,
        "speed_mps": 0.0,
        "heading": 0.0,
        "is_mocked": 0,
        "run": "CRUN-1",
    }

    def test_a_zero_speed_is_unknown_so_the_implied_speed_fallback_survives(self) -> None:
        self.assertIsNone(track_points.row_to_fix(self.ROW)["speed"])

    def test_a_real_speed_is_kept(self) -> None:
        self.assertEqual(7.5, track_points.row_to_fix({**self.ROW, "speed_mps": 7.5})["speed"])

    def test_the_fix_has_the_shape_geo_track_reads(self) -> None:
        f = track_points.row_to_fix(self.ROW)
        self.assertTrue({"lat", "lng", "epoch", "accuracy", "is_mocked"} <= set(f))


class TestLoadFixes(unittest.TestCase):
    def test_it_returns_oldest_first_and_excludes_mocked_by_default(self) -> None:
        rows = [
            {"epoch": 3, "recorded_at": "c", "latitude": 1, "longitude": 1},
            {"epoch": 2, "recorded_at": "b", "latitude": 1, "longitude": 1},
            {"epoch": 1, "recorded_at": "a", "latitude": 1, "longitude": 1},
        ]
        get_all = MagicMock(return_value=rows)
        with patch.object(track_points.frappe, "get_all", get_all):
            out = track_points.load_fixes(filters=[["run", "=", "R"]], limit=10)
        self.assertEqual([1.0, 2.0, 3.0], [f["epoch"] for f in out])
        self.assertIn(["is_mocked", "=", 0], get_all.call_args.kwargs["filters"])
        self.assertEqual("epoch desc", get_all.call_args.kwargs["order_by"])

    def test_a_failed_read_is_an_empty_list(self) -> None:
        with patch.object(track_points.frappe, "get_all", side_effect=RuntimeError("x")):
            self.assertEqual([], track_points.load_fixes(filters=[], limit=5))

    def test_thin_keeps_the_ends_and_the_cap(self) -> None:
        items = list(range(1000))
        out = track_points.thin(items, 100)
        self.assertEqual(100, len(out))
        self.assertEqual(0, out[0])
        self.assertEqual(999, out[-1])

    def test_thin_leaves_a_short_list_alone(self) -> None:
        self.assertEqual([1, 2, 3], track_points.thin([1, 2, 3], 10))


class TestRetention(unittest.TestCase):
    def setUp(self) -> None:
        self.db = MagicMock()
        p = patch.object(track_points.frappe, "db", self.db, create=True)
        p.start()
        self.addCleanup(p.stop)

    def test_it_deletes_in_batches_until_the_table_is_clean(self) -> None:
        full = [f"n{i}" for i in range(track_points.QUERY_LIMITS.TRACK_PURGE_BATCH)]
        get_all = MagicMock(side_effect=[full, full, ["last"]])
        with patch.object(track_points.frappe, "get_all", get_all):
            result = track_points.purge_expired()
        self.assertEqual(3, result["batches"])
        self.assertEqual(2 * len(full) + 1, result["deleted"])
        self.assertEqual(3, self.db.delete.call_count)

    def test_it_stops_after_the_batch_budget(self) -> None:
        full = [f"n{i}" for i in range(track_points.QUERY_LIMITS.TRACK_PURGE_BATCH)]
        with patch.object(track_points.frappe, "get_all", return_value=full):
            result = track_points.purge_expired()
        self.assertEqual(track_points.QUERY_LIMITS.TRACK_PURGE_BATCHES, result["batches"])

    def test_the_cutoff_is_120_days(self) -> None:
        self.assertEqual(120, track_points.TRACK.RETENTION_DAYS)

    def test_a_failure_never_raises(self) -> None:
        with patch.object(track_points.frappe, "get_all", side_effect=RuntimeError("down")):
            self.assertEqual(0, track_points.purge_expired()["deleted"])
            self.assertTrue(track_points.scheduled_purge() is not None)

    def test_it_is_registered_in_the_daily_scheduler(self) -> None:
        from jarz_courier import hooks

        self.assertIn(
            "jarz_courier.services.track_points.scheduled_purge", hooks.scheduler_events["daily"]
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

"""报表重算、窗口修订与可比性分组测试。"""
import json
import tempfile
import unittest
from pathlib import Path

from avreport import model
from avreport.capabilities import CapabilityRegistry
from avreport.report import ReportEngine
from avreport.store import Store


def obs(eid, ts, version="probe-v1", check="health", probe="p-old", **fields):
    d = {"kind": "observation", "event_id": eid, "ts": ts, "probe_id": probe,
         "probe_version": version, "check": check}
    d.update(fields)
    return d


class RecomputeAndRevisionTests(unittest.TestCase):
    def test_backfill_changes_window_and_bumps_revision(self):
        store = Store(":memory:")
        engine = ReportEngine(store, CapabilityRegistry(), window_seconds=300)
        store.add_raw_event(obs("a1", "2026-12-08T00:00:00Z", status="UP", duration_ms=50))
        store.add_raw_event(obs("a2", "2026-12-08T00:01:00Z", status="UP", duration_ms=60))

        b1 = engine.compute_all()
        w0 = b1.windows[0]
        self.assertEqual(w0.index, 0)
        self.assertEqual(w0.cluster_count, 2)
        self.assertEqual(w0.overall_availability_pct, 100.0)
        self.assertEqual(w0.revision, 1)

        # 历史补报：同一窗口内迟到的拒连记录
        store.add_raw_event(obs("bf1", "2026-12-08T00:02:00Z",
                                status="DOWN", reason="connection_refused"))
        b2 = engine.compute_all()
        w0b = b2.windows[0]
        self.assertEqual(w0b.cluster_count, 3)
        self.assertEqual(w0b.overall_fail, 1)
        self.assertEqual(w0b.overall_availability_pct, round(2 / 3 * 100, 2))
        self.assertEqual(w0b.revision, 2)

        # 再次重算且无新数据：内容哈希不变，修订号不递增
        b3 = engine.compute_all()
        self.assertEqual(b3.windows[0].revision, 2)
        store.close()

    def test_idempotent_ingest_does_not_double_count(self):
        store = Store(":memory:")
        r = obs("dup", "2026-12-08T00:00:00Z", status="UP")
        self.assertTrue(store.add_raw_event(r))
        self.assertFalse(store.add_raw_event(r))
        self.assertEqual(store.count_raw("observation"), 1)
        store.close()

    def test_mixed_window_signature_and_comparability_groups(self):
        store = Store(":memory:")
        store.add_lifecycle({"ts": "2026-12-08T00:00:00Z", "probe_id": "p-old",
                             "action": "start", "to_version": "probe-v1"})
        store.add_lifecycle({"ts": "2026-12-08T00:30:00Z", "probe_id": "p-new",
                             "action": "start", "to_version": "probe-v2"})
        # W0 纯 v1；W6 (00:30–00:35) 双代同槽
        store.add_raw_event(obs("v1-w0", "2026-12-08T00:00:00Z", status="UP"))
        store.add_raw_event(obs("v1-w6", "2026-12-08T00:30:00Z",
                                status="DOWN", reason="http_error", status_code=500))
        store.add_raw_event(obs("v2-w6", "2026-12-08T00:30:15Z", "probe-v2",
                                "api_health", "p-new", result="http_status",
                                status_code=500))
        engine = ReportEngine(store, CapabilityRegistry(), window_seconds=300)
        b = engine.compute_all(persist=False)
        labels = [(w.index, w.versions_present, w.group_id) for w in b.windows if w.has_data]
        by_idx = {i: (vs, gid) for i, vs, gid in labels}
        self.assertEqual(by_idx[0], (["probe-v1"], "G01"))
        self.assertEqual(by_idx[6], (["probe-v1", "probe-v2"], "G02"))
        w6 = b.windows[6]
        self.assertEqual(w6.cluster_count, 1)  # 同槽重复合并
        self.assertEqual(w6.merged_duplicates, 1)
        self.assertEqual(w6.overall_fail, 1)
        self.assertTrue(any(x["code"] == "mixed_generations"
                           for x in w6.comparability["blockers"]))
        # 时代矩阵包含 E1(v1) vs E2(混合) 的公共口径结论
        verdicts = {(c.a_era, c.b_era): c.verdict for c in b.comparability.matrix}
        self.assertEqual(verdicts.get(("E1", "E2")), model.CMP_PARTIAL)
        # JSON 可序列化
        json.dumps(b.to_dict(), ensure_ascii=False)
        store.close()

    def test_persistent_db_snapshot_revisions_survive_reopen(self):
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "sub" / "av.db")
            store = Store(db)
            engine = ReportEngine(store, CapabilityRegistry())
            store.add_raw_event(obs("x1", "2026-12-08T00:00:00Z", status="UP"))
            engine.compute_all()
            store.close()

            store2 = Store(db)
            snaps = store2.list_window_snapshots()
            self.assertEqual(len(snaps), 1)
            self.assertEqual(snaps[0]["_revision"], 1)
            store2.close()


if __name__ == "__main__":
    unittest.main()

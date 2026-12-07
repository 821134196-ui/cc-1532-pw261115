"""事件归一、跨代去重聚类与冲突检测测试。"""
import unittest
from datetime import datetime, timezone

from avreport import model
from avreport.capabilities import CapabilityRegistry
from avreport.normalize import (
    cluster_window_observations,
    normalize_event,
)


def rec(event_id, ts, version, check, probe="p", **fields):
    d = {"kind": "observation", "event_id": event_id, "ts": ts,
         "probe_id": probe, "probe_version": version, "check": check}
    d.update(fields)
    return d


class ClusterTests(unittest.TestCase):
    def setUp(self):
        self.reg = CapabilityRegistry()

    def _norm(self, records):
        return [normalize_event(r, self.reg) for r in records]

    def test_duplicate_failure_across_generations_merges(self):
        records = [
            rec("v1-1", "2026-12-08T00:35:00Z", "probe-v1", "health", "p-old",
                status="DOWN", reason="http_error", status_code=500, duration_ms=60),
            rec("v2-1", "2026-12-08T00:35:15Z", "probe-v2", "api_health", "p-new",
                result="http_status", status_code=500, duration_ms=55),
        ]
        obs = self._norm(records)
        ws = model.floor_window(datetime(2026, 12, 8, 0, 35, tzinfo=timezone.utc), 300)
        for o in obs:
            o.window_start = ws
        clusters = cluster_window_observations(obs)
        self.assertEqual(len(clusters), 1)
        c = clusters[0]
        self.assertEqual(c.raw_count, 2)
        self.assertEqual(c.merged_duplicates, 1)
        adoption = c.adoption(self.reg)
        self.assertFalse(adoption.conflict)
        self.assertEqual(adoption.outcome, model.OUTCOME_FAIL)
        self.assertEqual(adoption.adopted_version, "probe-v2")
        self.assertEqual(adoption.adopted_failure_class, model.FC_HTTP_5XX)

    def test_semantic_disagreement_flags_conflict_and_adopts_new_generation(self):
        records = [
            rec("v1-slow", "2026-12-08T00:45:00Z", "probe-v1", "health", "p-old",
                status="UP", duration_ms=2620),
            rec("v2-timeout", "2026-12-08T00:45:15Z", "probe-v2", "api_health", "p-new",
                result="read_timeout", duration_ms=2000),
        ]
        obs = self._norm(records)
        clusters = cluster_window_observations(obs)
        self.assertEqual(len(clusters), 1)
        adoption = clusters[0].adoption(self.reg)
        self.assertTrue(adoption.conflict)
        self.assertEqual(adoption.outcome, model.OUTCOME_FAIL)
        self.assertEqual(adoption.adopted_version, "probe-v2")
        self.assertEqual(adoption.conservative_outcome, model.OUTCOME_FAIL)
        self.assertTrue(any("connect-only" in n or "OK" in n for n in adoption.conflict_notes))

    def test_adjacent_slots_do_not_chain_merge(self):
        """两代相位错开 15s、每分钟一个槽：5 个槽应聚成 5 簇而非 1 簇。"""
        records = []
        for m in range(0, 5):
            records.append(rec(f"v1-{m}", f"2026-12-08T00:0{m}:00Z",
                               "probe-v1", "health", "p-old",
                               status="UP", duration_ms=100))
            records.append(rec(f"v2-{m}", f"2026-12-08T00:0{m}:15Z",
                               "probe-v2", "api_health", "p-new",
                               result="ok", duration_ms=120))
        obs = self._norm(records)
        clusters = cluster_window_observations(obs, tolerance_s=30)
        self.assertEqual(len(clusters), 5)
        self.assertTrue(all(c.raw_count == 2 for c in clusters))

    def test_out_of_scope_check_only_from_new_probe_is_singleton(self):
        records = [
            rec("db-1", "2026-12-08T00:52:15Z", "probe-v2", "db_tcp", "p-new",
                result="connection_refused", duration_ms=2),
        ]
        obs = self._norm(records)
        clusters = cluster_window_observations(obs)
        self.assertEqual(len(clusters), 1)
        self.assertEqual(clusters[0].check_id, "db.tcp")
        self.assertEqual(clusters[0].merged_duplicates, 0)
        self.assertEqual(clusters[0].adoption(self.reg).outcome, model.OUTCOME_FAIL)


if __name__ == "__main__":
    unittest.main()

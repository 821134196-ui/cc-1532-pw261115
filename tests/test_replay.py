"""回放命令的端到端测试：内置场景自检全过、JSONL 文件路径回放、JSON 可序列化。"""
import json
import tempfile
import unittest
from pathlib import Path

from avreport import scenario
from avreport.replay import run_replay


class DemoReplayTests(unittest.TestCase):
    def test_builtin_demo_all_invariants_pass(self):
        result = run_replay(scenario.build_scenario_lines())
        try:
            failed = [c for c in result.checks if not c["ok"]]
            self.assertEqual(failed, [], msg="\n".join(f"{c['name']}: {c.get('detail')}"
                                                        for c in failed))
            self.assertTrue(result.all_passed())
            self.assertIn("before-backfill", result.bundles)
            self.assertIn("after-backfill", result.bundles)
            self.assertIsNotNone(result.harm_bundle)
            # 回放结果可整体 JSON 序列化（CLI --json 依赖）
            payload = {
                "checks": result.checks,
                "bundles": {k: v.to_dict() for k, v in result.bundles.items()},
                "harmonized": result.harm_bundle.to_dict(),
            }
            text = json.dumps(payload, ensure_ascii=False)
            self.assertIn("W04", text)
        finally:
            result.close()

    def test_jsonl_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "scenario.jsonl"
            scenario.write_scenario_jsonl(path)
            records = scenario.read_jsonl(path)
            self.assertTrue(any(r.get("kind") == "checkpoint" for r in records))
            result = run_replay(records)
            try:
                failed = [c for c in result.checks if not c["ok"]]
                self.assertEqual(failed, [])
                # 文件回放与内置场景结论一致：补报窗口 rev=2
                self.assertEqual(result.final.windows[4].revision, 2)
            finally:
                result.close()

    def test_replay_is_deterministic(self):
        r1 = run_replay(scenario.build_scenario_lines())
        r2 = run_replay(scenario.build_scenario_lines())
        try:
            d1 = json.dumps(r1.final.to_dict(), ensure_ascii=False, sort_keys=True)
            d2 = json.dumps(r2.final.to_dict(), ensure_ascii=False, sort_keys=True)
            # generated_at 不同，比较去掉该字段后的窗口部分
            b1 = r1.final.to_dict(); b2 = r2.final.to_dict()
            b1.pop("generated_at"); b2.pop("generated_at")
            self.assertEqual(json.dumps(b1, sort_keys=True, ensure_ascii=False),
                             json.dumps(b2, sort_keys=True, ensure_ascii=False))
        finally:
            r1.close(); r2.close()


if __name__ == "__main__":
    unittest.main()

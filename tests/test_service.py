"""本地 HTTP 服务冒烟测试：健康检查、能力登记、事件投递、报表 API、仪表盘。"""
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from avreport.service import AvailabilityService


def http_get(port, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def http_post(port, path, body, content_type="application/json"):
    data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method="POST",
        headers={"Content-Type": content_type},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db = str(Path(self._tmp.name) / "svc" / "avreport.db")
        self.svc = AvailabilityService(db_path=db, host="127.0.0.1", port=0,
                                       interval=60, quiet=True)
        self.httpd = self.svc.start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.svc.stop()
        self._tmp.cleanup()

    def test_health_and_capabilities(self):
        status, body = http_get(self.port, "/api/health")
        self.assertEqual(status, 200)
        health = json.loads(body)
        self.assertTrue(health["ok"])
        self.assertIn("probe-v1", health["capabilities"])
        self.assertIn("probe-v2", health["capabilities"])

        status, body = http_get(self.port, "/api/capabilities")
        caps = json.loads(body)["capabilities"]
        self.assertEqual({c["version"] for c in caps}, {"probe-v1", "probe-v2"})

    def test_dashboard_html(self):
        status, body = http_get(self.port, "/")
        self.assertEqual(status, 200)
        self.assertIn("可用性报表".encode("utf-8"), body)
        self.assertIn(b"/api/reports", body)

    def test_ingest_events_then_recompute(self):
        batch = [
            {"kind": "observation", "event_id": "s1",
             "ts": "2026-12-08T00:00:00Z", "probe_id": "p-old",
             "probe_version": "probe-v1", "check": "health",
             "status": "UP", "duration_ms": 90},
            {"kind": "observation", "event_id": "s2",
             "ts": "2026-12-08T00:00:20Z", "probe_id": "p-new",
             "probe_version": "probe-v2", "check": "api_health",
             "result": "ok", "duration_ms": 120},
            {"kind": "lifecycle", "ts": "2026-12-08T00:00:00Z",
             "probe_id": "p-old", "action": "start", "to_version": "probe-v1"},
        ]
        status, body = http_post(self.port, "/api/events", batch)
        self.assertEqual(status, 200, body)
        stats = json.loads(body)["ingest"]
        self.assertEqual(stats["inserted"], 2)
        self.assertEqual(stats["lifecycle"], 1)

        # 幂等重投
        status, body = http_post(self.port, "/api/events", batch[:2])
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["ingest"]["duplicated"], 2)

        status, body = http_get(self.port, "/api/reports?window=300")
        self.assertEqual(status, 200)
        bundle = json.loads(body)
        self.assertEqual(bundle["summary"]["canonical_observations"], 2)
        w0 = bundle["windows"][0]
        self.assertEqual(w0["versions_present"], ["probe-v1", "probe-v2"])
        self.assertEqual(w0["cluster_count"], 1)  # 同槽跨代合并
        self.assertEqual(w0["merged_duplicates"], 1)
        self.assertIn("comparability", bundle)

        status, body = http_get(self.port, "/api/comparability")
        self.assertEqual(status, 200)
        self.assertIn("matrix", json.loads(body)["comparability"])

    def test_jsonl_body_ingest(self):
        text = (
            '{"kind":"observation","event_id":"j1","ts":"2026-12-08T01:00:00Z",'
            '"probe_id":"p-old","probe_version":"probe-v2","check":"db_tcp",'
            '"result":"connection_refused"}\n'
            '{"kind":"observation","event_id":"j2","ts":"2026-12-08T01:00:10Z",'
            '"probe_id":"p-old","probe_version":"probe-v2","check":"db_tcp",'
            '"result":"ok","duration_ms":3}\n'
        )
        status, body = http_post(self.port, "/api/events", text.encode("utf-8"),
                                 content_type="application/x-jsonlines")
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["ingest"]["inserted"], 2)

    def test_invalid_capability_registration_returns_400(self):
        bad = {"version": "bad version!", "generation": 1, "adapter": "v2_rich",
               "timeout": {"mode": "deadline", "timeout_ms": 2000}, "checks": []}
        status, body = http_post(self.port, "/api/capabilities", bad)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "capability_invalid")

    def test_health_404(self):
        status, _ = http_get(self.port, "/api/nope")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()

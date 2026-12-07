"""能力登记与解释器/调和规则测试。"""
import unittest

from avreport.capabilities import (
    CapabilityError,
    CapabilityProfile,
    CapabilityRegistry,
    CheckSpec,
    TimeoutSpec,
    build_builtin_profiles,
)
from avreport import model
from avreport.normalize import harmonize_observation, normalize_event


def make_obs(version="probe-v1", **over):
    rec = {
        "kind": "observation", "event_id": "e1",
        "ts": "2026-12-08T00:00:00Z", "probe_id": "p",
        "probe_version": version, "check": "health",
    }
    rec.update(over)
    return rec


class CapabilityRegistryTests(unittest.TestCase):
    def test_builtin_profiles_contracts(self):
        reg = CapabilityRegistry()
        self.assertEqual(reg.versions(), ["probe-v1", "probe-v2"])
        v1 = reg.get("probe-v1")
        v2 = reg.get("probe-v2")
        self.assertEqual(v1.timeout.mode, "connect_only")
        self.assertEqual(v1.timeout.timeout_ms, 1500)
        self.assertEqual(v1.scope_ids(), ["api.health"])
        self.assertEqual(v2.timeout.mode, "deadline")
        self.assertEqual(v2.timeout.timeout_ms, 2000)
        self.assertEqual(v2.scope_ids(),
                         ["api.health", "api.ready", "web.home", "db.tcp"])

    def test_alias_mapping_per_version(self):
        reg = CapabilityRegistry()
        self.assertEqual(reg.get("probe-v1").map_check("health"), "api.health")
        self.assertEqual(reg.get("probe-v2").map_check("db"), "db.tcp")
        self.assertEqual(reg.get("probe-v2").map_check("web_home"), "web.home")
        self.assertIsNone(reg.get("probe-v1").map_check("db_tcp"))

    def test_register_rejects_bad_profile(self):
        reg = CapabilityRegistry()
        bad = CapabilityProfile(
            version="bad version!", generation=1, display_name="x",
            adapter="v2_rich",
            timeout=TimeoutSpec("deadline", 2000, (), "s"),
            checks={},
        )
        with self.assertRaises(CapabilityError):
            reg.register(bad)

    def test_register_rejects_alias_collision(self):
        reg = CapabilityRegistry()
        p = CapabilityProfile(
            version="probe-x", generation=3, display_name="x", adapter="v2_rich",
            timeout=TimeoutSpec("deadline", 1000, (), "x-sem"),
            checks={
                "a.one": CheckSpec("a.one", "A", "t", "http", ("shared",)),
                "b.two": CheckSpec("b.two", "B", "t", "http", ("shared",)),
            },
        )
        with self.assertRaises(CapabilityError):
            reg.register(p)

    def test_register_dict_roundtrip(self):
        reg = CapabilityRegistry()
        data = build_builtin_profiles()["probe-v1"].to_dict()
        data["version"] = "probe-v1-copy"
        p = reg.register_dict(data)
        self.assertEqual(p.version, "probe-v1-copy")
        self.assertIn("probe-v1-copy", reg.versions())


class InterpreterAndHarmonizeTests(unittest.TestCase):
    def setUp(self):
        self.reg = CapabilityRegistry()

    def test_v1_vocabulary(self):
        ok = normalize_event(make_obs(status="UP", duration_ms=120), self.reg)
        self.assertEqual(ok.outcome, model.OUTCOME_OK)
        to = normalize_event(make_obs(status="DOWN", reason="connect_timeout",
                                     duration_ms=1502), self.reg)
        self.assertEqual(to.outcome, model.OUTCOME_FAIL)
        self.assertEqual(to.failure_class, model.FC_TIMEOUT_CONNECT)
        h500 = normalize_event(make_obs(status="DOWN", reason="http_error",
                                        status_code=503), self.reg)
        self.assertEqual(h500.failure_class, model.FC_HTTP_5XX)
        refused = normalize_event(make_obs(status="DOWN", reason="connection_refused"),
                                 self.reg)
        self.assertEqual(refused.failure_class, model.FC_CONN_REFUSED)

    def test_v2_vocabulary(self):
        base = dict(probe_version="probe-v2", check="api_health")
        rt = normalize_event(make_obs(**base, result="read_timeout", duration_ms=2000),
                              self.reg)
        self.assertEqual(rt.failure_class, model.FC_TIMEOUT_READ)
        h = normalize_event(make_obs(**base, result="http_status", status_code=404),
                            self.reg)
        self.assertEqual(h.failure_class, model.FC_HTTP_4XX)
        dns = normalize_event(make_obs(**base, result="dns_error"), self.reg)
        self.assertEqual(dns.failure_class, model.FC_DNS_ERROR)

    def test_unknown_version_and_check(self):
        from avreport.normalize import UnmappedEvent
        u1 = normalize_event(make_obs(probe_version="probe-9"), self.reg)
        self.assertIsInstance(u1, UnmappedEvent)
        u2 = normalize_event(make_obs(probe_version="probe-v1", check="db_tcp"), self.reg)
        self.assertIsInstance(u2, UnmappedEvent)

    def test_harmonize_v1_slow_ok_reclassified(self):
        slow = normalize_event(make_obs(status="UP", duration_ms=2650), self.reg)
        self.assertFalse(slow.reclassified)
        harm = harmonize_observation(slow)
        self.assertTrue(harm.reclassified)
        self.assertEqual(harm.outcome, model.OUTCOME_FAIL)
        self.assertEqual(harm.failure_class, model.FC_TIMEOUT_DEADLINE)
        # 1.5s 的慢响应在 2s deadline 内，不重判
        fast = harmonize_observation(
            normalize_event(make_obs(status="UP", duration_ms=1800), self.reg))
        self.assertEqual(fast.outcome, model.OUTCOME_OK)
        # v2 观测不受调和影响
        v2 = normalize_event(make_obs(probe_version="probe-v2", check="api_health",
                                      result="read_timeout"), self.reg)
        self.assertIs(harmonize_observation(v2), v2)


if __name__ == "__main__":
    unittest.main()

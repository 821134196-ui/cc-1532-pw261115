"""回放命令引擎：按摄入顺序重放场景记录，在 checkpoint 处重算报表并执行不变量自检。

同一条回放路径既服务内置演示场景，也服务 `replay <file.jsonl>` 读到的外部数据。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import model, scenario
from .capabilities import CapabilityRegistry
from .report import ReportBundle, ReportEngine
from .store import Store


@dataclass
class ReplayResult:
    lines: list[dict[str, Any]]
    store: Store
    registry: CapabilityRegistry
    bundles: dict[str, ReportBundle] = field(default_factory=dict)
    checks: list[dict[str, Any]] = field(default_factory=list)
    harm_bundle: ReportBundle | None = None
    idempotency: dict[str, int] = field(default_factory=lambda: {"inserted": 0, "duplicated": 0})

    @property
    def final(self) -> ReportBundle:
        if "after-backfill" in self.bundles:
            return self.bundles["after-backfill"]
        return self.bundles[next(reversed(self.bundles))]

    def all_passed(self) -> bool:
        return bool(self.checks) and all(c["ok"] for c in self.checks)

    def close(self) -> None:
        self.store.close()


def ingest_line(result: ReplayResult, rec: dict[str, Any], engine: ReportEngine,
                *, persist: bool) -> None:
    kind = rec.get("kind", "observation")
    if kind == "checkpoint":
        label = str(rec.get("label") or f"checkpoint-{len(result.bundles) + 1}")
        result.bundles[label] = engine.compute_all(persist=persist)
    elif kind == "capability_registered":
        profile = rec.get("profile") or rec
        result.store.upsert_capability(profile)
        result.registry.register_dict(profile)
    elif kind == "lifecycle":
        result.store.add_lifecycle(rec)
    else:
        result.store.add_raw_event(rec)


def run_replay(
    lines: list[dict[str, Any]],
    *,
    window_seconds: int = model.DEFAULT_WINDOW_SECONDS,
    persist_snapshots: bool = True,
    run_checks: bool = True,
    with_harmonized: bool = True,
    store_path: str = ":memory:",
) -> ReplayResult:
    store = Store(store_path)
    registry = CapabilityRegistry()
    result = ReplayResult(lines=lines, store=store, registry=registry)
    engine = ReportEngine(store, registry, window_seconds=window_seconds)

    saw_checkpoint = False
    for rec in lines:
        if rec.get("kind") == "checkpoint":
            saw_checkpoint = True
        ingest_line(result, rec, engine, persist=persist_snapshots)

    if not saw_checkpoint:
        result.bundles["final"] = engine.compute_all(persist=persist_snapshots)

    if with_harmonized:
        result.harm_bundle = engine.compute_all(
            persist=False, harmonize_to=model.HARMONIZE_SEMANTICS_ID
        )

    # 幂等性：把已存储的观测原样再摄入一遍，必须全部 event_id 冲突忽略。
    obs_records = store.iter_observation_records()
    inserted, duplicated = store.add_raw_events(obs_records)
    result.idempotency = {"inserted": inserted, "duplicated": duplicated}

    if run_checks:
        result.checks = build_self_checks(result)
    return result


def run_demo(**kwargs: Any) -> ReplayResult:
    return run_replay(scenario.build_scenario_lines(), **kwargs)


# ---------------- 自检不变量 ----------------

def build_self_checks(res: ReplayResult) -> list[dict[str, Any]]:
    final = res.final
    s = final.summary
    checks: list[dict[str, Any]] = []

    def add(name: str, cond: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(cond), "detail": detail})

    def w(i: int):
        return final.windows[i]

    try:
        add("观测总量归一为 515 条（含 2 条补报）", s["canonical_observations"] == 515,
            f"实际 {s['canonical_observations']}（原始 {s['raw_observation_records']}）")
        add("跨代同槽聚类后共 385 个样本", s["clusters"] == 385, f"实际 {s['clusters']}")
        add("合并重复记录共 130 条", s["merged_duplicates"] == 130, f"实际 {s['merged_duplicates']}")
        add("语义分歧集中在 W09，共 3 个冲突槽", s["conflicts"] == 3, f"实际 {s['conflicts']}")
        add("无未映射异常事件", s["anomalies"] == 0, f"实际 {s['anomalies']}")
        add("时间网格覆盖 24 个 5 分钟窗口", len(final.windows) == 24, f"实际 {len(final.windows)}")

        before = res.bundles.get("before-backfill")
        wb = before.windows[4] if before else None
        add("补报前 W04 仅有 3 条在流样本且全部正常",
            wb is not None and wb.cluster_count == 3 and wb.overall_fail == 0,
            f"clusters={wb.cluster_count if wb else 'NA'}, fail={wb.overall_fail if wb else 'NA'}")

        w4 = w(4)
        add("补报后 W04 修订号 rev=2", w4.revision == 2, f"rev={w4.revision}")
        add("补报后 W04 可用率 60.0%（ok=3/fail=2，拒连补报）",
            w4.overall_availability_pct == 60.0 and w4.overall_ok == 3 and w4.overall_fail == 2,
            f"avail={w4.overall_availability_pct} ok={w4.overall_ok} fail={w4.overall_fail}")

        add("W00 采用 probe-v1 且属合同组 G01",
            w(0).adopted_version == "probe-v1" and w(0).group_id == "G01",
            f"adopted={w(0).adopted_version} group={w(0).group_id}")
        add("W02 纯 v1 时代 2.6s 慢响应被旧语义判 OK（原生可用率 100%）",
            w(2).checks["api.health"].availability == 100.0 and w(2).conflict_count == 0,
            f"api.health={w(2).checks['api.health'].availability}")

        w6 = w(6)
        add("W06 双代并行：25 原始→20 聚类，采用 v2，合并 5 条 api 重复",
            w6.versions_present == ["probe-v1", "probe-v2"]
            and w6.adopted_version == "probe-v2"
            and w6.raw_count == 25 and w6.cluster_count == 20
            and w6.merged_duplicates == 5,
            f"versions={w6.versions_present} raw={w6.raw_count} clusters={w6.cluster_count} merged={w6.merged_duplicates}")
        w7 = w(7)
        add("W07 同失败双代重复（m35–37 HTTP500）：3 个重复簇合并，窗口失败=3",
            w7.merged_duplicates == 5 and w7.overall_fail == 3
            and w7.checks["api.health"].adopted_fail == 3,
            f"merged={w7.merged_duplicates} fail={w7.overall_fail}")
        w9 = w(9)
        add("W09 旧探针漏判慢响应：3 个跨代语义冲突，采用 v2 后 api.health 可用率 40%",
            w9.conflict_count == 3 and w9.checks["api.health"].conflicts == 3
            and w9.checks["api.health"].availability == 40.0,
            f"conflicts={w9.conflict_count} api_avail={w9.checks['api.health'].availability}")
        w10 = w(10)
        add("W10 旧探针范围外的 db.tcp 拒连只被 v2 记录（3 失败）",
            w10.checks["db.tcp"].adopted_fail == 3 and "db.tcp" not in w(0).coverage["declared_scope"],
            f"db_fail={w10.checks['db.tcp'].adopted_fail}")

        w12 = w(12)
        add("W12 双 v2 同合同重叠：40 原始→20 聚类，合并 20 条，无冲突",
            w12.versions_present == ["probe-v2"] and w12.raw_count == 40
            and w12.cluster_count == 20 and w12.merged_duplicates == 20
            and w12.conflict_count == 0,
            f"raw={w12.raw_count} clusters={w12.cluster_count} merged={w12.merged_duplicates}")

        w17 = w(17)
        add("W17 api.ready 整窗缺失被标记 coverage_gap（覆盖 3/4）",
            w17.coverage["missing_checks"] == ["api.ready"]
            and w17.coverage["complete"] is False
            and any(b["code"] == "coverage_gap" for b in w17.comparability["blockers"]),
            f"missing={w17.coverage['missing_checks']}")
        add("W18 回滚并行期 db.tcp 拒连 2 次", w(18).checks["db.tcp"].adopted_fail == 2,
            f"db_fail={w(18).checks['db.tcp'].adopted_fail}")
        add("W23 v2 新范围 api.ready 捕获 503×2（旧 v1 完全看不到该检查）",
            w(23).checks["api.ready"].adopted_fail == 2
            and w(23).checks["api.ready"].availability == 60.0,
            f"ready_fail={w(23).checks['api.ready'].adopted_fail}")

        gmap = {g.group_id: g.window_indices for g in final.comparability.groups}
        add("合同组 G01 = W00–W05（纯 v1）", gmap.get("G01") == list(range(0, 6)),
            str(gmap.get("G01")))
        add("合同组 G02 = W06–W11 + W16–W19（两次并行同签名）",
            gmap.get("G02") == list(range(6, 12)) + list(range(16, 20)), str(gmap.get("G02")))
        add("合同组 G03 = W12–W15 + W20–W23（纯 v2 合同，探针实例数不同）",
            gmap.get("G03") == list(range(12, 16)) + list(range(20, 24)), str(gmap.get("G03")))

        bmap = {b.version: b.window_indices for b in final.comparability.basis_segments}
        add("v1 原生口径覆盖 W00–W11 与 W16–W19",
            bmap.get("probe-v1") == list(range(0, 12)) + list(range(16, 20)),
            str(bmap.get("probe-v1")))
        add("v2 原生口径连续覆盖 W06–W23", bmap.get("probe-v2") == list(range(6, 24)),
            str(bmap.get("probe-v2")))

        vmap = {(c.a_era, c.b_era): c.verdict for c in final.comparability.matrix}
        add("时代矩阵 E2×E4 = 可直接比较（同为 v1+v2 并行签名）",
            vmap.get(("E2", "E4")) == model.CMP_DIRECT, vmap.get(("E2", "E4"), ""))
        add("时代矩阵 E3×E5 = 可直接比较（同为 v2 合同）",
            vmap.get(("E3", "E5")) == model.CMP_DIRECT, vmap.get(("E3", "E5"), ""))
        add("时代矩阵 E1×E3 = 需调和后比较（v1 vs v2，超时语义/范围不同）",
            vmap.get(("E1", "E3")) == model.CMP_HARMONIZED, vmap.get(("E1", "E3"), ""))
        add("时代矩阵 E1×E2 = 仅共享 v1 公共口径",
            vmap.get(("E1", "E2")) == model.CMP_PARTIAL, vmap.get(("E1", "E2"), ""))

        if res.harm_bundle is not None:
            h = res.harm_bundle
            add("调和重判共 6 条 v1 慢响应（E1 三条 + 并行期三条）",
                h.summary["reclassified"] == 6, f"实际 {h.summary['reclassified']}")
            add("调和口径 W02 api.health 可用率降为 40%",
                h.windows[2].checks["api.health"].availability == 40.0,
                f"实际 {h.windows[2].checks['api.health'].availability}")
            add("调和口径 W09 跨代冲突清零且 api.health=40%",
                h.windows[9].conflict_count == 0
                and h.windows[9].checks["api.health"].availability == 40.0,
                f"conflicts={h.windows[9].conflict_count} avail={h.windows[9].checks['api.health'].availability}")

        add("重复回放幂等：515 条全部 event_id 冲突忽略、0 新增",
            res.idempotency["inserted"] == 0 and res.idempotency["duplicated"] == 515,
            str(res.idempotency))
    except Exception as exc:  # 自检本身出错也要显式失败
        add("自检执行异常", False, f"{type(exc).__name__}: {exc}")
    return checks

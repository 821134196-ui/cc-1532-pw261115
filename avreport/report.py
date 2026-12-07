"""报表重算与可比性分析。

报表是原始事件的纯函数：给定事件库 + 能力登记 + 窗口长度，随时可整体重算。

可比性的核心概念：
- **合同签名 signature**：窗口内实际贡献观测的探针版本集合，每个版本附带
  检查范围与超时语义 ID。签名相同的窗口属于同一合同组，可直接横向比较；
- **口径分段 basis segment**：按单个探针版本（测量口径）追踪其覆盖的窗口，
  例如 v1 口径只覆盖 api.health + connect-only 超时；v2 口径覆盖四项检查 +
  deadline 超时；
- **时代 era**：按探针升降级/并行生命周期切出的时间段，两两给出比较结论
  （直接可比 / 仅公共口径可比 / 需调和 / 不可比）及具体原因。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from . import model
from .capabilities import CapabilityRegistry
from .normalize import (
    CanonicalObs,
    ClusterAdoption,
    UnmappedEvent,
    cluster_window_observations,
    harmonize_observation,
    normalize_event,
)
from .store import Store


@dataclass
class CheckWindowMetrics:
    check_id: str
    label: str
    kind: str
    raw_observations: int = 0
    clusters: int = 0
    adopted_ok: int = 0
    adopted_fail: int = 0
    duplicates_merged: int = 0
    conflicts: int = 0
    reclassified: int = 0
    adopted_version: str | None = None
    native_by_version: dict[str, dict[str, Any]] = field(default_factory=dict)
    source_probes: list[str] = field(default_factory=list)

    @property
    def availability(self) -> float | None:
        total = self.adopted_ok + self.adopted_fail
        return model.pct(self.adopted_ok, total)

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "label": self.label,
            "kind": self.kind,
            "raw_observations": self.raw_observations,
            "clusters": self.clusters,
            "adopted_ok": self.adopted_ok,
            "adopted_fail": self.adopted_fail,
            "availability_pct": self.availability,
            "duplicates_merged": self.duplicates_merged,
            "conflicts": self.conflicts,
            "reclassified": self.reclassified,
            "adopted_version": self.adopted_version,
            "native_by_version": self.native_by_version,
            "source_probes": self.source_probes,
        }


@dataclass
class WindowReport:
    index: int
    start: Any  # datetime
    end: Any
    has_data: bool
    raw_count: int = 0
    canonical_count: int = 0
    anomaly_count: int = 0
    cluster_count: int = 0
    merged_duplicates: int = 0
    conflict_count: int = 0
    reclassified_count: int = 0
    versions_present: list[str] = field(default_factory=list)
    adopted_version: str | None = None
    signature: str = ""
    group_id: str | None = None
    coverage: dict[str, Any] = field(default_factory=dict)
    checks: dict[str, CheckWindowMetrics] = field(default_factory=dict)
    overall_ok: int = 0
    overall_fail: int = 0
    overall_availability_pct: float | None = None
    conservative_availability_pct: float | None = None
    comparability: dict[str, Any] = field(default_factory=dict)
    revision: int = 1

    @property
    def label(self) -> str:
        return model.window_label(self.index)

    @property
    def start_hm(self) -> str:
        return model.format_hm(self.start)

    @property
    def end_hm(self) -> str:
        return model.format_hm(self.end)

    def metrics_payload(self) -> dict[str, Any]:
        """持久化哈希用 payload（不含 revision）。"""
        return self.to_dict(include_revision=False)

    def to_dict(self, include_revision: bool = True) -> dict[str, Any]:
        d: dict[str, Any] = {
            "index": self.index,
            "label": self.label,
            "window_start": model.to_iso(self.start),
            "window_end": model.to_iso(self.end),
            "start_hm": model.format_hm(self.start),
            "end_hm": model.format_hm(self.end),
            "has_data": self.has_data,
            "raw_count": self.raw_count,
            "canonical_count": self.canonical_count,
            "anomaly_count": self.anomaly_count,
            "cluster_count": self.cluster_count,
            "merged_duplicates": self.merged_duplicates,
            "conflict_count": self.conflict_count,
            "reclassified_count": self.reclassified_count,
            "versions_present": self.versions_present,
            "adopted_version": self.adopted_version,
            "signature": self.signature,
            "group_id": self.group_id,
            "coverage": self.coverage,
            "checks": {k: v.to_dict() for k, v in self.checks.items()},
            "overall_ok": self.overall_ok,
            "overall_fail": self.overall_fail,
            "overall_availability_pct": self.overall_availability_pct,
            "conservative_availability_pct": self.conservative_availability_pct,
            "comparability": self.comparability,
        }
        if include_revision:
            d["revision"] = self.revision
        return d


@dataclass
class GroupInfo:
    group_id: str
    signature: str
    label: str
    versions: list[str]
    window_indices: list[int]


@dataclass
class BasisSegment:
    basis_id: str
    version: str
    semantics_id: str
    check_ids: list[str]
    window_indices: list[int]
    runs: list[dict[str, Any]]


@dataclass
class EraInfo:
    era_id: str
    start: Any
    end: Any
    window_indices: list[int]
    composition: list[dict[str, str]]
    versions: list[str]
    label: str


@dataclass
class EraComparison:
    a_era: str
    b_era: str
    a_range: str
    b_range: str
    verdict: str
    shared_bases: list[str]
    reasons: list[str]
    advice: str


@dataclass
class ComparabilityReport:
    groups: list[GroupInfo]
    basis_segments: list[BasisSegment]
    eras: list[EraInfo]
    matrix: list[EraComparison]
    rules: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "groups": [g.__dict__ for g in self.groups],
            "basis_segments": [
                {
                    "basis_id": b.basis_id,
                    "version": b.version,
                    "semantics_id": b.semantics_id,
                    "check_ids": b.check_ids,
                    "window_indices": b.window_indices,
                    "runs": [
                        {
                            "start_index": r["start_index"],
                            "end_index": r["end_index"],
                            "start": model.to_iso(r["start"]),
                            "end": model.to_iso(r["end"]),
                        }
                        for r in b.runs
                    ],
                }
                for b in self.basis_segments
            ],
            "eras": [
                {"era_id": e.era_id,
                 "start": model.to_iso(e.start), "end": model.to_iso(e.end),
                 "window_indices": e.window_indices,
                 "composition": e.composition, "versions": e.versions, "label": e.label}
                for e in self.eras
            ],
            "matrix": [c.__dict__ for c in self.matrix],
            "rules": self.rules,
        }


@dataclass
class ReportBundle:
    generated_at: str
    window_seconds: int
    dedup_tolerance_s: float
    harmonize_to: str | None
    windows: list[WindowReport]
    anomalies: list[dict[str, Any]]
    capabilities: list[dict[str, Any]]
    lifecycle: list[dict[str, Any]]
    comparability: ComparabilityReport
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "window_seconds": self.window_seconds,
            "dedup_tolerance_s": self.dedup_tolerance_s,
            "harmonize_to": self.harmonize_to,
            "summary": self.summary,
            "windows": [w.to_dict() for w in self.windows],
            "anomalies": self.anomalies,
            "capabilities": self.capabilities,
            "lifecycle": self.lifecycle,
            "comparability": self.comparability.to_dict(),
        }


class ReportEngine:
    def __init__(
        self,
        store: Store,
        registry: CapabilityRegistry | None = None,
        window_seconds: int = model.DEFAULT_WINDOW_SECONDS,
        dedup_tolerance_s: float = model.DEFAULT_DEDUP_TOLERANCE_S,
    ) -> None:
        self.store = store
        self.registry = registry or CapabilityRegistry()
        # 登记库里的能力画像（服务启动 / 回放登记过的自定义画像）
        for prof_dict in store.list_capabilities():
            try:
                self.registry.register_dict(prof_dict, source="store")
            except Exception:
                # 损坏的画像不应阻止重算；异常会在归一阶段以未知版本暴露
                pass
        self.window_seconds = window_seconds
        self.dedup_tolerance_s = dedup_tolerance_s

    # ---------------- 主入口 ----------------
    def compute_all(
        self, persist: bool = True, harmonize_to: str | None = None
    ) -> ReportBundle:
        records = self.store.iter_observation_records()
        normalized: list[CanonicalObs] = []
        anomalies: list[UnmappedEvent] = []
        raw_per_window: dict[int, int] = {}

        for rec in records:
            try:
                ts = model.parse_ts(rec["ts"])
            except Exception:
                anomalies.append(UnmappedEvent(rec, "时间戳无法解析"))
                continue
            ws = model.floor_window(ts, self.window_seconds)
            w_idx = int((ws - model.datetime(1970, 1, 1, tzinfo=model.timezone.utc)).total_seconds()
                        // self.window_seconds)
            # 用网格相对索引在下面统一重排；这里先按绝对槽位归集
            raw_per_window[w_idx] = raw_per_window.get(w_idx, 0) + 1
            norm = normalize_event(rec, self.registry, self.window_seconds)
            if isinstance(norm, UnmappedEvent):
                anomalies.append(norm)
                continue
            if harmonize_to is not None:
                norm = harmonize_observation(norm, harmonize_to)
            normalized.append(norm)

        windows = self._build_grid(normalized, anomalies, raw_per_window)
        comp = build_comparability(windows, self.store.list_lifecycle(), self.registry)
        self._enrich_comparability(windows, comp)

        total_raw = self.store.count_raw("observation")
        summary = {
            "raw_observation_records": total_raw,
            "canonical_observations": len(normalized),
            "anomalies": len(anomalies),
            "windows_total": len(windows),
            "windows_with_data": sum(1 for w in windows if w.has_data),
            "windows_complete_coverage": sum(
                1 for w in windows if w.has_data and w.coverage.get("complete")
            ),
            "clusters": sum(w.cluster_count for w in windows),
            "merged_duplicates": sum(w.merged_duplicates for w in windows),
            "conflicts": sum(w.conflict_count for w in windows),
            "reclassified": sum(w.reclassified_count for w in windows),
            "availability_pooled_pct": model.pct(
                sum(w.overall_ok for w in windows),
                sum(w.overall_ok + w.overall_fail for w in windows),
            ),
        }
        bundle = ReportBundle(
            generated_at=model.to_iso(model.utc_now()),
            window_seconds=self.window_seconds,
            dedup_tolerance_s=self.dedup_tolerance_s,
            harmonize_to=harmonize_to,
            windows=windows,
            anomalies=[a.to_dict() for a in anomalies],
            capabilities=self.registry.to_list(),
            lifecycle=self.store.list_lifecycle(),
            comparability=comp,
            summary=summary,
        )
        if persist:
            for w in windows:
                w.revision = self.store.save_window_snapshot(
                    model.to_iso(w.start), self.window_seconds, w.metrics_payload()
                )
        return bundle

    # ---------------- 网格与单窗聚合 ----------------
    def _build_grid(
        self,
        normalized: list[CanonicalObs],
        anomalies: list[UnmappedEvent],
        raw_per_abs_slot: dict[int, int],
    ) -> list[WindowReport]:
        epoch = model.datetime(1970, 1, 1, tzinfo=model.timezone.utc)
        if normalized:
            min_ts = min(o.ts for o in normalized)
            max_ts = max(o.ts for o in normalized)
            grid_start = model.floor_window(min_ts, self.window_seconds)
            grid_end = model.floor_window(max_ts, self.window_seconds) + timedelta(
                seconds=self.window_seconds
            )
        else:
            now = model.utc_now()
            grid_start = model.floor_window(now, self.window_seconds)
            grid_end = grid_start + timedelta(seconds=self.window_seconds)

        total_slots = int((grid_end - grid_start).total_seconds() // self.window_seconds)
        by_window: dict[int, list[CanonicalObs]] = {i: [] for i in range(total_slots)}
        for o in normalized:
            idx = int((o.window_start - grid_start).total_seconds() // self.window_seconds)
            if 0 <= idx < total_slots:
                by_window[idx].append(o)

        anomaly_by_window: dict[int, int] = {}
        for a in anomalies:
            try:
                ts = model.parse_ts(a.record["ts"])
                ws = model.floor_window(ts, self.window_seconds)
                idx = int((ws - grid_start).total_seconds() // self.window_seconds)
                if 0 <= idx < total_slots:
                    anomaly_by_window[idx] = anomaly_by_window.get(idx, 0) + 1
            except Exception:
                continue

        windows: list[WindowReport] = []
        for idx in range(total_slots):
            start = grid_start + timedelta(seconds=self.window_seconds * idx)
            end = start + timedelta(seconds=self.window_seconds)
            win_obs = by_window[idx]
            w = WindowReport(
                index=idx, start=start, end=end, has_data=bool(win_obs),
                anomaly_count=anomaly_by_window.get(idx, 0),
            )
            # 原始记录数：用绝对槽位映射换算到相对索引
            abs_slot = int((start - epoch).total_seconds() // self.window_seconds)
            w.raw_count = raw_per_abs_slot.get(abs_slot, 0)
            w.canonical_count = len(win_obs)
            if not win_obs:
                w.coverage = {"complete": False, "reason": "no_data"}
                windows.append(w)
                continue

            clusters = cluster_window_observations(win_obs, self.dedup_tolerance_s)
            w.cluster_count = len(clusters)

            check_metrics: dict[str, CheckWindowMetrics] = {}
            versions_present: set[str] = set()
            reclassified_total = 0
            for c in clusters:
                adoption = c.adoption(self.registry)
                cm = check_metrics.setdefault(
                    c.check_id,
                    CheckWindowMetrics(
                        check_id=c.check_id,
                        label=next((m.check_label for m in c.members), c.check_id),
                        kind=self.registry.get(c.members[0].probe_version).checks[c.check_id].kind
                        if self.registry.get(c.members[0].probe_version) and
                        c.check_id in self.registry.get(c.members[0].probe_version).checks
                        else "unknown",
                        adopted_version=adoption.adopted_version,
                    ),
                )
                cm.raw_observations += c.raw_count
                cm.clusters += 1
                cm.duplicates_merged += c.merged_duplicates
                if adoption.conflict:
                    cm.conflicts += 1
                    w.conflict_count += 1
                if adoption.outcome == model.OUTCOME_OK:
                    cm.adopted_ok += 1
                    w.overall_ok += 1
                else:
                    cm.adopted_fail += 1
                    w.overall_fail += 1
                if adoption.conservative_outcome == model.OUTCOME_OK:
                    pass
                for m in c.members:
                    versions_present.add(m.probe_version)
                    if m.reclassified:
                        cm.reclassified += 1
                        reclassified_total += 1
                    nv = cm.native_by_version.setdefault(
                        m.probe_version,
                        {"semantics_id": m.semantics_id, "observations": 0, "ok": 0, "fail": 0},
                    )
                    nv["observations"] += 1
                    nv[m.outcome] = nv.get(m.outcome, 0) + 1
                    probe_tag = f"{m.probe_version}@{m.probe_id}"
                    if probe_tag not in cm.source_probes:
                        cm.source_probes.append(probe_tag)

            # 原生口径可用率
            for cm in check_metrics.values():
                for nv in cm.native_by_version.values():
                    nv["availability_pct"] = model.pct(nv["ok"], nv["observations"])
                cm.source_probes.sort()

            w.checks = check_metrics
            w.versions_present = sorted(
                versions_present,
                key=lambda v: (self.registry.get(v).generation if self.registry.get(v) else 99, v),
            )
            w.merged_duplicates = sum(c.merged_duplicates for c in clusters)
            w.reclassified_count = reclassified_total
            w.overall_availability_pct = model.pct(w.overall_ok, w.overall_ok + w.overall_fail)
            cons_ok = sum(
                1 for c in clusters
                if c.adoption(self.registry).conservative_outcome == model.OUTCOME_OK
            )
            w.conservative_availability_pct = model.pct(cons_ok, len(clusters))

            # 采用版本：窗口内最高 generation 的合同（并行期 headline 采用新探针口径）
            w.adopted_version = max(
                w.versions_present,
                key=lambda v: self.registry.get(v).generation if self.registry.get(v) else 0,
            )
            ad_profile = self.registry.get(w.adopted_version)
            observed_by_version: dict[str, list[str]] = {}
            for o in win_obs:
                observed_by_version.setdefault(o.probe_version, []).append(o.check_id)
            observed_by_version = {
                v: sorted(set(ids)) for v, ids in observed_by_version.items()
            }
            declared = ad_profile.scope_ids() if ad_profile else []
            adopted_observed = set(observed_by_version.get(w.adopted_version, []))
            missing = [cid for cid in declared if cid not in adopted_observed]
            source_probes = sorted({
                f"{o.probe_version}@{o.probe_id}" for o in win_obs
            })
            w.coverage = {
                "adopted_version": w.adopted_version,
                "adopted_semantics_id": ad_profile.timeout.semantics_id if ad_profile else None,
                "declared_scope": declared,
                "observed_checks": sorted(
                    {cid for ids in observed_by_version.values() for cid in ids}
                ),
                "observed_checks_by_version": observed_by_version,
                "missing_checks": missing,
                "complete": not missing,
                "source_probes": source_probes,
                "expected_slots_per_check": self.window_seconds // max(
                    ad_profile.sample_interval_s if ad_profile else 60, 1
                ),
            }
            w.signature = " || ".join(
                self.registry.require(v).contract_fragment() if self.registry.get(v)
                else f"{v}[unregistered]"
                for v in w.versions_present
            )
            windows.append(w)
        return windows

    def _enrich_comparability(self, windows: list[WindowReport], comp: ComparabilityReport) -> None:
        group_by_id = {g.group_id: g for g in comp.groups}
        for w in windows:
            if not w.has_data:
                w.comparability = {
                    "group_id": None,
                    "blockers": [{"code": "no_data", "message": "该窗口没有任何归一化观测，无法计算可用率与可比性"}],
                    "same_group_ranges": [],
                }
                continue
            g = group_by_id.get(w.group_id)
            blockers: list[dict[str, str]] = []
            if len(w.versions_present) > 1:
                blockers.append({
                    "code": "mixed_generations",
                    "message": f"窗口内同时存在 {', '.join(w.versions_present)} 两代记录，"
                               "整窗是混合测量合同，不能作为单一序列与纯代窗口直接比较",
                })
            for cid in w.coverage.get("missing_checks", []):
                blockers.append({
                    "code": "coverage_gap",
                    "message": f"采用口径 {w.adopted_version} 声明检查 {cid}，但本窗口无观测"
                               "（探针漏报/检查被跳过），全范围可用率存在覆盖缺口",
                })
            if w.conflict_count:
                blockers.append({
                    "code": "semantic_disagreement",
                    "message": f"{w.conflict_count} 个采样槽存在跨代结论分歧"
                               "（超时含义不同导致旧探针漏判慢响应），已按新高代口径采用并保留冲突明细",
                })
            if w.anomaly_count:
                blockers.append({
                    "code": "unmapped_events",
                    "message": f"{w.anomaly_count} 条记录无法按已登记能力解释，未计入报表",
                })
            same_ranges = []
            if g:
                idxs = g.window_indices
                runs = _runs(idxs)
                same_ranges = [
                    f"W{r[0]:02d}–W{r[1]:02d}" if r[0] != r[1] else f"W{r[0]:02d}"
                    for r in runs
                ]
            w.comparability = {
                "group_id": w.group_id,
                "signature_label": g.label if g else "",
                "same_group_ranges": same_ranges,
                "headline_adopted_version": w.adopted_version,
                "headline_coverage_complete": bool(w.coverage.get("complete")),
                "blockers": blockers,
            }


# ---------------- 可比性构建 ----------------

def _runs(indices: list[int]) -> list[tuple[int, int]]:
    if not indices:
        return []
    runs: list[tuple[int, int]] = []
    start = prev = indices[0]
    for i in indices[1:]:
        if i == prev + 1:
            prev = i
        else:
            runs.append((start, prev))
            start = prev = i
    runs.append((start, prev))
    return runs


def _group_label(versions: list[str], registry: CapabilityRegistry) -> str:
    names = []
    for v in versions:
        p = registry.get(v)
        if p:
            names.append(f"{v}（{len(p.checks)} 检查/{p.timeout.mode} {p.timeout.timeout_ms}ms）")
        else:
            names.append(v)
    if len(versions) == 1:
        return f"单一合同组：{names[0]}"
    return f"混合合同组：" + " + ".join(names)


def derive_eras(
    windows: list[WindowReport],
    lifecycle: list[dict[str, Any]],
    registry: CapabilityRegistry,
) -> list[EraInfo]:
    """按生命周期时间戳切时代；时代构成直接取该时代窗口内实际上报的来源探针。

    这样即使生命周期记录缺失或时间戳与窗口边界略有错位，时代合同也以真实数据为准；
    生命周期事件提供边界（升降级/并行起止）。
    """
    if not windows:
        return []
    grid_start = windows[0].start
    grid_end = windows[-1].end

    cuts = {grid_start, grid_end}
    for e in lifecycle:
        ts = model.parse_ts(e["ts"])
        if grid_start <= ts <= grid_end:
            cuts.add(ts)
    cuts_sorted = sorted(cuts)

    era_list: list[EraInfo] = []
    for ci, cut in enumerate(cuts_sorted[:-1]):
        next_cut = cuts_sorted[ci + 1]
        idxs = [w.index for w in windows if cut <= w.start < next_cut]

        comp_map: dict[str, str] = {}
        for i in idxs:
            for cm in windows[i].checks.values():
                for tag in cm.source_probes:
                    version, _, probe_id = tag.partition("@")
                    if probe_id:
                        comp_map[probe_id] = version

        composition = [
            {"probe_id": pid, "version": ver} for pid, ver in sorted(comp_map.items())
        ]
        versions = sorted({c["version"] for c in composition})
        comp_text = "；".join(f"{c['probe_id']}={c['version']}" for c in composition) or "无活跃探针"
        era_list.append(EraInfo(
            era_id=f"E{len(era_list) + 1}",
            start=cut,
            end=next_cut,
            window_indices=idxs,
            composition=composition,
            versions=versions,
            label=f"{model.format_hm(cut)}–{model.format_hm(next_cut)} {comp_text}",
        ))
    return era_list


def build_comparability(
    windows: list[WindowReport],
    lifecycle: list[dict[str, Any]],
    registry: CapabilityRegistry,
) -> ComparabilityReport:
    # 1) 签名分组
    sig_to_indices: dict[str, list[int]] = {}
    sig_versions: dict[str, list[str]] = {}
    for w in windows:
        if not w.has_data:
            continue
        sig_to_indices.setdefault(w.signature, []).append(w.index)
        sig_versions[w.signature] = list(w.versions_present)
    groups: list[GroupInfo] = []
    for gi, sig in enumerate(sorted(sig_to_indices, key=lambda s: min(sig_to_indices[s])), start=1):
        gid = f"G{gi:02d}"
        idxs = sorted(sig_to_indices[sig])
        for w in windows:
            if w.index in idxs:
                w.group_id = gid
        groups.append(GroupInfo(
            group_id=gid, signature=sig,
            label=_group_label(sig_versions[sig], registry),
            versions=sig_versions[sig], window_indices=idxs,
        ))

    # 2) 单版本口径分段
    basis_segments: list[BasisSegment] = []
    for p in registry.all():
        idxs = [w.index for w in windows if w.has_data and p.version in w.versions_present]
        if not idxs:
            continue
        runs = []
        for a, b in _runs(idxs):
            runs.append({
                "start_index": a, "end_index": b,
                "start": windows[a].start, "end": windows[b].end,
            })
        basis_segments.append(BasisSegment(
            basis_id=f"native:{p.version}",
            version=p.version,
            semantics_id=p.timeout.semantics_id,
            check_ids=p.scope_ids(),
            window_indices=idxs,
            runs=runs,
        ))

    # 3) 时代与 4) 矩阵
    eras = derive_eras(windows, lifecycle, registry)
    matrix = build_era_matrix(eras, registry)

    rules = [
        "同一合同签名（版本集合 + 检查范围 + 超时语义）的窗口可直接横向比较。",
        "并行混合窗口的整窗报表与纯代窗口不属于同一合同；但其中每个版本的原生口径"
        "可跨窗口比较（v1 仅 api.health；v2 为全部四项检查）。",
        "v1 的 connect-only 1500ms 与 v2 的 deadline 2000ms 超时含义不同，"
        "即使公共检查 api.health 也不能直接比较原始可用率。",
        "把 v1 保留的完整耗时按 v2 deadline 重判后可得到单向调和口径，"
        "仅覆盖 api.health，且 v1 截断耗时与未区分读超时构成已知局限。",
        "窗口声明范围内出现无观测检查时标记 coverage_gap，该窗口的全范围结论不可与"
        "完整覆盖窗口直接比较。",
    ]
    return ComparabilityReport(
        groups=groups, basis_segments=basis_segments, eras=eras,
        matrix=matrix, rules=rules,
    )


def _basis_desc(version: str, registry: CapabilityRegistry) -> str:
    p = registry.get(version)
    if not p:
        return version
    return f"{version}（{','.join(p.scope_ids())} / {p.timeout.semantics_id}）"


def build_era_matrix(eras: list[EraInfo], registry: CapabilityRegistry) -> list[EraComparison]:
    matrix: list[EraComparison] = []
    for i in range(len(eras)):
        for j in range(i + 1, len(eras)):
            a, b = eras[i], eras[j]
            sa, sb = set(a.versions), set(b.versions)
            a_range = f"{a.era_id} {model.format_hm(a.start)}–{model.format_hm(a.end)}"
            b_range = f"{b.era_id} {model.format_hm(b.start)}–{model.format_hm(b.end)}"
            reasons: list[str] = []
            shared = sorted(sa & sb)

            if sa == sb:
                verdict = model.CMP_DIRECT
                shared_bases = [_basis_desc(v, registry) for v in sorted(sa)]
                if len(a.composition) != len(b.composition):
                    reasons.append(
                        f"两时代合同版本集合相同（{sorted(sa)}），但活跃探针实例数不同"
                        f"（{len(a.composition)} vs {len(b.composition)}）；"
                        "归一聚类已合并同槽重复记录，按合同口径可比较"
                    )
                reasons.append("检查范围与超时语义完全一致，去重策略一致")
                advice = "可直接比较窗口可用率趋势；重复来源已在聚类中合并"
            elif shared:
                verdict = model.CMP_PARTIAL
                shared_bases = [_basis_desc(v, registry) for v in shared]
                only_a = sorted(sa - sb)
                only_b = sorted(sb - sa)
                if only_a:
                    reasons.append(f"{a.era_id} 独有口径 {only_a}，其检查范围/语义不在 {b.era_id} 中")
                if only_b:
                    reasons.append(f"{b.era_id} 独有口径 {only_b}，其检查范围/语义不在 {a.era_id} 中")
                reasons.append(
                    f"共享口径 {shared} 的合同完全一致，该口径下的窗口指标可横向比较；"
                    "整时代合并可用率因覆盖范围不同不可直接比较"
                )
                advice = "只比较共享版本口径（建议按 check_id 拆分后对比）"
            else:
                # 没有共同版本：检查是否存在可调和的 v1/v2 公共检查
                has_v1 = "probe-v1" in sa or "probe-v1" in sb
                has_v2 = "probe-v2" in sa or "probe-v2" in sb
                if has_v1 and has_v2:
                    verdict = model.CMP_HARMONIZED
                    shared_bases = ["harmonized:api.health（v1 耗时按 v2 deadline=2000ms 重判）"]
                    reasons.append(
                        "两代无共同原生合同：v1 范围仅 api.health 且超时为 connect-only 1500ms；"
                        "v2 范围四项检查且超时为整体 deadline 2000ms"
                    )
                    reasons.append(
                        "公共检查 api.health 上，v1 对 >2000ms 的慢响应记 OK 而 v2 记超时，"
                        "原始可用率不可直接比较"
                    )
                    advice = (
                        "使用 --harmonize 重算的调和口径比较 api.health；"
                        "v2 新增三项检查无 v1 历史，不能跨代比较"
                    )
                else:
                    verdict = model.CMP_NONE
                    shared_bases = []
                    reasons.append(f"两时代使用互不相同且无调和路径的探针版本：{sorted(sa)} vs {sorted(sb)}")
                    advice = "不可比较；需要统一探针合同后重新积累数据"
            matrix.append(EraComparison(
                a_era=a.era_id, b_era=b.era_id, a_range=a_range, b_range=b_range,
                verdict=verdict, shared_bases=shared_bases, reasons=reasons, advice=advice,
            ))
    return matrix

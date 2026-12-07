"""事件归一与跨代去重。

流程：
  原始记录 --CapabilityProfile.adapter--> CanonicalObs（规范 check/outcome/故障类）
           --(可选) harmonize--> 按统一超时合同重判
           --按 (窗口, check) 时间邻近聚类--> SampleCluster（同一观测机会的多条记录）

去重身份不是 event_id（那只解决重复投递），而是“同一检查在同一采样槽位附近的
多条观测”：两代探针并行时对同一故障各发一条，或两代同版本探针重叠覆盖时重复采样，
都在聚类中合并，保留全部来源与计数。聚类采用锚点中心 + 容差（默认 30s，小于采样
间隔 60s 的一半），避免把相邻分钟的样本链式合并。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import model
from .capabilities import CapabilityProfile, CapabilityRegistry


@dataclass
class CanonicalObs:
    event_id: str
    ts: Any  # datetime
    window_start: Any  # datetime
    probe_id: str
    probe_version: str
    semantics_id: str
    adapter: str
    check_id: str
    check_label: str
    outcome: str
    failure_class: str | None
    duration_ms: int | None
    raw: dict[str, Any] = field(default_factory=dict)
    reclassified: bool = False
    reclass_note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "ts": model.to_iso(self.ts),
            "window_start": model.to_iso(self.window_start),
            "probe_id": self.probe_id,
            "probe_version": self.probe_version,
            "semantics_id": self.semantics_id,
            "check_id": self.check_id,
            "check_label": self.check_label,
            "outcome": self.outcome,
            "failure_class": self.failure_class,
            "duration_ms": self.duration_ms,
            "reclassified": self.reclassified,
            "reclass_note": self.reclass_note,
        }


@dataclass
class UnmappedEvent:
    """无法按已登记能力解释的原始记录（不丢弃，进入异常清单）。"""

    record: dict[str, Any]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"event_id": self.record.get("event_id"), "reason": self.reason,
                "probe_version": self.record.get("probe_version"),
                "check": self.record.get("check") or self.record.get("check_id")}


def _http_class(status_code: Any) -> str:
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        return model.FC_UNKNOWN
    if 500 <= code < 600:
        return model.FC_HTTP_5XX
    if 400 <= code < 500:
        return model.FC_HTTP_4XX
    return model.FC_UNKNOWN


# ---------------- 版本相关的结果词表解释器 ----------------

def interpret_v1(rec: dict[str, Any]) -> tuple[str, str | None, int | None]:
    """v1 词表：status=UP/DOWN + reason；超时仅建连。"""
    duration = rec.get("duration_ms")
    duration = int(duration) if duration is not None else None
    status = str(rec.get("status", "")).upper()
    if status == "UP":
        return model.OUTCOME_OK, None, duration
    reason = str(rec.get("reason", "")).lower()
    mapping = {
        "connect_timeout": model.FC_TIMEOUT_CONNECT,
        "timeout": model.FC_TIMEOUT_CONNECT,  # v1 语境下 timeout 即建连超时
        "connection_refused": model.FC_CONN_REFUSED,
        "conn_refused": model.FC_CONN_REFUSED,
        "dns_error": model.FC_DNS_ERROR,
        "dns": model.FC_DNS_ERROR,
        "http_error": _http_class(rec.get("status_code")),
    }
    fc = mapping.get(reason, model.FC_UNKNOWN if reason else model.FC_UNKNOWN)
    return model.OUTCOME_FAIL, fc, duration


def interpret_v2(rec: dict[str, Any]) -> tuple[str, str | None, int | None]:
    """v2 词表：result 细粒度结果 + status_code；超时为整体截止。"""
    duration = rec.get("duration_ms")
    duration = int(duration) if duration is not None else None
    result = str(rec.get("result", "")).lower()
    mapping = {
        "ok": (model.OUTCOME_OK, None),
        "success": (model.OUTCOME_OK, None),
        "connect_timeout": (model.OUTCOME_FAIL, model.FC_TIMEOUT_CONNECT),
        "read_timeout": (model.OUTCOME_FAIL, model.FC_TIMEOUT_READ),
        "timeout": (model.OUTCOME_FAIL, model.FC_TIMEOUT_DEADLINE),
        "connection_refused": (model.OUTCOME_FAIL, model.FC_CONN_REFUSED),
        "conn_refused": (model.OUTCOME_FAIL, model.FC_CONN_REFUSED),
        "dns_error": (model.OUTCOME_FAIL, model.FC_DNS_ERROR),
        "dns": (model.OUTCOME_FAIL, model.FC_DNS_ERROR),
        "http_status": (model.OUTCOME_FAIL, _http_class(rec.get("status_code"))),
        "http_5xx": (model.OUTCOME_FAIL, model.FC_HTTP_5XX),
        "http_4xx": (model.OUTCOME_FAIL, model.FC_HTTP_4XX),
        "error": (model.OUTCOME_FAIL, model.FC_UNKNOWN),
    }
    outcome, fc = mapping.get(result, (model.OUTCOME_FAIL, model.FC_UNKNOWN))
    return outcome, fc, duration


ADAPTERS = {
    "v1_up_down": interpret_v1,
    "v2_rich": interpret_v2,
}


def normalize_event(
    record: dict[str, Any], registry: CapabilityRegistry,
    window_seconds: int = model.DEFAULT_WINDOW_SECONDS,
) -> CanonicalObs | UnmappedEvent:
    version = str(record.get("probe_version", ""))
    profile = registry.get(version)
    if profile is None:
        return UnmappedEvent(record, f"未登记的探针版本 {version!r}")

    raw_check = record.get("check") or record.get("check_id") or record.get("target")
    check_id = profile.map_check(str(raw_check) if raw_check is not None else None)
    if check_id is None:
        return UnmappedEvent(
            record,
            f"版本 {version} 的能力范围中没有检查 {raw_check!r}（范围: {profile.scope_ids()}）",
        )
    spec = profile.checks[check_id]
    interpreter = ADAPTERS.get(profile.adapter)
    if interpreter is None:
        return UnmappedEvent(record, f"版本 {version} 使用未知解释器 {profile.adapter!r}")

    outcome, failure_class, duration = interpreter(record)
    ts = model.parse_ts(record["ts"])
    return CanonicalObs(
        event_id=str(record.get("event_id") or f"{version}:{record.get('ts')}:{raw_check}"),
        ts=ts,
        window_start=model.floor_window(ts, window_seconds),
        probe_id=str(record.get("probe_id", "unknown")),
        probe_version=profile.version,
        semantics_id=profile.timeout.semantics_id,
        adapter=profile.adapter,
        check_id=check_id,
        check_label=spec.label,
        outcome=outcome,
        failure_class=failure_class,
        duration_ms=duration,
        raw=record,
    )


def harmonize_observation(
    obs: CanonicalObs,
    target_semantics_id: str = model.HARMONIZE_SEMANTICS_ID,
    deadline_ms: int = model.HARMONIZE_DEADLINE_MS,
) -> CanonicalObs:
    """把不同超时合同的观测重判到统一目标语义（当前支持 v1 connect-only -> v2 deadline）。

    关键规则：v1 对“建连快、响应慢”的样本记 UP 且保留了完整耗时；若耗时超过
    v2 整体截止阈值，则在调和口径下改判超时。v1 自己报的建连超时/拒绝等结论
    在目标口径下仍然是失败，结论不变（只在聚类层消除词表/语义冲突）。

    局限性（会在报告中声明）：v1 在 1500ms 建连超时处即中止，其 duration 是
    截断值；且 v1 没有区分读超时，反向（v2 -> v1）无法可靠还原，因此调和是
    单向、仅针对公共检查 api.health 的保守重判。
    """
    if obs.semantics_id == target_semantics_id:
        return obs
    if obs.probe_version == "probe-v1" and target_semantics_id == model.HARMONIZE_SEMANTICS_ID:
        if (
            obs.outcome == model.OUTCOME_OK
            and obs.duration_ms is not None
            and obs.duration_ms >= deadline_ms
        ):
            return CanonicalObs(
                **{**obs.__dict__,
                   "outcome": model.OUTCOME_FAIL,
                   "failure_class": model.FC_TIMEOUT_DEADLINE,
                   "reclassified": True,
                   "reclass_note": (
                       f"v1 按 connect-only 语义判 OK（完整耗时 {obs.duration_ms}ms，"
                       f"建连未超时）；按统一 deadline={deadline_ms}ms 重判为整体超时"
                   )},
            )
    return obs


# ---------------- 聚类去重 ----------------

@dataclass
class SampleCluster:
    cluster_id: str
    window_start: Any
    check_id: str
    members: list[CanonicalObs] = field(default_factory=list)
    center_epoch: float = 0.0

    @property
    def raw_count(self) -> int:
        return len(self.members)

    @property
    def merged_duplicates(self) -> int:
        """合并掉的重复记录数 = 成员数 - 1。"""
        return max(0, len(self.members) - 1)

    @property
    def source_versions(self) -> list[str]:
        return sorted({m.probe_version for m in self.members})

    @property
    def source_probes(self) -> list[str]:
        return sorted({f"{m.probe_version}@{m.probe_id}" for m in self.members})

    def adoption(self, registry: CapabilityRegistry) -> "ClusterAdoption":
        return adopt_cluster(self, registry)


@dataclass
class ClusterAdoption:
    outcome: str                 # 采用口径下的样本结论 ok/fail
    adopted_version: str        # 结论来自哪一代（最高 generation）
    adopted_probe: str
    adopted_failure_class: str | None
    conflict: bool
    conflict_notes: list[str] = field(default_factory=list)
    conservative_outcome: str = model.OUTCOME_OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "adopted_version": self.adopted_version,
            "adopted_probe": self.adopted_probe,
            "adopted_failure_class": self.adopted_failure_class,
            "conflict": self.conflict,
            "conflict_notes": self.conflict_notes,
            "conservative_outcome": self.conservative_outcome,
        }


def adopt_cluster(cluster: SampleCluster, registry: CapabilityRegistry) -> ClusterAdoption:
    members = cluster.members
    outcomes = {m.outcome for m in members}
    conflict = len(outcomes) > 1

    def gen_of(m: CanonicalObs) -> int:
        p = registry.get(m.probe_version)
        return p.generation if p else 0

    # 采用最高代能力的判断；同代多个探针不一致时保守取失败。
    top_gen = max(gen_of(m) for m in members)
    top_members = [m for m in members if gen_of(m) == top_gen]
    if len({m.outcome for m in top_members}) > 1:
        adopted = next(m for m in top_members if m.outcome == model.OUTCOME_FAIL)
    else:
        adopted = top_members[0]

    conservative = model.OUTCOME_FAIL if any(
        m.outcome == model.OUTCOME_FAIL for m in members
    ) else model.OUTCOME_OK

    notes: list[str] = []
    if conflict:
        for m in members:
            if m.outcome == model.OUTCOME_OK:
                detail = f"duration={m.duration_ms}ms" if m.duration_ms is not None else "无耗时"
                notes.append(
                    f"{m.probe_version}@{m.probe_id} 判 OK（{m.semantics_id}，{detail}）"
                )
            else:
                label = model.FAILURE_CLASS_LABELS.get(m.failure_class or "", m.failure_class or "")
                notes.append(
                    f"{m.probe_version}@{m.probe_id} 判 FAIL/{label}"
                )
        notes.append(
            f"同一采样槽存在跨合同分歧；采用 {adopted.probe_version} 的结论，"
            f"保守口径为 {conservative.upper()}"
        )

    return ClusterAdoption(
        outcome=adopted.outcome,
        adopted_version=adopted.probe_version,
        adopted_probe=f"{adopted.probe_version}@{adopted.probe_id}",
        adopted_failure_class=adopted.failure_class if adopted.outcome == model.OUTCOME_FAIL else None,
        conflict=conflict,
        conflict_notes=notes,
        conservative_outcome=conservative,
    )


def cluster_window_observations(
    obs_list: list[CanonicalObs],
    tolerance_s: float = model.DEFAULT_DEDUP_TOLERANCE_S,
) -> list[SampleCluster]:
    """对单个窗口内的规范观测按 check 聚类。

    锚点中心贪心：按时间排序后，把每条观测归入中心时间最近且距离 <= tol 的簇；
    否则新开簇。这样 offset 15s 的跨代同槽对会合并，而相距 ~45s 的相邻槽不会链式合并。
    """
    by_check: dict[str, list[CanonicalObs]] = {}
    for obs in obs_list:
        by_check.setdefault(obs.check_id, []).append(obs)

    clusters: list[SampleCluster] = []
    for check_id, obss in by_check.items():
        obss.sort(key=lambda o: (o.ts.timestamp(), o.event_id))
        check_clusters: list[SampleCluster] = []
        centers: list[float] = []
        for obs in obss:
            t = obs.ts.timestamp()
            best_idx = -1
            best_dist = tolerance_s + 1e-9
            for i, c in enumerate(check_clusters):
                dist = abs(t - centers[i])
                if dist < best_dist:
                    best_dist = dist
                    best_idx = i
            if best_idx >= 0:
                c = check_clusters[best_idx]
                c.members.append(obs)
                centers[best_idx] = sum(m.ts.timestamp() for m in c.members) / len(c.members)
                c.center_epoch = centers[best_idx]
            else:
                c = SampleCluster(
                    cluster_id=f"{obs.window_start.isoformat()}|{check_id}|{len(check_clusters)}",
                    window_start=obs.window_start,
                    check_id=check_id,
                    members=[obs],
                    center_epoch=t,
                )
                check_clusters.append(c)
                centers.append(t)
        clusters.extend(check_clusters)
    clusters.sort(key=lambda c: (c.window_start.timestamp(), c.check_id, c.center_epoch))
    return clusters

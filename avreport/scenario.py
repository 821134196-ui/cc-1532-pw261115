"""确定性回放场景：探针反复升降级 + 两代并行 + 历史补报。

时间轴（基准 2026-12-08 00:00 UTC，窗口 5 分钟，W00=00:00–00:05）：

  E1 00:00–00:30 (W00–W05)  仅 p-old@probe-v1（范围仅 api.health，connect-only 1500ms）
     - m08 api.health HTTP 500（v1 原生失败）
     - m12–14 api 慢响应 2600–2740ms：v1 建连快 -> 记 UP（超时语义盲区）
     - m22–23 api 连接被拒：这两条记录被网络分区扣留，作为“历史补报”在 02:05 才到达
  E2 00:30–01:00 (W06–W11)  p-old@v1 与 p-new@v2 并行
     - m33 web.home 502（仅 v2 覆盖的检查）
     - m35–37 api.health 500：两代各一条 -> 同槽重复记录
     - m45–47 api 慢 ~2600ms：v1 记 UP，v2 deadline 2000 记 read_timeout（分歧/漏判）
     - m52–54 db.tcp 拒绝（仅 v2 覆盖）
  E3 01:00–01:20 (W12–W15)  p-old 升级 v2，p-new 仍 v2（同合同双探针，重复采样被聚类合并）
     - m65–66 api.health 慢超时：两个 v2 都报 read_timeout
  E4 01:20–01:40 (W16–W19)  p-old 回滚 downgrade 到 v1，再次并行
     - m82–83 api.health 500 双代重复
     - m85–89 p-new 的 api.ready 整窗无上报（覆盖缺口 W17）
     - m92–93 db.tcp 拒绝（仅 v2）
  E5 01:40–02:00 (W20–W23)  p-old 重新升级 v2，p-new 退役（v2 单探针）
     - m116–117 api.ready HTTP 503（新范围才能发现的依赖故障）

文件是 JSONL；checkpoint 行供回放命令在“补报前/后”分别重算并对比修订。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .capabilities import build_builtin_profiles
from . import model

BASE = datetime(2026, 12, 8, 0, 0, 0, tzinfo=timezone.utc)


def at(minute: int, second: int = 0) -> datetime:
    return BASE + timedelta(minutes=minute, seconds=second)


def iso(dt: datetime) -> str:
    return model.to_iso(dt)


class _Jitter:
    """确定性伪抖动（不依赖随机种子，保证回放可复现）。"""

    def __init__(self) -> None:
        self.n = 0

    def sec(self, mod: int = 6) -> int:
        self.n += 1
        return (self.n * 37 + 11) % mod


def _obs(
    event_id: str,
    minute: int,
    probe_id: str,
    version: str,
    check_raw: str,
    *,
    offset_s: int = 0,
    jitter_s: int = 0,
    ingest_delay_s: int = 12,
    **fields: Any,
) -> dict[str, Any]:
    ts = at(minute, offset_s + jitter_s)
    ingest = ts + timedelta(seconds=ingest_delay_s + (jitter_s % 5))
    rec: dict[str, Any] = {
        "kind": "observation",
        "event_id": event_id,
        "ts": iso(ts),
        "ingest_ts": iso(ingest),
        "probe_id": probe_id,
        "probe_version": version,
        "check": check_raw,
    }
    rec.update(fields)
    return rec


def _capability_lines() -> list[dict[str, Any]]:
    return [
        {
            "kind": "capability_registered",
            "ts": iso(at(0)),
            "ingest_ts": iso(at(0, 1)),
            "profile": p.to_dict(),
        }
        for p in build_builtin_profiles().values()
    ]


def _lifecycle_lines() -> list[dict[str, Any]]:
    return [
        {"kind": "lifecycle", "ts": iso(at(0)), "probe_id": "p-old",
         "action": "start", "from_version": None, "to_version": "probe-v1",
         "note": "旧探针代理首次上线，登记 v1 能力"},
        {"kind": "lifecycle", "ts": iso(at(30)), "probe_id": "p-new",
         "action": "start", "from_version": None, "to_version": "probe-v2",
         "note": "新探针代理灰度上线 v2，与旧代并行运行"},
        {"kind": "lifecycle", "ts": iso(at(60)), "probe_id": "p-old",
         "action": "upgrade", "from_version": "probe-v1", "to_version": "probe-v2",
         "note": "p-old 升级到 v2，全量切换窗口开始"},
        {"kind": "lifecycle", "ts": iso(at(80)), "probe_id": "p-old",
         "action": "downgrade", "from_version": "probe-v2", "to_version": "probe-v1",
         "note": "升级后异常，p-old 回滚到 v1（第一次反复升降级）"},
        {"kind": "lifecycle", "ts": iso(at(100)), "probe_id": "p-old",
         "action": "upgrade", "from_version": "probe-v1", "to_version": "probe-v2",
         "note": "问题修复后 p-old 再次升级 v2"},
        {"kind": "lifecycle", "ts": iso(at(100)), "probe_id": "p-new",
         "action": "stop", "from_version": "probe-v2", "to_version": None,
         "note": "灰度探针 p-new 退役，v2 由 p-old 独立承担"},
    ]


def _v1_health(j: _Jitter, minute: int, eid_prefix: str, **over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {"status": "UP", "duration_ms": 40 + (minute * 13) % 90}
    fields.update(over)
    return _obs(
        f"evt-{eid_prefix}-m{minute:03d}", minute, "p-old", "probe-v1", "health",
        offset_s=0, jitter_s=j.sec(), **fields,
    )


def _tag_seed(tag: str) -> int:
    return sum(ord(c) for c in tag) % 120


def _v2_check(j: _Jitter, minute: int, probe: str, check_raw: str, check_tag: str,
              eid_prefix: str, offset_s: int, **over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "result": "ok",
        "duration_ms": 60 + (minute * 17 + _tag_seed(check_tag)) % 260,
    }
    fields.update(over)
    return _obs(
        f"evt-{eid_prefix}-m{minute:03d}-{check_tag}", minute, probe, "probe-v2", check_raw,
        offset_s=offset_s, jitter_s=j.sec(), **fields,
    )


def build_scenario_records() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """返回 (live_records 按生成顺序, backfill_records)。"""
    j = _Jitter()
    live: list[dict[str, Any]] = []

    # ---------- E1：纯 v1（m0–29），m22/23 扣留为补报 ----------
    for m in range(0, 30):
        if m in (22, 23):
            continue  # 这两条走 backfill 批次
        if m == 8:
            live.append(_v1_health(j, m, "v1-e1", status="DOWN", reason="http_error",
                                   status_code=500, duration_ms=88))
        elif m in (12, 13, 14):
            live.append(_v1_health(j, m, "v1-e1", status="UP",
                                   duration_ms=2600 + (m - 12) * 70))
        else:
            live.append(_v1_health(j, m, "v1-e1"))

    # ---------- E2：并行（m30–59） ----------
    for m in range(30, 60):
        # p-old v1，相位 :00
        if m in (35, 36, 37):
            live.append(_v1_health(j, m, "v1-e2", status="DOWN", reason="http_error",
                                   status_code=500, duration_ms=60 + (m % 5) * 10))
        elif m in (45, 46, 47):
            live.append(_v1_health(j, m, "v1-e2", status="UP",
                                   duration_ms=2620 + (m - 45) * 60))
        else:
            live.append(_v1_health(j, m, "v1-e2"))
        # p-new v2，相位 :15，四项检查
        if m in (35, 36, 37):
            live.append(_v2_check(j, m, "p-new", "api_health", "health", "v2new-e2", 15,
                                  result="http_status", status_code=500, duration_ms=55))
        elif m in (45, 46, 47):
            live.append(_v2_check(j, m, "p-new", "api_health", "health", "v2new-e2", 15,
                                  result="read_timeout", duration_ms=2000))
        else:
            live.append(_v2_check(j, m, "p-new", "api_health", "health", "v2new-e2", 15))
        live.append(_v2_check(j, m, "p-new", "api_ready", "ready", "v2new-e2", 15,
                              duration_ms=180 + (m * 11) % 220))
        if m == 33:
            live.append(_v2_check(j, m, "p-new", "web_home", "web", "v2new-e2", 15,
                                 result="http_status", status_code=502, duration_ms=35))
        else:
            live.append(_v2_check(j, m, "p-new", "web_home", "web", "v2new-e2", 15))
        if m in (52, 53, 54):
            live.append(_v2_check(j, m, "p-new", "db_tcp", "db", "v2new-e2", 15,
                                 result="connection_refused", duration_ms=2 + (m % 3)))
        else:
            live.append(_v2_check(j, m, "p-new", "db_tcp", "db", "v2new-e2", 15,
                                  duration_ms=1 + (m % 7)))

    # ---------- E3：双 v2（m60–79） ----------
    for m in range(60, 80):
        for probe, prefix, off in (("p-old", "v2old-e3", 0), ("p-new", "v2new-e3", 15)):
            if m in (65, 66):
                live.append(_v2_check(j, m, probe, "api_health", "health", prefix, off,
                                      result="read_timeout", duration_ms=2000))
            else:
                live.append(_v2_check(j, m, probe, "api_health", "health", prefix, off))
            live.append(_v2_check(j, m, probe, "api_ready", "ready", prefix, off,
                                  duration_ms=150 + (m * 7) % 200))
            live.append(_v2_check(j, m, probe, "web_home", "web", prefix, off))
            live.append(_v2_check(j, m, probe, "db_tcp", "db", prefix, off,
                                  duration_ms=1 + (m % 5)))

    # ---------- E4：回滚后再次并行（m80–99） ----------
    for m in range(80, 100):
        if m in (82, 83):
            live.append(_v1_health(j, m, "v1-e4", status="DOWN", reason="http_error",
                                   status_code=500, duration_ms=70))
        else:
            live.append(_v1_health(j, m, "v1-e4"))
        if m in (82, 83):
            live.append(_v2_check(j, m, "p-new", "api_health", "health", "v2new-e4", 15,
                                  result="http_status", status_code=500, duration_ms=64))
        else:
            live.append(_v2_check(j, m, "p-new", "api_health", "health", "v2new-e4", 15))
        # api.ready 在 W17（m85–89）整窗缺失
        if not (85 <= m <= 89):
            live.append(_v2_check(j, m, "p-new", "api_ready", "ready", "v2new-e4", 15,
                                  duration_ms=200 + (m * 3) % 180))
        live.append(_v2_check(j, m, "p-new", "web_home", "web", "v2new-e4", 15))
        if m in (92, 93):
            live.append(_v2_check(j, m, "p-new", "db_tcp", "db", "v2new-e4", 15,
                                 result="connection_refused", duration_ms=3))
        else:
            live.append(_v2_check(j, m, "p-new", "db_tcp", "db", "v2new-e4", 15))

    # ---------- E5：v2 单探针（m100–119） ----------
    for m in range(100, 120):
        live.append(_v2_check(j, m, "p-old", "api_health", "health", "v2old-e5", 0))
        if m in (116, 117):
            live.append(_v2_check(j, m, "p-old", "api_ready", "ready", "v2old-e5", 0,
                                  result="http_status", status_code=503, duration_ms=210))
        else:
            live.append(_v2_check(j, m, "p-old", "api_ready", "ready", "v2old-e5", 0,
                                  duration_ms=160 + (m * 5) % 200))
        live.append(_v2_check(j, m, "p-old", "web_home", "web", "v2old-e5", 0))
        live.append(_v2_check(j, m, "p-old", "db_tcp", "db", "v2old-e5", 0,
                              duration_ms=2 + (m % 4)))

    # ---------- 历史补报批次：m22/23 的 v1 拒连记录，02:05 才摄入 ----------
    backfill = [
        _obs("evt-backfill-v1-m022", 22, "p-old", "probe-v1", "health",
             offset_s=2, jitter_s=0, ingest_delay_s=0,
             ingest_ts=iso(at(125, 5)),  # 覆盖默认 ingest 计算
             status="DOWN", reason="connection_refused", duration_ms=3),
        _obs("evt-backfill-v1-m023", 23, "p-old", "probe-v1", "health",
             offset_s=2, jitter_s=0, ingest_delay_s=0,
             ingest_ts=iso(at(125, 9)),
             status="DOWN", reason="connection_refused", duration_ms=2),
    ]
    return live, backfill


def build_scenario_lines() -> list[dict[str, Any]]:
    """生成完整 JSONL 记录序列（含 checkpoint 标记），顺序即摄入顺序。"""
    live, backfill = build_scenario_records()
    lines: list[dict[str, Any]] = []
    lines.extend(_capability_lines())
    lines.extend(_lifecycle_lines())
    lines.extend(live)
    lines.append({
        "kind": "checkpoint",
        "label": "before-backfill",
        "ts": iso(at(121)),
        "note": "实时流结束、补报到达前的报表快照点",
    })
    lines.extend(backfill)
    lines.append({
        "kind": "checkpoint",
        "label": "after-backfill",
        "ts": iso(at(126)),
        "note": "历史补报摄入并重算后的最终快照点",
    })
    return lines


def write_scenario_jsonl(path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for rec in build_scenario_lines():
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return path


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with Path(path).open("r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{lineno} 不是合法 JSON: {exc}") from exc
    return records

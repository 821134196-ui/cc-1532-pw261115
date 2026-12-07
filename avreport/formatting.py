"""把 ReportBundle / 回放结果渲染成中文终端报告（零依赖，按显示宽度对齐 CJK）。"""
from __future__ import annotations

from typing import Any, Sequence

from . import model
from .report import ReportBundle, WindowReport


def _table(columns: Sequence[tuple[str, int, str]], rows: Sequence[Sequence[str]]) -> str:
    """columns: (表头, 显示宽度, left/right/center)。"""
    sep = "-" * sum(w for _, w, _ in columns) + "-" * (3 * (len(columns) - 1))
    header = " | ".join(
        model.pad(title, w, align) for title, w, align in columns
    )
    lines = [header, sep]
    for row in rows:
        cells = []
        for (_, w, align), val in zip(columns, row):
            cells.append(model.pad("" if val is None else str(val), w, align))
        lines.append(" | ".join(cells))
    return "\n".join(lines)


def _bar_cell(pct: float | None, width: int = 10) -> str:
    if pct is None:
        return "无数据 " + "░" * width
    return f"{pct:5.1f}% {model.bar(pct, width)}"


# ---------------- 各区块 ----------------

def render_capabilities(bundle: ReportBundle) -> str:
    out = ["【1】探针能力登记（测量合同）"]
    for p in bundle.capabilities:
        t = p["timeout"]
        out.append(
            f"  ● {p['version']}（generation={p['generation']}）{p['display_name']}"
        )
        out.append(
            f"    超时语义: mode={t['mode']} timeout_ms={t['timeout_ms']} "
            f"覆盖=[{', '.join(t['covers'])}] 语义ID={t['semantics_id']}"
        )
        out.append(f"    采样间隔: {p.get('sample_interval_s', 60)}s；结果解释器: {p['adapter']}")
        out.append(f"    检查范围（{len(p['checks'])} 项）:")
        for c in p["checks"]:
            aliases = ", ".join(c["raw_names"]) or c["check_id"]
            out.append(
                f"      - {c['check_id']} [{c['kind']}] {c['label']}\n"
                f"          target={c['target']}；原始检查名别名: {aliases}"
            )
        if p.get("notes"):
            out.append(f"    说明: {p['notes']}")
    return "\n".join(out)


def render_timeline(bundle: ReportBundle) -> str:
    out = ["【2】探针升降级 / 并行时间线"]
    if bundle.lifecycle:
        for e in bundle.lifecycle:
            ts = model.parse_ts(e["ts"])
            trans = ""
            if e.get("from_version") or e.get("to_version"):
                trans = f"  {e.get('from_version') or '—'} → {e.get('to_version') or '退役'}"
            note = f"  # {e['note']}" if e.get("note") else ""
            out.append(
                f"  {model.format_hms(ts)}  {e.get('probe_id'):<6} "
                f"{e.get('action'):<10}{trans}{note}"
            )
    comp = bundle.comparability
    if comp.eras:
        out.append("  派生时代分段（边界均与 5 分钟窗口对齐）:")
        rows = []
        for era in comp.eras:
            win_text = ",".join(f"W{i:02d}" for i in era.window_indices) or "—"
            comp_text = "；".join(
                f"{c['probe_id']}={c['version']}" for c in era.composition
            ) or "无活跃探针"
            rows.append([
                era.era_id,
                f"{model.format_hm(era.start)}–{model.format_hm(era.end)}",
                win_text,
                comp_text,
                ",".join(era.versions) or "—",
            ])
        out.append(_table(
            [("时代", 6, "center"), ("时间范围(UTC)", 16, "center"),
             ("统计窗口", 22, "left"), ("活跃探针/版本", 46, "left"),
             ("合同版本", 20, "left")],
            rows,
        ))
    return "\n".join(out)


def render_self_checks(checks: Sequence[dict[str, Any]]) -> str:
    out = ["【3】回放自检（不变量断言）"]
    passed = sum(1 for c in checks if c["ok"])
    for c in checks:
        mark = "PASS" if c["ok"] else "FAIL"
        out.append(f"  [{mark}] {c['name']}" + (f" — {c['detail']}" if c.get("detail") else ""))
    out.append(f"  合计 {passed}/{len(checks)} 通过")
    return "\n".join(out)


def _compact_cmp(w: WindowReport) -> str:
    blockers = w.comparability.get("blockers", [])
    codes = {b["code"]: b for b in blockers}
    tags: list[str] = []
    if "mixed_generations" in codes:
        tags.append("双代混合合同")
    if "coverage_gap" in codes:
        msg = codes["coverage_gap"]["message"]
        missing = w.coverage.get("missing_checks", [])
        tags.append(f"覆盖缺口:{','.join(missing) if missing else msg[:20]}")
    if "semantic_disagreement" in codes:
        tags.append(f"语义分歧×{w.conflict_count}")
    if "unmapped_events" in codes:
        tags.append(f"未映射记录×{w.anomaly_count}")
    if not tags:
        tags.append("单一合同·无阻断")
    ranges = w.comparability.get("same_group_ranges", [])
    if ranges:
        tags.append("同组 " + ",".join(ranges))
    return "；".join(tags)


def render_window_table(bundle: ReportBundle) -> str:
    out = [f"【4】统计窗口明细（窗口长度 {bundle.window_seconds}s；去重容差 {bundle.dedup_tolerance_s:g}s"
           + (f"；调和口径={bundle.harmonize_to}" if bundle.harmonize_to else "；原生口径") + "）"]
    rows = []
    for w in bundle.windows:
        if not w.has_data:
            rows.append([
                w.label, f"{w.start_hm}–{w.end_hm}", "—", "—", "—",
                "0→0", "0", "0", "无数据", "no_data 无法比较",
            ])
            continue
        cov = w.coverage
        adopted = cov.get("adopted_version") or w.adopted_version or "—"
        declared = cov.get("declared_scope", [])
        observed = cov.get("observed_checks_by_version", {}).get(adopted, [])
        cov_text = f"{len(observed)}/{len(declared)}"
        if cov.get("missing_checks"):
            cov_text += " 缺:" + ",".join(cov["missing_checks"])
        group_short = {
            ("probe-v1",): "仅v1",
            ("probe-v2",): "仅v2",
            ("probe-v1", "probe-v2"): "v1+v2混合",
        }.get(tuple(w.versions_present), "+".join(w.versions_present))
        adopted_text = adopted + ("*" if len(w.versions_present) > 1 else "")
        rows.append([
            f"{w.label} {w.start_hm}–{w.end_hm}",
            adopted_text,
            f"{w.group_id}·{group_short}",
            cov_text,
            f"{w.raw_count}→{w.cluster_count}",
            str(w.merged_duplicates),
            str(w.conflict_count),
            _bar_cell(w.overall_availability_pct),
            _compact_cmp(w),
        ])
    out.append(_table(
        [("窗口(UTC)", 16, "left"), ("采用版本", 11, "left"), ("合同组", 13, "left"),
         ("覆盖(实/应)", 22, "left"), ("原始→聚类", 10, "right"),
         ("合并重复", 7, "right"), ("冲突", 5, "right"),
         ("采用口径可用率", 18, "left"), ("可比性结论/原因", 46, "left")],
        rows,
    ))
    out.append("  注: 采用版本* 表示窗口内两代并存，headline 采用最高代 probe-v2 合同；"
               "「原始→聚类」的差值即跨探针同槽合并的重复记录数。")
    return "\n".join(out)


def render_window_comparability_detail(bundle: ReportBundle) -> str:
    out = ["【5】每个窗口的采用版本、覆盖范围与不可比较原因（逐条）"]
    for w in bundle.windows:
        if not w.has_data:
            out.append(f"  {w.label} {w.start_hm}–{w.end_hm}: 无任何观测，无法计算。")
            continue
        cov = w.coverage
        out.append(
            f"  {w.label} {w.start_hm}–{w.end_hm} | 采用版本={w.adopted_version}"
            f"（语义 {cov.get('adopted_semantics_id')}）| 合同组={w.group_id}"
            f"（{w.comparability.get('signature_label', '')}）| 报表修订 rev={w.revision}"
        )
        out.append(
            f"      覆盖范围: 声明 {len(cov.get('declared_scope', []))} 项 "
            f"{cov.get('declared_scope', [])}；实际观测 {cov.get('observed_checks', [])}"
            + (f"；缺失 {cov.get('missing_checks')}" if cov.get("missing_checks") else "；覆盖完整")
        )
        out.append(
            f"      计数: 原始记录 {w.raw_count}，规范观测 {w.canonical_count}，"
            f"去重聚类 {w.cluster_count}，合并重复 {w.merged_duplicates}，"
            f"跨代冲突 {w.conflict_count}，调和重判 {w.reclassified_count}；"
            f"采用口径可用率 {w.overall_availability_pct}% "
            f"(ok={w.overall_ok}, fail={w.overall_fail})，"
            f"保守口径 {w.conservative_availability_pct}%"
        )
        ranges = w.comparability.get("same_group_ranges", [])
        if ranges:
            out.append(f"      横向比较: 与同合同组窗口 {', '.join(ranges)} 可直接比较（签名一致）。")
        blockers = w.comparability.get("blockers", [])
        if blockers:
            for b in blockers:
                out.append(f"      不可直接比较原因[{b['code']}]: {b['message']}")
        else:
            out.append("      可比性: 窗口内单一合同且覆盖完整，无阻断因素。")
        for cid, cm in w.checks.items():
            native = "; ".join(
                f"{v}: {nv['observations']}样本 可用率{nv.get('availability_pct')}%"
                for v, nv in cm.native_by_version.items()
            )
            out.append(
                f"        - {cid}: 聚类{cm.clusters} (采用 ok={cm.adopted_ok}/fail={cm.adopted_fail}, "
                f"可用率{cm.availability}%)；合并重复{cm.duplicates_merged}，冲突{cm.conflicts}；"
                f"原生口径[{native}]；来源 {', '.join(cm.source_probes)}"
            )
    return "\n".join(out)


def render_comparability_ranges(bundle: ReportBundle) -> str:
    c = bundle.comparability
    out = ["【6】可横向比较的时间范围（按测量口径）"]
    out.append("  合同组（整窗签名相同 -> 组内窗口可直接横向比较）:")
    for g in c.groups:
        runs = []
        idxs = g.window_indices
        if idxs:
            start = prev = idxs[0]
            for i in idxs[1:]:
                if i == prev + 1:
                    prev = i
                else:
                    runs.append((start, prev))
                    start = prev = i
            runs.append((start, prev))
        range_text = ", ".join(
            f"W{a:02d}" if a == b else f"W{a:02d}–W{b:02d}" for a, b in runs
        )
        out.append(f"    {g.group_id} [{range_text}] {g.label}")
        out.append(f"        签名: {g.signature}")
    out.append("  单版本原生口径分段（同一探针合同跨窗口比较）:")
    for bs in c.basis_segments:
        run_text = []
        for r in bs.runs:
            run_text.append(
                f"{model.format_hm(r['start'])}–{model.format_hm(r['end'])} "
                f"(W{r['start_index']:02d}–W{r['end_index']:02d})"
            )
        out.append(f"    {bs.basis_id} | 语义={bs.semantics_id} | 范围={bs.check_ids}")
        out.append(f"        覆盖窗口: {','.join(f'W{i:02d}' for i in bs.window_indices)}")
        out.append(f"        连续时间段: {'; '.join(run_text)}")
    out.append("  比较规则:")
    for i, rule in enumerate(c.rules, 1):
        out.append(f"    {i}. {rule}")
    return "\n".join(out)


def render_era_matrix(bundle: ReportBundle) -> str:
    out = ["【7】时代范围两两比较矩阵"]
    short = {
        model.CMP_DIRECT: "直接可比",
        model.CMP_PARTIAL: "公共口径",
        model.CMP_HARMONIZED: "需调和",
        model.CMP_NONE: "不可比",
    }
    eras = bundle.comparability.eras
    header = "        " + "".join(model.pad(e.era_id, 10, "center") for e in eras)
    out.append("  矩阵（行 vs 列）:")
    out.append(header)
    verdict_map = {}
    for cmp_ in bundle.comparability.matrix:
        verdict_map[(cmp_.a_era, cmp_.b_era)] = cmp_.verdict
    for e in eras:
        cells = []
        for e2 in eras:
            if e.era_id == e2.era_id:
                cells.append(model.pad("—", 10, "center"))
            else:
                key = (e.era_id, e2.era_id)
                v = verdict_map.get(key) or verdict_map.get((e2.era_id, e.era_id))
                cells.append(model.pad(short.get(v, v or "?"), 10, "center"))
        out.append(model.pad(e.era_id, 8, "left") + "".join(cells))
    out.append("  逐对结论与原因:")
    for cmp_ in bundle.comparability.matrix:
        out.append(
            f"    {cmp_.a_era}({cmp_.a_range})  ×  {cmp_.b_era}({cmp_.b_range})"
            f" => 【{model.CMP_LABELS.get(cmp_.verdict, cmp_.verdict)}】"
        )
        if cmp_.shared_bases:
            out.append(f"        共享/可用口径: {'; '.join(cmp_.shared_bases)}")
        for r in cmp_.reasons:
            out.append(f"        原因: {r}")
        out.append(f"        建议: {cmp_.advice}")
    return "\n".join(out)


def render_checkpoint_diff(before: ReportBundle | None, after: ReportBundle,
                           backfill_desc: str = "") -> str:
    out = ["【8】历史补报与报表重算对比"]
    if backfill_desc:
        out.append(f"  补报内容: {backfill_desc}")
    if before is None:
        out.append("  （无补报前快照）")
        return "\n".join(out)
    before_map = {w.index: w for w in before.windows}
    changed = []
    for w in after.windows:
        b = before_map.get(w.index)
        if b is None:
            changed.append((w.index, None, w))
            continue
        if (b.raw_count, b.canonical_count, b.cluster_count, b.overall_ok,
                b.overall_fail, b.overall_availability_pct, b.revision) != (
                w.raw_count, w.canonical_count, w.cluster_count, w.overall_ok,
                w.overall_fail, w.overall_availability_pct, w.revision):
            changed.append((w.index, b, w))
    if not changed:
        out.append("  补报未改变任何窗口指标。")
        return "\n".join(out)
    for idx, b, w in changed:
        out.append(f"  窗口 {w.label} {w.start_hm}–{w.end_hm} 发生重算修订 (rev {b.revision if b else '?'} → rev {w.revision}):")
        if b:
            out.append(
                f"    重算前: 原始 {b.raw_count} / 规范 {b.canonical_count} / 聚类 {b.cluster_count}；"
                f"可用率 {b.overall_availability_pct}% (ok={b.overall_ok}, fail={b.overall_fail})"
            )
        out.append(
            f"    重算后: 原始 {w.raw_count} / 规范 {w.canonical_count} / 聚类 {w.cluster_count}；"
            f"可用率 {w.overall_availability_pct}% (ok={w.overall_ok}, fail={w.overall_fail})"
        )
        for cid, cm in w.checks.items():
            bcm = b.checks.get(cid) if b else None
            old = f"{bcm.availability}% (ok={bcm.adopted_ok}/fail={bcm.adopted_fail})" if bcm else "无"
            out.append(
                f"    检查 {cid}: 前 {old} -> 后 {cm.availability}% "
                f"(ok={cm.adopted_ok}/fail={cm.adopted_fail})"
            )
    unchanged_rev = sum(1 for w in after.windows if w.revision == 1)
    out.append(f"  其余 {len(after.windows) - len(changed)} 个窗口内容哈希未变，修订号保持不变"
               f"（其中 rev=1 的窗口 {unchanged_rev} 个）。")
    return "\n".join(out)


def render_harmonized(native: ReportBundle, harm: ReportBundle) -> str:
    out = ["【9】超时语义调和对照（v1 完整耗时按 v2 deadline=2000ms 单向重判，仅 api.health）"]
    nat_map = {w.index: w for w in native.windows}
    rows = []
    focus = [i for i, w in enumerate(harm.windows)
             if w.reclassified_count or w.conflict_count or i in (2, 4, 9)]
    for i in focus:
        nw = nat_map[i]
        hw = harm.windows[i]
        napi = nw.checks.get("api.health")
        hapi = hw.checks.get("api.health")
        v1native = napi.native_by_version.get("probe-v1", {}) if napi else {}
        rows.append([
            f"W{i:02d} {hw.start_hm}",
            f"{v1native.get('availability_pct', '—')}% ({v1native.get('ok', '?')}/{v1native.get('observations', '?')})",
            f"{napi.availability if napi else '—'}% 冲突{napi.conflicts if napi else 0}",
            f"{hapi.availability if hapi else '—'}% 重判{hapi.reclassified if hapi else 0} 冲突{hapi.conflicts if hapi else 0}",
        ])
    out.append(_table(
        [("窗口", 12, "left"), ("v1 原生 api.health", 20, "center"),
         ("原生采用(聚类)", 20, "center"), ("调和后 api.health", 24, "center")],
        rows,
    ))
    out.append(
        f"  调和共重判 {harm.summary['reclassified']} 条 v1 慢响应记录；"
        f"调和后剩余跨代冲突 {harm.summary['conflicts']} 个（原生为 {native.summary['conflicts']} 个）。"
    )
    out.append("  局限: v1 在 1500ms 建连超时处截断 duration，且不区分读超时；"
               "调和只能把 v1 的 OK 慢样本改判为失败，不能把 v2 的 read_timeout 还原成 v1 结论。")
    return "\n".join(out)


def render_replay_report(
    *,
    title: str,
    source: str,
    bundles: dict[str, ReportBundle],
    checks: Sequence[dict[str, Any]],
    harm_bundle: ReportBundle | None = None,
    idempotency: dict[str, Any] | None = None,
    backfill_desc: str = "2 条被扣留的 probe-v1/api.health 连接被拒记录（event_ts=00:22、00:23，ingest_ts=02:05）",
) -> str:
    final_label = "after-backfill" if "after-backfill" in bundles else next(reversed(bundles))
    final = bundles[final_label]
    before = bundles.get("before-backfill")
    parts: list[str] = []
    parts.append("=" * 100)
    parts.append(title)
    parts.append(f"数据源: {source}；生成于 {final.generated_at}；窗口 {final.window_seconds}s")
    parts.append("=" * 100)
    parts.append(render_capabilities(final))
    parts.append(render_timeline(final))
    parts.append(render_self_checks(checks))
    parts.append(render_window_table(final))
    parts.append(render_window_comparability_detail(final))
    parts.append(render_comparability_ranges(final))
    parts.append(render_era_matrix(final))
    parts.append(render_checkpoint_diff(before, final, backfill_desc))
    if harm_bundle is not None:
        parts.append(render_harmonized(final, harm_bundle))
    if idempotency:
        parts.append(
            "【10】幂等回放验证: 对全部原始记录重复摄入一次 -> "
            f"新插入 {idempotency.get('inserted')} 条，重复忽略 {idempotency.get('duplicated')} 条"
            "（event_id 主键去重，历史补报/重复回放不会产生重复报表记录）。"
        )
    parts.append("=" * 100)
    parts.append("提示: `python -m avreport.cli serve` 启动本地服务查看 HTTP/JSON 与仪表盘；"
                 "`replay --json` 输出机器可读完整报表。")
    parts.append("=" * 100)
    return "\n\n".join(parts)


def render_bundle_report(bundle: ReportBundle, title: str = "可用性报表重算") -> str:
    parts = [
        "=" * 100,
        f"{title}（generated_at={bundle.generated_at}，窗口={bundle.window_seconds}s）",
        "=" * 100,
        render_capabilities(bundle),
        render_timeline(bundle),
        render_window_table(bundle),
        render_window_comparability_detail(bundle),
        render_comparability_ranges(bundle),
        render_era_matrix(bundle),
        "=" * 100,
    ]
    return "\n\n".join(parts)

"""命令行入口。

子命令:
  serve          启动持续重算的本地 HTTP 服务（含仪表盘与可选 spool）
  replay         回放 JSONL 场景（或内置演示场景），输出每窗口版本/覆盖/可比性与自检
  gen-scenario   把内置“两代并行 + 反复升降级 + 历史补报”场景写成 JSONL
  report         对服务数据库执行一次重算并打印中文报告
  capabilities   查看已登记探针能力

示例:
  python -m avreport.cli gen-scenario scenarios/flap_history.jsonl
  python -m avreport.cli replay scenarios/flap_history.jsonl
  python -m avreport.cli replay --demo --json
  python -m avreport.cli serve --port 8765
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__, formatting, model, scenario
from .replay import run_replay


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="avreport",
        description="探针能力登记 / 事件归一 / 可用性报表重算 / 可比性分析本地服务",
    )
    parser.add_argument("--version", action="version", version=f"avreport {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="启动本地报表服务")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--db", default="data/avreport.db", help="SQLite 路径（默认 data/avreport.db）")
    p_serve.add_argument("--interval", type=int, default=15, help="后台重算周期秒数（默认 15）")
    p_serve.add_argument("--window", type=int, default=model.DEFAULT_WINDOW_SECONDS, help="统计窗口秒数（默认 300）")
    p_serve.add_argument("--spool-dir", default=None, help="可选：监听该目录下 *.json/*.jsonl 自动摄入")

    p_replay = sub.add_parser("replay", help="回放场景并输出窗口版本/覆盖/可比性与自检")
    p_replay.add_argument("path", nargs="?", help="JSONL 场景文件；省略且不加 --demo 时使用内置场景")
    p_replay.add_argument("--demo", action="store_true", help="使用内置确定性场景")
    p_replay.add_argument("--window", type=int, default=model.DEFAULT_WINDOW_SECONDS)
    p_replay.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p_replay.add_argument("--output", default=None, help="把 JSON 报表写入文件（配合 --json）")
    p_replay.add_argument("--keep-db", default=None, help="把回放数据库保存到该路径（默认内存）")
    p_replay.add_argument("--no-harmonize", action="store_true", help="跳过调和口径重算")

    p_gen = sub.add_parser("gen-scenario", help="生成内置演示场景 JSONL 文件")
    p_gen.add_argument("path", help="输出路径，如 scenarios/flap_history.jsonl")

    p_report = sub.add_parser("report", help="对数据库重算一次并打印报告")
    p_report.add_argument("--db", default="data/avreport.db")
    p_report.add_argument("--window", type=int, default=model.DEFAULT_WINDOW_SECONDS)
    p_report.add_argument("--harmonize", action="store_true", help="按 v2 deadline 调和重算")
    p_report.add_argument("--json", action="store_true")

    p_caps = sub.add_parser("capabilities", help="列出内置/库内能力画像")
    p_caps.add_argument("--db", default="data/avreport.db")
    p_caps.add_argument("--json", action="store_true")
    return parser


def _cmd_replay(args: argparse.Namespace) -> int:
    if args.path:
        lines = scenario.read_jsonl(args.path)
        source = str(Path(args.path).resolve())
    else:
        lines = scenario.build_scenario_lines()
        source = "内置确定性场景（两代并行 / 反复升降级 / 历史补报）"

    result = run_replay(
        lines,
        window_seconds=args.window,
        with_harmonized=not args.no_harmonize,
        store_path=args.keep_db or ":memory:",
    )
    try:
        if args.json:
            payload: dict[str, Any] = {
                "source": source,
                "all_checks_passed": result.all_passed(),
                "checks": result.checks,
                "idempotency": result.idempotency,
                "bundles": {k: v.to_dict() for k, v in result.bundles.items()},
                "harmonized": result.harm_bundle.to_dict() if result.harm_bundle else None,
            }
            text = json.dumps(payload, ensure_ascii=False, indent=2)
            if args.output:
                Path(args.output).write_text(text, encoding="utf-8")
                print(f"已写入 {args.output}", file=sys.stderr)
            else:
                print(text)
        else:
            text = formatting.render_replay_report(
                title="可用性报表回放：探针代际归一、历史补报与可比性分析",
                source=source,
                bundles=result.bundles,
                checks=result.checks,
                harm_bundle=result.harm_bundle,
                idempotency=result.idempotency,
            )
            print(text)
            print(f"\n自检结果: {'全部通过 ✅' if result.all_passed() else '存在失败 ❌'}")
        return 0 if result.all_passed() else 1
    finally:
        result.close()


def _cmd_serve(args: argparse.Namespace) -> int:
    from .service import AvailabilityService

    svc = AvailabilityService(
        db_path=args.db,
        host=args.host,
        port=args.port,
        interval=args.interval,
        spool_dir=args.spool_dir,
        window_seconds=args.window,
    )
    try:
        svc.serve_forever()
    except OSError as exc:
        print(f"服务启动失败: {exc}", file=sys.stderr)
        return 2
    return 0


def _cmd_gen(args: argparse.Namespace) -> int:
    path = scenario.write_scenario_jsonl(args.path)
    records = scenario.read_jsonl(path)
    n_obs = sum(1 for r in records if r.get("kind", "observation") == "observation")
    n_cp = sum(1 for r in records if r.get("kind") == "checkpoint")
    print(f"已生成场景 {path}：{len(records)} 条记录（其中观测 {n_obs} 条，checkpoint {n_cp} 个）")
    print(f"回放命令: python -m avreport.cli replay {path}")
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    from .capabilities import CapabilityRegistry
    from .report import ReportEngine
    from .store import Store

    store = Store(args.db)
    try:
        registry = CapabilityRegistry()
        engine = ReportEngine(store, registry, window_seconds=args.window)
        bundle = engine.compute_all(
            persist=True,
            harmonize_to=model.HARMONIZE_SEMANTICS_ID if args.harmonize else None,
        )
        if args.json:
            print(json.dumps(bundle.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(formatting.render_bundle_report(
                bundle,
                title="可用性报表重算" + ("（调和口径）" if args.harmonize else "（原生口径）"),
            ))
        return 0
    finally:
        store.close()


def _cmd_capabilities(args: argparse.Namespace) -> int:
    from .capabilities import CapabilityRegistry
    from .store import Store

    registry = CapabilityRegistry()
    store = Store(args.db)
    try:
        for prof in store.list_capabilities():
            try:
                registry.register_dict(prof)
            except Exception:
                pass
        data = registry.to_list()
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            for p in data:
                print(f"{p['version']:12s} gen={p['generation']} "
                      f"timeout={p['timeout']['mode']}:{p['timeout']['timeout_ms']}ms "
                      f"checks={len(p['checks'])}  {p['display_name']}")
        return 0
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "replay":
        return _cmd_replay(args)
    if args.command == "serve":
        return _cmd_serve(args)
    if args.command == "gen-scenario":
        return _cmd_gen(args)
    if args.command == "report":
        return _cmd_report(args)
    if args.command == "capabilities":
        return _cmd_capabilities(args)
    parser.error(f"未知子命令: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

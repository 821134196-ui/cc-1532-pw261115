"""持续生成可用性报表的本地 HTTP 服务（标准库 http.server，零依赖）。

运行:
    python -m avreport.cli serve --host 127.0.0.1 --port 8765 \
        --db data/avreport.db --interval 15 --spool-dir spool/incoming

能力:
- GET  /                      中文仪表盘（自动刷新）
- GET  /api/health            服务状态与计数
- GET  /api/capabilities       已登记能力画像
- POST /api/capabilities       登记/更新探针能力（JSON profile）
- GET  /api/lifecycle         升降级时间线
- POST /api/lifecycle          追加生命周期事件
- POST /api/events            投递观测（JSON 对象 / 数组 / JSONL 文本；event_id 幂等）
- GET  /api/reports           从原始事件即时重算窗口报表（?window=300&harmonize=1）
- GET  /api/comparability     可比性分组/分段/时代矩阵
- GET  /api/reports/latest    后台循环最近一次物化的报表

后台线程按 interval 秒整体重算并把 latest.json 原子写到 <db目录>/reports/；
可选 spool 目录中的 *.jsonl/*.json 会被自动摄入并归档到 processed/。
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import model
from .capabilities import CapabilityError, CapabilityRegistry
from .report import ReportBundle, ReportEngine
from .store import Store

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>可用性报表 · 探针代际归一与可比性</title>
<style>
  :root { --bg:#0f1420; --card:#182032; --line:#2a3550; --fg:#e6ebf5; --muted:#93a0bd;
          --ok:#34d399; --warn:#fbbf24; --bad:#f87171; --accent:#60a5fa; }
  * { box-sizing:border-box; }
  body { margin:0; font:13px/1.55 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
         background:var(--bg); color:var(--fg); }
  header { padding:18px 24px; border-bottom:1px solid var(--line); display:flex;
           align-items:baseline; gap:16px; flex-wrap:wrap; }
  header h1 { font-size:18px; margin:0; }
  header .meta { color:var(--muted); font-size:12px; }
  button { background:var(--accent); color:#08111f; border:0; border-radius:6px;
           padding:6px 14px; font-weight:600; cursor:pointer; }
  main { padding:20px 24px 60px; max-width:1500px; margin:0 auto; }
  .cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:12px; margin-bottom:20px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px 14px; }
  .card .k { color:var(--muted); font-size:12px; }
  .card .v { font-size:22px; font-weight:700; margin-top:2px; }
  section { background:var(--card); border:1px solid var(--line); border-radius:10px;
            padding:14px 16px; margin-bottom:18px; overflow-x:auto; }
  h2 { font-size:15px; margin:0 0 10px; }
  table { border-collapse:collapse; width:100%; font-size:12.5px; white-space:nowrap; }
  th,td { border-bottom:1px solid var(--line); padding:6px 8px; text-align:left; }
  th { color:var(--muted); font-weight:600; position:sticky; top:0; background:var(--card); }
  td.num,th.num { text-align:right; }
  .bar { display:inline-block; width:90px; height:8px; background:#2a3550; border-radius:4px; overflow:hidden; vertical-align:middle; }
  .bar > i { display:block; height:100%; background:linear-gradient(90deg,var(--bad),var(--warn),var(--ok)); }
  .tag { display:inline-block; padding:1px 7px; border-radius:999px; font-size:11px; margin:1px 2px 1px 0;
         border:1px solid var(--line); color:var(--muted); }
  .tag.mix { color:var(--warn); border-color:#7c5a12; }
  .tag.gap { color:var(--bad); border-color:#7f2d2d; }
  .tag.conf { color:#f0abfc; border-color:#703a78; }
  .tag.ok { color:var(--ok); border-color:#1d5c46; }
  .muted { color:var(--muted); }
  .grid2 { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
  @media (max-width:1000px){ .grid2{grid-template-columns:1fr;} }
  .matrix td { text-align:center; font-weight:600; }
  .v-direct{color:var(--ok)} .v-partial{color:var(--warn)} .v-harm{color:#f0abfc} .v-none{color:var(--bad)}
  code { background:#0b1020; padding:1px 5px; border-radius:4px; }
</style>
</head>
<body>
<header>
  <h1>可用性报表服务 · 探针代际归一 / 重算 / 可比性</h1>
  <span class="meta" id="generated">加载中…</span>
  <button onclick="load()">立即重算</button>
  <span class="meta">每 15s 自动刷新 · 数据来自原始事件实时重算</span>
</header>
<main>
  <div class="cards" id="cards"></div>
  <section>
    <h2>统计窗口（采用版本 / 覆盖范围 / 可比性原因）</h2>
    <table id="windows"><thead><tr>
      <th>窗口(UTC)</th><th>采用版本</th><th>合同组</th><th>覆盖(实/应)</th>
      <th class="num">原始→聚类</th><th class="num">合并重复</th><th class="num">冲突</th>
      <th>采用口径可用率</th><th>可比性</th>
    </tr></thead><tbody></tbody></table>
  </section>
  <div class="grid2">
    <section>
      <h2>合同组与口径分段</h2>
      <div id="groups"></div>
      <h2 style="margin-top:14px">单版本口径覆盖</h2>
      <div id="bases"></div>
    </section>
    <section>
      <h2>时代两两比较矩阵</h2>
      <table class="matrix" id="matrix"></table>
      <div id="matrix-detail" style="margin-top:10px"></div>
    </section>
  </div>
  <section>
    <h2>能力登记</h2>
    <div id="caps"></div>
  </section>
</main>
<script>
const verdictLabel = {directly_comparable:"直接可比",partial_common_basis:"公共口径",
  harmonized_required:"需调和",not_comparable:"不可比"};
const verdictClass = {directly_comparable:"v-direct",partial_common_basis:"v-partial",
  harmonized_required:"v-harm",not_comparable:"v-none"};
function pctCell(p){ if(p===null||p===undefined) return '<span class="muted">无数据</span>';
  const cls = p>=99?'var(--ok)':p>=90?'var(--warn)':'var(--bad)';
  return `<span style="min-width:52px;display:inline-block">${p.toFixed(1)}%</span>
    <span class="bar"><i style="width:${p}%;background:${cls}"></i></span>`; }
function cmpTags(w){
  const codes=(w.comparability&&w.comparability.blockers||[]).map(b=>b.code);
  let h='';
  if(codes.includes('mixed_generations')) h+='<span class="tag mix">双代混合</span>';
  if(codes.includes('coverage_gap')) h+='<span class="tag gap">覆盖缺口</span>';
  if(codes.includes('semantic_disagreement')) h+=`<span class="tag conf">语义冲突×${w.conflict_count}</span>`;
  if(codes.includes('unmapped_events')) h+='<span class="tag gap">未映射</span>';
  if(!codes.length) h+='<span class="tag ok">单一合同可比</span>';
  const ranges=(w.comparability&&w.comparability.same_group_ranges)||[];
  if(ranges.length) h+=`<div class="muted" style="font-size:11px">同组 ${ranges.join(', ')}</div>`;
  return h;
}
async function load(){
  try{
    const r = await fetch('/api/reports'); const d = await r.json();
    document.getElementById('generated').textContent =
      `重算时间 ${d.generated_at} · 窗口 ${d.window_seconds}s · 调和=${d.harmonize_to||'原生'}`;
    const s=d.summary;
    document.getElementById('cards').innerHTML = [
      ['原始观测',s.raw_observation_records],['规范观测',s.canonical_observations],
      ['聚类样本',s.clusters],['合并重复',s.merged_duplicates],
      ['跨代冲突',s.conflicts],['调和重判',s.reclassified],
      ['窗口(有数据)',`${s.windows_with_data}/${s.windows_total}`],
      ['完整覆盖窗口',s.windows_complete_coverage],
      ['池化可用率', s.availability_pooled_pct===null?'—':s.availability_pooled_pct+'%']
    ].map(([k,v])=>`<div class="card"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('');
    const tb=document.querySelector('#windows tbody');
    tb.innerHTML = d.windows.map(w=>{
      if(!w.has_data) return `<tr><td>${w.label} ${w.start_hm}–${w.end_hm}</td>
        <td colspan="7" class="muted">无数据</td><td><span class="tag gap">no_data</span></td></tr>`;
      const cov=w.coverage, ad=cov.adopted_version||w.adopted_version;
      const obs=(cov.observed_checks_by_version||{})[ad]||[];
      let covTxt=`${obs.length}/${(cov.declared_scope||[]).length}`;
      if(cov.missing_checks&&cov.missing_checks.length)
        covTxt+=` <span class="tag gap">缺:${cov.missing_checks.join(',')}</span>`;
      const grp = ({'probe-v1':'仅v1','probe-v2':'仅v2'})[w.versions_present.length===1?w.versions_present[0]:''] || 'v1+v2混合';
      return `<tr>
        <td><b>${w.label}</b> ${w.start_hm}–${w.end_hm}${w.revision>1?` <span class="tag conf">rev${w.revision}</span>`:''}</td>
        <td>${ad}${w.versions_present.length>1?'<span class="tag mix">*</span>':''}</td>
        <td>${w.group_id} · ${grp}</td>
        <td>${covTxt}</td>
        <td class="num">${w.raw_count}→${w.cluster_count}</td>
        <td class="num">${w.merged_duplicates}</td>
        <td class="num">${w.conflict_count?('<span style="color:#f0abfc">'+w.conflict_count+'</span>'):'0'}</td>
        <td>${pctCell(w.overall_availability_pct)}</td>
        <td>${cmpTags(w)}</td></tr>`;
    }).join('');
    const c=d.comparability;
    document.getElementById('groups').innerHTML = c.groups.map(g=>
      `<div style="margin-bottom:8px"><b>${g.group_id}</b> <span class="muted">${g.label}</span>
       <div>${g.window_indices.map(i=>'W'+String(i).padStart(2,'0')).join(', ')}</div></div>`).join('');
    document.getElementById('bases').innerHTML = c.basis_segments.map(b=>
      `<div style="margin-bottom:8px"><b>${b.version}</b> <span class="muted">${b.semantics_id}</span>
       <div class="muted">范围: ${b.check_ids.join(', ')}</div>
       <div>窗口: ${b.window_indices.map(i=>'W'+String(i).padStart(2,'0')).join(', ')}</div></div>`).join('');
    const eras=c.eras; let mh='<tr><th></th>'+eras.map(e=>`<th>${e.era_id}</th>`).join('')+'</tr>';
    const vmap={}; c.matrix.forEach(x=>vmap[x.a_era+'|'+x.b_era]=x.verdict);
    eras.forEach(a=>{ mh+=`<tr><th>${a.era_id}</th>`;
      eras.forEach(b=>{ if(a.era_id===b.era_id){mh+='<td class="muted">—</td>';return;}
        const v=vmap[a.era_id+'|'+b.era_id]||vmap[b.era_id+'|'+a.era_id];
        mh+=`<td class="${verdictClass[v]||''}" title="${(c.matrix.find(x=>
          (x.a_era===a.era_id&&x.b_era===b.era_id)||(x.a_era===b.era_id&&x.b_era===a.era_id))||{}).advice||''}">${verdictLabel[v]||v||'?'}</td>`;});
      mh+='</tr>'; });
    document.getElementById('matrix').innerHTML=mh;
    document.getElementById('matrix-detail').innerHTML = c.matrix.map(x=>
      `<div style="margin-bottom:8px"><b>${x.a_era} × ${x.b_era}</b>
        <span class="${verdictClass[x.verdict]}">【${verdictLabel[x.verdict]}】</span>
        <div class="muted">${x.reasons.join('；')}</div>
        <div>建议: ${x.advice}</div></div>`).join('');
    document.getElementById('caps').innerHTML = d.capabilities.map(p=>
      `<div style="margin-bottom:10px"><b>${p.version}</b> <span class="muted">g${p.generation} · ${p.display_name}</span>
       <div class="muted">超时: ${p.timeout.mode} ${p.timeout.timeout_ms}ms (${p.timeout.semantics_id})；
       检查: ${p.checks.map(c=>c.check_id).join(', ')}</div></div>`).join('');
  }catch(e){ document.getElementById('generated').textContent='重算失败: '+e; }
}
load(); setInterval(load, 15000);
</script>
</body>
</html>
"""


class AvailabilityService:
    def __init__(
        self,
        db_path: str = "data/avreport.db",
        host: str = "127.0.0.1",
        port: int = 8765,
        interval: int = 15,
        spool_dir: str | Path | None = None,
        window_seconds: int = model.DEFAULT_WINDOW_SECONDS,
        quiet: bool = False,
    ) -> None:
        self.db_path = db_path
        self.host = host
        self.port = port
        self.interval = max(1, interval)
        self.spool_dir = Path(spool_dir) if spool_dir else None
        self.window_seconds = window_seconds
        self.quiet = quiet
        self.store = Store(db_path)
        self.registry = CapabilityRegistry()
        # 把内置能力画像登记进库，使数据库自描述
        for p in self.registry.all():
            self.store.upsert_capability(p.to_dict())
        self.engine = ReportEngine(self.store, self.registry, window_seconds=window_seconds)
        self.reports_dir = Path(db_path).parent / "reports" if db_path != ":memory:" else Path("data/reports")
        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        self.latest: ReportBundle | None = None
        self.last_compute_at: str | None = None
        self.httpd: ThreadingHTTPServer | None = None
        self._threads: list[threading.Thread] = []

    # ---------------- 重算与摄入 ----------------
    def recompute(self, harmonize_to: str | None = None, persist: bool = True) -> ReportBundle:
        bundle = self.engine.compute_all(persist=persist, harmonize_to=harmonize_to)
        with self._state_lock:
            self.latest = bundle
            self.last_compute_at = bundle.generated_at
        if harmonize_to is None:
            self._write_latest_json(bundle)
        return bundle

    def _write_latest_json(self, bundle: ReportBundle) -> None:
        try:
            self.reports_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.reports_dir / "latest.json.tmp"
            final = self.reports_dir / "latest.json"
            tmp.write_text(json.dumps(bundle.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(final)
        except Exception as exc:  # 物化失败不应影响服务
            print(f"[avreport] 写 latest.json 失败: {exc}", flush=True)

    def ingest_records(self, records: list[dict[str, Any]]) -> dict[str, int]:
        inserted = duplicated = caps = life = checkpoints = 0
        for rec in records:
            kind = rec.get("kind", "observation")
            if kind == "checkpoint":
                # 回放控制标记（快照点），不是观测数据，服务运行时忽略
                checkpoints += 1
                continue
            if kind == "capability_registered":
                profile = rec.get("profile") or rec
                self.registry.register_dict(profile)
                self.store.upsert_capability(profile)
                caps += 1
            elif kind == "lifecycle":
                self.store.add_lifecycle(rec)
                life += 1
            else:
                if self.store.add_raw_event(rec):
                    inserted += 1
                else:
                    duplicated += 1
        return {"received": len(records), "inserted": inserted,
                "duplicated": duplicated, "capabilities_registered": caps,
                "lifecycle": life, "checkpoints_ignored": checkpoints}

    # ---------------- 后台循环 ----------------
    def _report_loop(self) -> None:
        while not self._stop.is_set():
            try:
                b = self.recompute()
                if not self.quiet:
                    print(f"[avreport] 周期重算完成: 窗口 {len(b.windows)}，"
                          f"原始 {b.summary['raw_observation_records']}，"
                          f"合并重复 {b.summary['merged_duplicates']}，"
                          f"冲突 {b.summary['conflicts']} @ {b.generated_at}", flush=True)
            except Exception as exc:
                if not self.quiet:
                    print(f"[avreport] 周期重算异常: {type(exc).__name__}: {exc}", flush=True)
            self._stop.wait(self.interval)

    def _spool_loop(self) -> None:
        assert self.spool_dir is not None
        incoming = self.spool_dir
        processed = incoming / "processed"
        failed = incoming / "failed"
        processed.mkdir(parents=True, exist_ok=True)
        failed.mkdir(parents=True, exist_ok=True)
        while not self._stop.is_set():
            try:
                for path in sorted(incoming.glob("*.json*")):
                    if path.is_dir() or path.parent != incoming:
                        continue
                    try:
                        text = path.read_text(encoding="utf-8")
                        records = _parse_records_text(text)
                        stats = self.ingest_records(records)
                        self.recompute()
                        target = processed / f"{path.name}.{int(time.time())}.done"
                        path.rename(target)
                        print(f"[avreport] spool 摄入 {path.name}: {stats} -> {target.name}", flush=True)
                    except Exception as exc:
                        target = failed / f"{path.name}.{int(time.time())}.error"
                        try:
                            path.rename(target)
                        except OSError:
                            pass
                        print(f"[avreport] spool 文件 {path} 处理失败: {exc} -> {target}", flush=True)
            except Exception as exc:
                print(f"[avreport] spool 轮询异常: {exc}", flush=True)
            self._stop.wait(2)

    # ---------------- HTTP 生命周期 ----------------
    def build_server(self) -> ThreadingHTTPServer:
        svc = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "AvReport/1.0"

            def log_message(self, fmt: str, *args: Any) -> None:
                if not getattr(self.server, "quiet", False):
                    print(f"[http] {self.address_string()} {fmt % args}", flush=True)

            def _send_json(self, obj: Any, status: int = 200) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _send_html(self, html: str, status: int = 200) -> None:
                body = html.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length > 20 * 1024 * 1024:
                    raise ValueError("请求体超过 20MB")
                return self.rfile.read(length) if length else b""

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path, qs = parsed.path, parse_qs(parsed.query)
                try:
                    if path in ("/", "/index.html"):
                        self._send_html(DASHBOARD_HTML)
                    elif path == "/api/health":
                        self._send_json({
                            "ok": True, "service": "avreport",
                            "db": svc.db_path, "window_seconds": svc.window_seconds,
                            "raw_events": svc.store.count_raw("observation"),
                            "capabilities": svc.registry.versions(),
                            "last_compute_at": svc.last_compute_at,
                            "latest_windows": len(svc.latest.windows) if svc.latest else 0,
                        })
                    elif path == "/api/capabilities":
                        self._send_json({"capabilities": svc.registry.to_list()})
                    elif path == "/api/lifecycle":
                        self._send_json({"lifecycle": svc.store.list_lifecycle()})
                    elif path == "/api/reports/latest":
                        bundle = svc.latest or svc.recompute()
                        self._send_json(bundle.to_dict())
                    elif path in ("/api/reports", "/api/comparability"):
                        w = int(qs.get("window", [str(svc.window_seconds)])[0])
                        w = max(30, min(w, 86400))
                        harm = qs.get("harmonize", ["0"])[0] in ("1", "true", "yes")
                        engine = svc.engine if w == svc.window_seconds else ReportEngine(
                            svc.store, svc.registry, window_seconds=w)
                        bundle = engine.compute_all(
                            persist=True,
                            harmonize_to=model.HARMONIZE_SEMANTICS_ID if harm else None,
                        )
                        if path == "/api/comparability":
                            self._send_json({"generated_at": bundle.generated_at,
                                             "window_seconds": w,
                                             "comparability": bundle.comparability.to_dict()})
                        else:
                            self._send_json(bundle.to_dict())
                    else:
                        self._send_json({"error": "not_found", "path": path}, status=404)
                except Exception as exc:
                    self._send_json({"error": "internal", "detail": f"{type(exc).__name__}: {exc}"},
                                    status=500)

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path
                try:
                    raw = self._read_body()
                    if path == "/api/capabilities":
                        data = json.loads(raw.decode("utf-8") or "{}")
                        profile = svc.registry.register_dict(data)
                        svc.store.upsert_capability(profile.to_dict())
                        self._send_json({"ok": True, "version": profile.version})
                    elif path == "/api/lifecycle":
                        rec = json.loads(raw.decode("utf-8") or "{}")
                        seq = svc.store.add_lifecycle(rec)
                        self._send_json({"ok": True, "seq": seq})
                    elif path == "/api/events":
                        records = _parse_records_text(raw.decode("utf-8"))
                        stats = svc.ingest_records(records)
                        bundle = svc.recompute()
                        self._send_json({"ok": True, "ingest": stats,
                                        "summary": bundle.summary})
                    else:
                        self._send_json({"error": "not_found", "path": path}, status=404)
                except CapabilityError as exc:
                    self._send_json({"error": "capability_invalid", "detail": str(exc)}, status=400)
                except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
                    self._send_json({"error": "bad_request", "detail": str(exc)}, status=400)
                except Exception as exc:
                    self._send_json({"error": "internal", "detail": f"{type(exc).__name__}: {exc}"},
                                    status=500)

        httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        httpd.daemon_threads = True
        httpd.service = self  # type: ignore[attr-defined]
        httpd.quiet = self.quiet  # type: ignore[attr-defined]
        self.httpd = httpd
        return httpd

    def start_background(self) -> None:
        t = threading.Thread(target=self._report_loop, name="avreport-report-loop", daemon=True)
        t.start()
        self._threads.append(t)
        if self.spool_dir is not None:
            t2 = threading.Thread(target=self._spool_loop, name="avreport-spool", daemon=True)
            t2.start()
            self._threads.append(t2)

    def start(self) -> ThreadingHTTPServer:
        httpd = self.build_server()
        self.start_background()
        t = threading.Thread(target=httpd.serve_forever, name="avreport-http", daemon=True)
        t.start()
        self._threads.append(t)
        return httpd

    def serve_forever(self) -> None:
        httpd = self.start()
        print(f"[avreport] 可用性报表服务监听 http://{self.host}:{httpd.server_address[1]}", flush=True)
        print(f"[avreport] 数据库: {self.db_path}；报表物化目录: {self.reports_dir}", flush=True)
        if self.spool_dir:
            print(f"[avreport] spool 监听目录: {self.spool_dir} (*.json/*.jsonl)", flush=True)
        try:
            while not self._stop.is_set():
                self._stop.wait(1)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self) -> None:
        self._stop.set()
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass
        for t in self._threads:
            if t.is_alive() and t is not threading.current_thread():
                t.join(timeout=5)
        self.store.close()


def _parse_records_text(text: str) -> list[dict[str, Any]]:
    """解析请求体/文件：单个 JSON 对象、JSON 数组或 JSONL 多行。"""
    text = text.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        records: list[dict[str, Any]] = []
        for lineno, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"第 {lineno} 行不是合法 JSON: {exc}") from exc
            if not isinstance(rec, dict):
                raise ValueError(f"第 {lineno} 行必须是 JSON 对象")
            records.append(rec)
        return records
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        if not all(isinstance(x, dict) for x in data):
            raise ValueError("JSON 数组中的元素必须是对象")
        return data
    raise ValueError("请求体必须是 JSON 对象、对象数组或 JSONL")

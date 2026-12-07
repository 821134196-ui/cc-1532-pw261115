# avreport — 探针代际归一的可用性报表本地服务

一个零第三方依赖（Python 3.11 标准库）的本地服务：登记不同代际探针的**能力合同**（检查范围、超时语义、结果词表），把异构原始事件**归一**为统一观测，对两代并行期的重复记录做**跨代去重**、对语义冲突做**保守采用**，并把报表实现为原始事件的**纯函数可重算**结果；同时显式判定每个统计窗口与每个时代之间**哪些时间范围可以横向比较、哪些只能按共享口径比较、哪些必须先调和**。

配套 `replay` 回放命令，用一个确定性剧本覆盖：两代并行、同一失败的跨代重复、旧探针超时盲区漏判慢响应、旧探针检查范围盲区、探针反复升级/降级、历史补报导致报表修订。回放输出对每个窗口给出**采用版本、覆盖范围、无法比较的原因**，并内置 32 项不变量自检。

## 验证结果（本次交付实测）

- `python3 -m unittest discover -s tests`：**26 个测试全部 OK**。
- `bash scripts/run_demo.sh`（生成场景 + 回放）：退出码 **0**，回放自检 **32/32 PASS**。
- 回放场景 525 行记录 = 观测 515 + 生命周期 6 + 能力登记 2 + 回放检查点 2。
- 最终重算：515 条规范观测 → **385 个采样簇**，合并跨探针重复 **130 条**，语义冲突 **3 个**（全部在 W09），调和重判慢响应 **6 条**。
- 服务端 HTTP API 实测 43 项核对全部通过（报表数字与回放存档一致、幂等重投、在线投递新窗口并把快照修订号从 1 推到 2）。
- 完整回放报告存档：[`examples/replay_output.txt`](examples/replay_output.txt)。

## 快速开始

```bash
# 要求 Python 3.11+，无需 pip install 任何依赖

# 一键：生成场景文件并回放（输出每窗口版本/覆盖/可比性 + 32 项自检）
bash scripts/run_demo.sh

# 或分步执行
python3 -m avreport.cli gen-scenario scenarios/flap_history.jsonl
python3 -m avreport.cli replay scenarios/flap_history.jsonl          # 中文文本报告
python3 -m avreport.cli replay --demo --json --output /tmp/replay.json  # 机器可读
python3 -m avreport.cli replay --demo --no-harmonize                 # 不算调和口径

# 启动持续重算的本地服务（仪表盘 + JSON API + spool 自动摄入）
bash scripts/serve_demo.sh
# 或：python3 -m avreport.cli serve --host 127.0.0.1 --port 8765 \
#         --db data/avreport.db --interval 10 --spool-dir spool
# 打开 http://127.0.0.1:8765/ 查看仪表盘

# 对已有数据库手动重算一次 / 查看已登记能力
python3 -m avreport.cli report --db data/avreport.db [--harmonize] [--json]
python3 -m avreport.cli capabilities [--json]

# 测试
python3 -m unittest discover -s tests -v
```

`serve_demo.sh` 会把 `scenarios/flap_history.jsonl` 复制到 `spool/`，服务的 spool 线程每 2 秒扫描 `spool/*.json|*.jsonl`，自动摄入、重算，并把文件归档到 `spool/processed/`（失败移到 `spool/failed/`）。往 `spool/` 放入任何同格式 JSONL 即可持续喂数据。

## 处理链路

```
JSONL 回放 / spool 目录 / HTTP POST /api/events
        │  event_id UNIQUE 幂等（无 event_id 时按内容派生）
        ▼
 SQLite (WAL)：capabilities / lifecycle / raw_events / window_snapshots
        │
        ▼
 能力登记 CapabilityRegistry ── 版本号/适配器/超时/检查别名校验
        │
        ▼
 事件归一 normalize：v1_up_down / v2_rich 词表 → CanonicalObs
        │  未知版本/未知检查/未知适配器 → UnmappedEvent（计入 anomalies，不静默丢弃）
        ▼
 可选单向调和 harmonize：v1 的 UP 且 duration≥2000ms → 按 v2 deadline 改判 timeout_deadline
        │
        ▼
 窗口聚类 cluster_window_observations：按 check 分组、60s 采样槽、
        锚点中心贪心聚类（容差 30s），合并同槽跨探针重复；簇级采用策略
        │  冲突 = 簇内结论不止一种；最高 generation 合同优先，同代分歧保守取 fail
        ▼
 ReportEngine.compute_all：300s UTC 对齐网格逐窗聚合
        │  每窗口：采用版本 / 各检查聚类与原生口径可用率 / 覆盖范围 / 阻断原因
        ▼
 可比性 build_comparability：合同签名组 G01–G03 → 单版本 basis 分段 → 时代 E1–E5 矩阵
        │
        ├── window_snapshots：内容哈希不变则 revision 不变，变化则 revision+1（补报修订）
        ├── data/reports/latest.json：tmp + rename 原子物化
        └── HTTP API + 内嵌原生 JS 仪表盘（15s 轮询 /api/reports）
```

报表是原始事件的纯函数：同样的原始记录集合永远得到同样的报表（回放确定性测试已验证两次运行 JSON 完全一致，仅 `generated_at` 不同）。

## 演示场景：探针升级、并行与反复升降级

场景时间固定在 **2026-12-08（UTC）00:00–02:00**，由 `avreport/scenario.py` 确定性生成（随机量使用种子化线性同余，不依赖 `PYTHONHASHSEED`）。

| 时间 (UTC) | 事件 | 派生时代 |
|---|---|---|
| 00:00 | 登记 probe-v1 / probe-v2 两份能力合同；`p-old` 以 v1 启动 | **E1** 00:00–00:30（W00–W05，纯 v1） |
| 00:30 | `p-new` 以 v2 灰度上线，两代并行 | **E2** 00:30–01:00（W06–W11，v1+v2 混合） |
| 01:00 | `p-old` 升级 v1→v2 | **E3** 01:00–01:20（W12–W15，双 v2 实例同合同重叠） |
| 01:20 | 升级后异常，`p-old` 回滚 v2→v1（第一次反复升降级） | **E4** 01:20–01:40（W16–W19，再次双代并行） |
| 01:40 | `p-old` 再次升级 v1→v2；`p-new` 停止退役 | **E5** 01:40–02:00（W20–W23，纯 v2 单实例） |
| 02:01 | 回放检查点 `before-backfill`（触发第一次快照） | — |
| 02:05 | 2 条被扣留的补报到达：m22/m23（00:22、00:23）`api.health` 连接被拒，event_id 为 `evt-backfill-v1-m022/m023` | 修订 W04 |
| 02:06 | 检查点 `after-backfill`（触发第二次快照） | — |

剧本刻意复现题目描述的三类数据问题：

1. **同一失败的重复记录**：并行期同一采样槽被两个探针各记一次。如 W07 的 m35–37 `api.health` HTTP 500 在 v1/v2 各有记录；W12 两个 v2 探针同合同全量重叠（40 原始→20 簇，合并 20）；W16 的 m82–83 重复失败。全场景共合并 **130** 条重复。
2. **旧探针超时含义改变导致漏判**：v1 的 1500ms 只约束 TCP 建连，建连后等响应无截止时间。W02 的 m12–14 三条 2.6s 慢响应被 v1 记 `UP`（原生可用率 100%）；W09 的 m45–47 同一槽位 v1 记 UP、v2 记 `read_timeout`，形成 **3 个语义冲突**。系统标记冲突、按高代 v2 采用（W09 `api.health` 采用口径可用率 40%），并可用 `--harmonize` 单向调和把 6 条 v1 慢样本改判。
3. **旧探针检查范围盲区**：v1 只有 `api.health`；`web.home`（W06 的 502）、`db.tcp`（W10 拒连×3、W18 拒连×2）、`api.ready`（W23 的 503×2）只有 v2 能看到。W17 的 `api.ready` 整窗无观测，被明确标记 `coverage_gap:api.ready`（覆盖 3/4）。
4. **历史补报修订**：W04 在补报前只有 3 条在流样本且全正常（rev1，可用率 100%）；补报的 2 条 00:22/00:23 拒连归入 W04（00:20–00:25）后变为 5 样本 3 ok / 2 fail，可用率 **60%**，快照 **rev 1→rev 2**；其余 23 窗内容哈希不变、修订号不动。

## 每个统计窗口的采用版本、覆盖范围与不可比较原因

回放报告【4】是 24 个窗口的总表（以下为 `examples/replay_output.txt` 中的权威输出摘要；`*` 表示窗口内两代并存、headline 采用最高代 v2 合同）：

| 窗口 (UTC) | 采用版本 | 合同组 | 覆盖(实/应) | 原始→聚类 | 合并 | 冲突 | 采用口径可用率 | 可比性结论 / 阻断原因 |
|---|---|---|---|---|---|---|---|---|
| W00 00:00–00:05 | probe-v1 | G01 | 1/1 | 5→5 | 0 | 0 | 100% | 单一合同，无阻断；同组 W00–W05 |
| W01 00:05–00:10 | probe-v1 | G01 | 1/1 | 5→5 | 0 | 0 | 80% | 同上 |
| W02 00:10–00:15 | probe-v1 | G01 | 1/1 | 5→5 | 0 | 0 | 100% | 同上（含 3 条 v1 盲区慢响应，调和后 40%） |
| W03 00:15–00:20 | probe-v1 | G01 | 1/1 | 5→5 | 0 | 0 | 100% | 同上 |
| W04 00:20–00:25 | probe-v1 | G01 | 1/1 | 5→5 | 0 | 0 | **60%** | 同上；补报后 rev=2 |
| W05 00:25–00:30 | probe-v1 | G01 | 1/1 | 5→5 | 0 | 0 | 100% | 同上 |
| W06 00:30–00:35 | probe-v2* | G02 | 4/4 | 25→20 | 5 | 0 | 95% | 双代混合合同阻断；同组 W06–W11,W16–W19 |
| W07 00:35–00:40 | probe-v2* | G02 | 4/4 | 25→20 | 5 | 0 | 85% | 双代混合；m35–37 双代同失败已合并 |
| W08 00:40–00:45 | probe-v2* | G02 | 4/4 | 25→20 | 5 | 0 | 100% | 双代混合 |
| W09 00:45–00:50 | probe-v2* | G02 | 4/4 | 25→20 | 5 | **3** | 85% | 双代混合 + **语义分歧×3**（逐槽保留冲突说明） |
| W10 00:50–00:55 | probe-v2* | G02 | 4/4 | 25→20 | 5 | 0 | 85% | 双代混合；db.tcp 拒连×3 仅 v2 可见 |
| W11 00:55–01:00 | probe-v2* | G02 | 4/4 | 25→20 | 5 | 0 | 100% | 双代混合 |
| W12 01:00–01:05 | probe-v2 | G03 | 4/4 | 40→20 | 20 | 0 | 100% | 单一合同，无阻断；同组 W12–W15,W20–W23 |
| W13 01:05–01:10 | probe-v2 | G03 | 4/4 | 40→20 | 20 | 0 | 90% | 单一合同 |
| W14 01:10–01:15 | probe-v2 | G03 | 4/4 | 40→20 | 20 | 0 | 100% | 单一合同 |
| W15 01:15–01:20 | probe-v2 | G03 | 4/4 | 40→20 | 20 | 0 | 100% | 单一合同 |
| W16 01:20–01:25 | probe-v2* | G02 | 4/4 | 25→20 | 5 | 0 | 90% | 双代混合（回滚后并行） |
| W17 01:25–01:30 | probe-v2* | G02 | **3/4 缺 api.ready** | 20→15 | 5 | 0 | 100% | 双代混合 + **覆盖缺口 coverage_gap:api.ready** |
| W18 01:30–01:35 | probe-v2* | G02 | 4/4 | 25→20 | 5 | 0 | 90% | 双代混合；db.tcp 拒连×2 |
| W19 01:35–01:40 | probe-v2* | G02 | 4/4 | 25→20 | 5 | 0 | 100% | 双代混合 |
| W20 01:40–01:45 | probe-v2 | G03 | 4/4 | 20→20 | 0 | 0 | 100% | 单一合同（p-new 已退役，单实例） |
| W21 01:45–01:50 | probe-v2 | G03 | 4/4 | 20→20 | 0 | 0 | 100% | 单一合同 |
| W22 01:50–01:55 | probe-v2 | G03 | 4/4 | 20→20 | 0 | 0 | 100% | 单一合同 |
| W23 01:55–02:00 | probe-v2 | G03 | 4/4 | 20→20 | 0 | 0 | 90% | 单一合同；api.ready 503×2 |

回放报告【5】对每个窗口还有逐条明细：采用的语义 ID 与修订号、声明范围/实际观测/缺失检查、原始计数与聚类计数、双可用率（采用口径 vs 保守口径）、每个 check 的聚类结果与**按版本拆分的原生口径可用率**、来源探针 `version@probe_id`、以及每条 blocker 的中文全文。

## 哪些时间范围能横向比较

可比性分三层判定，结论同时出现在回放报告【6】【7】、`/api/comparability` 与仪表盘：

**第一层 · 合同签名组（signature = 版本 + 检查范围 + 超时语义 + 词表适配器）**

| 组 | 签名 | 窗口 | 含义 |
|---|---|---|---|
| G01 | `probe-v1[api.health｜v1-connect-timeout-1500ms｜adapter=v1_up_down]` | W00–W05 | 纯旧合同单序列 |
| G02 | v1 与 v2 两个合同片段并列 | W06–W11、W16–W19 | 两次双代并行，签名完全相同 |
| G03 | `probe-v2[api.health,api.ready,web.home,db.tcp｜v2-deadline-2000ms｜adapter=v2_rich]` | W12–W15、W20–W23 | 纯新合同（探针实例数 2 vs 1，已由去重消除） |

**第二层 · 单版本原生口径连续段（basis segments）**

- `probe-v1 / v1-connect-timeout-1500ms`（仅 api.health）：**00:00–01:00（W00–W11）** 与 **01:20–01:40（W16–W19）** 两段。
- `probe-v2 / v2-deadline-2000ms`（四项检查）：**00:30–02:00（W06–W23）** 连续一段。

**第三层 · 时代两两矩阵（E1–E5，10 对）**

| 时代对 | 判定 | 共享口径 | 原因与使用方式 |
|---|---|---|---|
| E2 × E4 | **直接可比** | v1 + v2 全部合同 | 两次并行期合同签名与去重策略完全一致，可直接比较窗口趋势 |
| E3 × E5 | **直接可比** | probe-v2 四检查 | 合同集合相同（活跃探针实例 2→1，同槽重复已合并），按合同口径可比较 |
| E1 × E2 | 仅公共口径可比较 | probe-v1 / api.health | E2 独有 v2 范围；整时代合并可用率因覆盖不同不可比，按 check_id 拆分后只比 api.health |
| E1 × E4 | 仅公共口径可比较 | probe-v1 / api.health | 同上（E4 是回滚并行期） |
| E2 × E3 | 仅公共口径可比较 | probe-v2 四检查 | E2 含 v1 独有口径；只比 v2 口径 |
| E2 × E5 | 仅公共口径可比较 | probe-v2 四检查 | E2 的 v1 段在 E5 不存在 |
| E3 × E4 | 仅公共口径可比较 | probe-v2 四检查 | E4 含回滚的 v1 |
| E4 × E5 | 仅公共口径可比较 | probe-v2 四检查 | E4 含 v1；只比 v2 |
| E1 × E3 | **需调和后比较（仅公共检查）** | `harmonized:api.health` | 无共同原生合同：v1 是 connect-only 1500ms 且只有 api.health；需 `--harmonize` 把 v1 的 ≥2000ms OK 慢样本按 v2 deadline 改判后，仅在 api.health 上比较；v2 新增三检查无 v1 历史 |
| E1 × E5 | **需调和后比较（仅公共检查）** | `harmonized:api.health` | 同上 |

判定码：`directly_comparable` / `partial_common_basis` / `harmonized_required` / `not_comparable`（本剧本未出现完全无交集的 `not_comparable`）。矩阵每一对在 JSON 中都带 `reasons[]` 与 `advice`，文本报告逐对打印共享口径、独有口径、原因和建议。

**一句话结论**：G02 的两段并行期（W06–W11 与 W16–W19，即 E2×E4）可直接横向比较；G03 的两段纯 v2 期（W12–W15 与 W20–W23，即 E3×E5）可直接横向比较；所有跨 v1/v2 代际的比较只能落在 `api.health` 这一公共检查上，且 E1 与纯 v2 时代（E3/E5）必须先做单向超时调和；`api.ready / web.home / db.tcp` 三项检查的历史只从 00:30 v2 上线起存在，**不能与 00:30 之前比较**；W17 因 api.ready 整窗缺失，该窗的全范围可用率存在覆盖缺口，比较时应按检查拆分。

## 超时语义调和（harmonize）及其局限

`replay --harmonize`（默认开启）/ `report --harmonize` / `GET /api/reports?harmonize=1` 会在归一后、聚类前执行单向调和：

- 仅对 **probe-v1** 的观测：原生结论 `ok`（UP）且 `duration_ms >= 2000`（v2 deadline 阈值）时，改判为 `fail / timeout_deadline`，并在观测上打 `reclassified=true` 与中文 `reclass_note`；聚类冲突随之重算。
- 剧本结果：W02 重判 3 条（api.health 100%→40%）、W09 重判 3 条（跨代冲突 3→0，api.health 维持采用口径 40%），全场景重判 6 条。

已知局限（报告【9】与 API 输出中均明示）：v1 的 duration 在 1500ms 建连超时处会被截断、且不区分读超时，因此调和只能把 v1 的“OK 慢样本”单向改判为失败，**不能**把 v2 的 `read_timeout` 还原成 v1 结论，也不能为 v1 虚构它没有的三项检查。调和口径是“为跨代比较而做的保守近似”，不是对历史原始事实的改写——原生口径报表始终保留。

## 历史补报与快照修订

- `window_snapshots` 表以 `(window_start, window_seconds)` 为主键，保存窗口报表的**内容哈希 + 完整 payload + revision**。
- 每次重算：payload 哈希与库中相同 → revision 不变；不同 → revision = 旧值 + 1 并覆盖 payload。
- 回放引擎在每个 `checkpoint` 行触发一次 `compute_all(persist=True)` 并把 bundle 存入 `bundles[label]`，因此 `before-backfill` 与 `after-backfill` 两份报表可逐窗 diff（报告【8】与 `render_checkpoint_diff`）。
- 服务运行时，后台线程每 `--interval` 秒重算一次；`POST /api/events` 摄入后立即同步重算。实测在线投递两条新事件到 02:05 槽位（新窗口 W25）：首条创建快照 rev=1，第二条使窗口内容变化，重算后 **rev=2**；同一 `event_id` 重投返回 `duplicated=1`、不新增。
- `data/reports/latest.json` 每次原生重算后以临时文件 + `os.replace` 原子写入，可供外部进程安全读取。

## HTTP API

服务默认 `127.0.0.1:8765`（`--host/--port` 可改），所有响应为 JSON（仪表盘 `/` 为 HTML）。

| 方法与路径 | 说明 |
|---|---|
| `GET /` | 内嵌单页仪表盘（能力、窗口表、合同组/basis、时代矩阵、15s 自动刷新） |
| `GET /api/health` | 服务状态、原始观测计数、已登记版本、最近重算时间、窗口数 |
| `GET /api/capabilities` | 已登记能力画像（含超时语义、检查范围、别名、适配器） |
| `POST /api/capabilities` | 登记/更新能力合同（JSON profile；校验失败返回 400 `capability_invalid`） |
| `GET /api/lifecycle` | 探针升降级时间线 |
| `POST /api/lifecycle` | 追加生命周期事件 |
| `GET /api/reports` | 从原始事件即时重算完整报表（`?window=300` 30–86400 秒；`?harmonize=1` 调和口径） |
| `GET /api/reports/latest` | 后台循环最近一次物化的报表（即 `data/reports/latest.json` 的内存版） |
| `GET /api/comparability` | 仅返回可比性部分（groups / basis_segments / eras / matrix / rules） |
| `POST /api/events` | 投递事件：JSON 数组/单对象，或 JSONL 文本（`Content-Type: application/x-jsonlines` 亦可）；返回 `{ok, ingest, summary}` |

示例：

```bash
curl -s http://127.0.0.1:8765/api/health | python3 -m json.tool
curl -s http://127.0.0.1:8765/api/reports | python3 -c 'import json,sys; b=json.load(sys.stdin); print(b["summary"])'
curl -s "http://127.0.0.1:8765/api/comparability" | python3 -m json.tool

# 投递一条 v2 观测（event_id 幂等）
curl -s -X POST http://127.0.0.1:8765/api/events -H 'Content-Type: application/json' -d '{
  "kind":"observation","event_id":"demo-1","ts":"2026-12-08T02:10:00Z",
  "probe_id":"p-old","probe_version":"probe-v2","check":"db_tcp",
  "result":"ok","duration_ms":3
}'
```

## 输入数据格式（JSONL 每行一个 JSON）

观测行（`kind` 可省略，默认 `observation`；也接受 `probe_result`/`sample`）：

```json
{
  "kind": "observation",
  "event_id": "可选；缺省时按 kind+ts+probe+check+内容派生 auto-<sha1前16>",
  "ts": "2026-12-08T00:45:00Z",
  "ingest_ts": "2026-12-08T02:05:00Z",
  "probe_id": "p-new",
  "probe_version": "probe-v2",
  "check": "api_health",
  "duration_ms": 320
}
```

- v1 词表（`probe_version=probe-v1`，适配器 `v1_up_down`）：`"status": "UP"|"DOWN"`；DOWN 时用 `reason`：`connect_timeout`/`timeout`、`connection_refused`/`conn_refused`、`dns_error`/`dns`、`http_error`（配 `status_code`，按 5xx/4xx 归类）。
- v2 词表（`probe-v2`，适配器 `v2_rich`）：`"result"` 取 `ok`/`success`、`connect_timeout`、`read_timeout`、`timeout`（归为 deadline 超时）、`connection_refused`、`dns_error`、`http_status`（配 `status_code`）、`http_5xx`、`http_4xx`、`error`。
- `check` 接受规范 ID 或登记的别名（如 `health`/`api_health`/`api.health` 都映射到 `api.health`；`db`/`db_tcp`/`postgres` → `db.tcp`）。
- 时间支持 `...Z` 与带偏移 ISO；裸时间按 UTC 处理。

其他行类型：

```json
{"kind":"capability_registered","ts":"...","profile": { /* CapabilityProfile，形状同 GET /api/capabilities 元素 */ }}
{"kind":"lifecycle","ts":"...","probe_id":"p-old","action":"upgrade",
 "from_version":"probe-v1","to_version":"probe-v2","note":"可选中文说明"}
{"kind":"checkpoint","label":"before-backfill","ts":"...","note":"回放引擎专用：触发一次快照对比；服务摄入时忽略"}
```

自定义能力画像（`POST /api/capabilities` 或 capability 行）字段：`version`（`^[a-z0-9][a-z0-9._-]{0,63}$`）、`generation`（正整数，决定跨代采用优先级）、`display_name`、`adapter`（`v1_up_down` 或 `v2_rich`）、`timeout: {mode: connect_only|deadline, timeout_ms, covers: [...], semantics_id}`、`sample_interval_s`、`checks: [{check_id, label, target, kind, raw_names:[...]}]`（别名跨检查不得冲突）、可选 `notes`。内置两代画像见 `avreport/capabilities.py:build_builtin_profiles()`。

## 代码结构

```
avreport/
  model.py          常量、UTC/窗口对齐、标签、百分比、CJK 宽度对齐、条形
  capabilities.py   CheckSpec/TimeoutSpec/CapabilityProfile、CapabilityRegistry（内置 v1/v2、校验）
  store.py          SQLite(WAL) 四表、event_id 幂等、窗口快照哈希修订
  normalize.py      两套词表解释器、CanonicalObs、调和、SampleCluster/簇采用
  report.py         ReportEngine：网格聚合、覆盖、合同组/basis/时代矩阵、快照持久化
  scenario.py       确定性 525 行剧本生成与 JSONL 读写
  formatting.py     中文终端报告（能力/时间线/自检/窗口表/明细/可比性/矩阵/diff/调和）
  replay.py         流式回放、checkpoint 快照、幂等验证、32 项自检
  service.py        ThreadingHTTPServer、后台重算线程、spool 线程、内嵌仪表盘
  cli.py            serve / replay / gen-scenario / report / capabilities
tests/              test_capabilities(9) test_normalize(4) test_report(4)
                    test_replay(3) test_service(6)，共 26 个
scenarios/flap_history.jsonl   交付场景（525 行）
examples/replay_output.txt     完整回放报告存档（32 PASS）
scripts/run_demo.sh            生成场景 + 回放一键脚本
scripts/serve_demo.sh          服务 + spool 演示启动脚本
```

## 设计假设与可调参数

- 统计窗口固定 **300s、UTC 对齐网格**（W00 从 00:00 起；标签 `W{index:02d}`）。API 支持 `?window=` 在 30–86400s 间临时重算（使用独立引擎，不影响服务主窗口）。
- 采样间隔 **60s**；两代探针相位错开约 15s。去重采用**锚点中心贪心聚类、容差 30s**（与半槽等宽；簇中心随成员时间均值更新，配合“锚点最近且在容差内才归入”的规则避免跨槽链式合并——有专门测试验证 5 个相邻槽 × 双相位记录聚成 5 簇而非 1 簇）。若真实部署的采样相位/抖动不同，可在 `ReportEngine(dedup_tolerance_s=...)` 调整。
- 簇级采用策略：窗口 headline 版本取窗内最高 `generation`；同一簇内最高代成员自身出现分歧时取其中的失败结论；只要簇内存在 fail，`conservative_outcome` 即为 fail（报表同时给出采用可用率与保守可用率）。
- 可比性基于**登记合同**而非仅版本号：同一版本若超时语义/范围不同应登记为不同 `version`（或后续扩展 signature）；合同签名包含版本、检查集合、`semantics_id` 与适配器。
- 服务默认绑定 `127.0.0.1`；如需对外暴露请自行置于反向代理/鉴权之后。SQLite 单文件 + WAL，适合单机本地持续运行；后台重算周期默认 15s（演示脚本用 10s）。

## 提交说明

当前未执行 git commit（按约定等待明确指示）。运行时产物 `data/`、`spool/processed/`、`spool/failed/`、`spool/*.jsonl` 已加入 `.gitignore`；`scenarios/` 与 `examples/` 为交付物。

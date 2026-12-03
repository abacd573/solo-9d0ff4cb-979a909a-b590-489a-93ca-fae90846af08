# 分拣线推理网关 · Sorting Inference Gateway

工件到达岔口前，分拣线需要三选一：**放行（pass）/ 剔除（reject）/ 转人工（manual）**。
本项目用 **FastAPI** 实现推理网关：在 `/docs` 提交 **划痕长度、亮度差、判定时限**，
返回送检号；按送检号查询**去向**与**判定来源**，并可查看**唯一精检执行位**的占用者。

内置两个**按特征分类、耗时可调**的本地模型样例（粗筛 `coarse-screen-v1`、精检
`fine-inspect-v1`，纯 Python 确定性规则，无外部模型/网络依赖），并用 asyncio 实现
“粗筛分流 → 精检单执行位优先级调度 → 送检时限看门狗 → 迟到结果不改判”的完整语义。

---

## 1. 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| FastAPI 推理网关，`/docs` 提交划痕长度、亮度差、判定时限 | `POST /api/inspections`（`app/schemas.py`），Swagger 由 FastAPI 自动生成在 `/docs`；根路径另有可视化面板 `/` |
| 两个按特征分类、耗时可调的本地模型样例 | `app/models.py`：`CoarseScreenModel`（快速加权评分）、`FineInspectionModel`（归一化+交互项逻辑评分）；`duration_ms` 可经环境变量或 `PUT /api/models/{name}/duration`、`PUT /api/config` 热调 |
| 粗筛置信度达标就用粗筛，未达标才采用精检 | `confidence >= coarse_confidence_threshold`（默认 0.75）即终判 `source=coarse`；否则采用精检 `source=fine`。**提前精检先出结果时也不越过粗筛**：粗筛未返回且未到时限则单据保持 `processing`（`fine.awaiting_coarse=true`），粗筛达标用粗筛（精检只留档），粗筛不达标复用该已完成结果 |
| 精检可提前开跑 | 请求可选 `early_start=true`（或设 `EARLY_START_DEFAULT=true`）：受理即入一条 `speculative_early`（P1）预判任务；粗筛确认未达标后**原地提升**为 `coarse_failed`（P0）；粗筛高置信时，排队中的预判任务撤销，已在跑的不打断 |
| 只有一个执行位，空出时优先已知粗筛未达标的工件 | `app/engine.py` 中单个 `fine-worker-1` 协程串行消费；队列按 `(priority_rank, enqueue_seq)` 取任务，P0 永远先于 P1 |
| 即使转人工，在跑的精检也要等实际结束才腾位 | 执行位 `slot_job_id` 只在 `await asyncio.to_thread(fine.predict, ...)` **真正返回后**清空；超时看门狗不取消 running 任务 |
| 排队和推理共用从送检起算的时限 | 每件送检在受理瞬间记录 `t0` 与 `deadline_mono=t0+deadline_ms`；队列等待、粗筛、精检全部计入同一时限；看门狗到点触发 |
| 到点没有可用结论就转人工，迟到结果不得改判 | 看门狗在锁内把仍 `processing` 的单据置为 `manual/timeout`——**即使精检已完成，只要粗筛在时限内未返回也转人工**；终判后迟到的精检/粗筛结果只留档（`fine.late=true / result_used=false`、`coarse.late=true`），不更新去向与 `decided_at` |
| 按送检号查询去向和判定来源 | `GET /api/inspections/{id}` 返回状态、去向（含中文）、来源（含中文）、粗筛/精检明细与完整时间线 |
| 查看精检位由谁占用 | `GET /api/fine-slot` 返回 `occupied`、`occupant`（送检号/任务号/特征/已运行毫秒/配置耗时/优先级）与排队队列 |
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`（含可选 `verify` 实测服务） |
| 收尾核对 + 实测 + 写明完成内容/结果/余项 | 见 [`REPORT.md`](./REPORT.md) 与 `reports/`（pytest 日志、65 项端到端断言日志与 JSON） |

---

## 2. 快速开始（Docker Compose，推荐）

```bash
# 在仓库根目录
docker compose up --build
```

启动后：

- 交互文档（可直接 Try it out 提交三件要素）：<http://localhost:8000/docs>
- 可视化面板（提交/查询/精检位实时占用）：<http://localhost:8000/>
- 健康检查：<http://localhost:8000/health>

停止并清理：

```bash
docker compose down
```

一键在 Compose 网络内跑端到端实测（粗筛分流、判定顺序、超时占位、P0/P1 优先级与精检接位，65 项断言）：

```bash
docker compose --profile verify up --build --abort-on-container-exit verify
```

> `verify` 是 `profiles: ["verify"]` 的可选服务，依赖 `gateway` 健康检查通过后运行
> `python scripts/verify_scenario.py --base-url http://gateway:8000`，断言失败时容器退出码非 0。

### 本地直接运行（无 Docker 时）

需要 Python 3.10+：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> 若系统 `python3 -m venv` 提示缺少 ensurepip（如 Debian 精简环境），可
> `apt install python3-venv`（需 root），或用
> `curl -sS https://bootstrap.pypa.io/get-pip.py | python3 -` 引导 pip 后安装。

跑测试与实测：

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q                                   # 12 个进程内集成测试
.venv/bin/python scripts/verify_scenario.py \
    --base-url http://127.0.0.1:8000 \
    --json-out reports/verify_result.json                       # 65 项端到端断言
```

---

## 3. 在 /docs 提交一件工件

`POST /api/inspections` 请求体（三个业务要素；时限支持毫秒或秒，字段名兼容常见别名）：

```json
{
  "scratch_length_mm": 0.5,
  "brightness_diff": 25.0,
  "deadline_ms": 3000,
  "early_start": false
}
```

- `scratch_length_mm`：划痕长度（mm，0–20），越大越倾向剔除。
- `brightness_diff`：亮度差（0–255 灰度对比度），越大越倾向剔除。
- `deadline_ms`：判定时限（毫秒，1–3,600,000），**从网关受理时刻起算**；也可传
  `deadline_seconds`，或别名 `scratch_length / scratch / brightness / deadline / timeout_ms`
  乃至中文字段名。
- `early_start`：可选，精检是否提前开跑；省略时取配置 `early_start_default`（默认 false）。

curl 示例：

```bash
curl -s -X POST http://localhost:8000/api/inspections \
  -H 'Content-Type: application/json' \
  -d '{"scratch_length_mm":0.5,"brightness_diff":25,"deadline_ms":600}' | jq
```

响应（201）：

```json
{
  "submission_id": "INS-20261203083545-EC699D",
  "status": "processing",
  "status_cn": "处理中",
  "deadline_ms": 600,
  "deadline_at": "2026-12-03T08:35:45.818+00:00",
  "early_start": false,
  "query_url": "/api/inspections/INS-20261203083545-EC699D",
  "message": "已受理：请用送检号轮询查询去向与判定来源；时限自本次受理时刻起算。"
}
```

查询去向与判定来源：

```bash
curl -s http://localhost:8000/api/inspections/INS-20261203083545-EC699D | jq
```

关键字段：

```json
{
  "submission_id": "INS-...",
  "status": "manual",                 // processing | decided | manual
  "status_cn": "转人工",
  "destination": "manual",            // pass | reject | manual
  "destination_cn": "转人工",
  "decision_source": "timeout",        // coarse | fine | timeout | error
  "decision_source_cn": "超时转人工",
  "reason": "deadline_reached_without_usable_conclusion",
  "coarse": { "label": "reject", "confidence": 0.5836, "threshold": 0.75, "accepted": false,
              "inference_ms": 30.1 },
  "fine":   { "state": "completed", "label": "reject", "confidence": 0.592,
              "inference_ms": 1200.17, "result_used": false, "late": true },
  "timeline": [ { "t_ms": 0, "event": "submitted", ... }, ... ]
}
```

查看精检位占用：

```bash
curl -s http://localhost:8000/api/fine-slot | jq
```

```json
{
  "slot_id": "fine-slot-1",
  "capacity": 1,
  "occupied": true,
  "occupant": {
    "job_id": "FJ-000002-AB12CD",
    "submission_id": "INS-...",
    "priority": "coarse_failed",
    "priority_rank": 0,
    "status": "running",
    "started_elapsed_ms": 599,
    "configured_duration_ms": 1200,
    "features": {"scratch_length_mm": 0.5, "brightness_diff": 25.0}
  },
  "queue_length": 1,
  "queue": [ { "submission_id": "INS-...", "priority": "speculative_early", "priority_rank": 1 } ]
}
```

---

## 4. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 可视化面板（提交/查询/精检位/统计） |
| GET | `/docs` | Swagger 交互文档（主提交入口） |
| GET | `/health` | 健康检查（含精检位是否占用） |
| GET | `/api` | API 索引与语义说明 |
| POST | `/api/inspections` | 提交送检（201 返回送检号） |
| GET | `/api/inspections/{id}` | 按送检号查询去向、来源、模型明细、时间线（未知 404） |
| GET | `/api/inspections?limit=&destination=` | 最近记录列表，可按 `pass/reject/manual` 过滤 |
| GET | `/api/fine-slot` | 唯一精检位占用者 + 优先级队列快照 |
| GET | `/api/models` | 两个模型样例的卡片与当前耗时 |
| GET | `/api/config` | 当前运行时配置 |
| PUT | `/api/config` | 热调 `coarse_duration_ms / fine_duration_ms / coarse_confidence_threshold / early_start_default` |
| PUT | `/api/models/{name}/duration` | 调单个模型耗时，`name` 可取 `coarse`/`fine` 或全名 |
| GET | `/api/stats` | 状态/去向/来源计数与队列长度 |

调整示例（把精检调慢以复现超时占位）：

```bash
curl -s -X PUT http://localhost:8000/api/config \
  -H 'Content-Type: application/json' \
  -d '{"coarse_duration_ms":30,"fine_duration_ms":1200,"coarse_confidence_threshold":0.75}'
```

---

## 5. 调度与时限语义（实现要点）

- **单执行位**：`InspectionEngine` 内只有一个 `fine-worker-1` 协程；队列项状态
  `queued → running → done/cancelled`，`slot_job_id` 指向当前 running 任务。
  模型推理是阻塞 sleep，通过 `asyncio.to_thread` 放到线程池，事件循环不阻塞。
- **优先级**：队列选择键为 `(priority_rank, enqueue_seq)`。
  - `0 = coarse_failed`：粗筛已确认置信度不足；
  - `1 = speculative_early`：提前开跑、粗筛结果尚未确认。
  粗筛未达标时，若该单已有提前任务则**升级同一任务**（不重复入队）。
- **判定顺序（粗筛优先）**：精检完成时若粗筛尚未返回且未到时限，**不得以精检定去向**：
  单据保持 `processing`，精检记 `state=completed, awaiting_coarse=true, result_used=false`
  （时间线 `fine_completed_awaiting_coarse`）。粗筛随后返回时：
  达标 → 终判 `source=coarse`，已完成的精检只留档（`superseded_by=coarse`、
  `fine_result_archived_not_used`）；不达标 → 直接复用该已完成结果终判 `source=fine`
  （`fine_result_reused_after_coarse_failed`），不重复推理。
- **精检接位**：执行位只在模型实际返回后释放；提前精检即使先完成，也照常释放并按
  `(priority_rank, enqueue_seq)` 接下一单（已完成待判的任务不占位）。
- **时限看门狗**：每单一个任务，`asyncio.sleep(deadline - elapsed)` 后在全局锁内
  检查 `status == processing` 才转人工；若已有可用终判则看门狗空转退出。
  **精检已完成但粗筛在时限内未返回，同样转人工**（精检结果 `result_used=false` 留档）。
- **竞争与不改判**：所有状态迁移都在同一把 `asyncio.Lock` 下完成。终判作出后，
  迟到的精检结果记 `fine.late=true, result_used=false` + `late_fine_result_discarded`
  （若终判来源是粗筛则记 `superseded_fine_result_discarded`）；迟到的粗筛结果记
  `coarse.late=true` + `coarse_result_ignored`。`destination / decision_source /
  decided_at` 均不再改变。
- **超时后的队列处理**：到点时仍 `queued`（从未上执行位）的精检任务直接取消；
  已 `running` 的任务继续跑完，执行位在其真实结束后才释放——这正是
  “超时占位”可被 `GET /api/fine-slot` 观测到的原因。
- **内存存储**：送检单与任务保存在进程内存（软上限 `MAX_RECORDS`，默认 2000，
  活动单不淘汰）。网关重启数据清空；这是网关样例的有意简化（见 REPORT 余项）。

### 超时占位时序（实测数值，见 `reports/verify_run.log`）

```
t=0ms      POST 受理 INS-...EC699D，deadline=600ms；粗筛(30ms)启动
t≈30ms     粗筛 conf=0.584 < 0.75 → 精检入队并立即上唯一执行位（fine=1200ms）
t≈631ms    看门狗到点：status=manual, source=timeout；此时 slot 仍被该单占用
           （occupant.started_elapsed≈599ms，fine.state=running）
t≈1250ms   精检实际结束（inference_ms=1200.17）→ slot 释放；迟到结果 label=reject
           被标记 late=true / result_used=false；单据仍为 manual/timeout，decided_at 不变
```

### 判定顺序时序（实测数值）

```
配置 coarse=400ms / fine=50ms，early_start=true
t≈51ms     精检先返回（completed）；粗筛未回 → 单据 processing，awaiting_coarse=true
t≈401ms    粗筛返回：
             达标（0.05/5, conf=1.0, pass）→ source=coarse/pass，精检结果只留档
             不达标（0.5/25, conf=0.584）  → 复用精检结果 source=fine/reject
到期限未回   coarse=900ms / deadline=250ms → t≈250ms 转 manual/timeout（精检已完成也不采用）
             t≈900ms 迟到粗筛返回 → coarse.late=true，结论仍为 manual/timeout、decided_at 不变
```

### 优先级时序（实测数值）

```
A 粗筛未达标 → A 的精检占用执行位 700ms
K 提交 → 粗筛 100ms 确认未达标 → K 以 P0 入队
E 以 early_start 提交 → P1 预判任务立即入队；随后把粗筛耗时调到 2500ms，E 粗筛身份未知
A 结束 → worker 选择 K(P0) 上执行位（K started=08:35:47.274），
         而更早入队的 E（enqueued=08:35:46.930）仍在队列且 priority_rank=1、coarse=None
K 结束 → E 才上执行位并正常终判
```

---

## 6. 两个模型样例的分类规则

特征归一化均为确定性函数，结果可复现；`duration_ms` 只模拟耗时，不影响分类。

**粗筛 `coarse-screen-v1`（默认 80ms）**

```
scratch_score   = clamp((scratch_mm - 0.15) / 0.85, 0, 1)   # 0.15mm 以下为 0，1.0mm 以上满分
brightness_score= clamp((bright_diff - 8) / 40, 0, 1)       # 8 以下为 0，48 以上满分
risk            = 0.65*scratch_score + 0.35*brightness_score
label           = reject if risk >= 0.5 else pass
confidence      = 0.5 + |risk - 0.5|          # 边界处 0.5，远处趋近 1.0
```

默认阈值 `0.75` 下的典型行为：

| 划痕 mm | 亮度差 | risk | 粗筛置信度 | 粗筛结论 | 是否走精检 |
| --- | --- | --- | --- | --- | --- |
| 0.05 | 5 | 0.000 | 1.000 | pass（放行） | 否，直接采用粗筛 |
| 1.20 | 60 | 1.000 | 1.000 | reject（剔除） | 否，直接采用粗筛 |
| 0.50 | 25 | 0.416 | 0.584 | pass 侧但没把握 | **是**；精检 logit≈0.372 → p_reject≈0.592 → reject |

**精检 `fine-inspect-v1`（默认 600ms）**

```
x_s = clamp(scratch_mm / 1.2, 0, 1)
x_b = clamp(bright_diff / 60, 0, 1)
logit = 2.2*x_s + 1.6*x_b + 0.8*x_s*x_b - 1.35
p_reject = sigmoid(logit)
label = reject if p_reject >= 0.5 else pass
confidence = max(p_reject, 1-p_reject)
```

精检承接所有粗筛未达标件，其结论即最终去向（不再设第二道置信闸门，符合
“未达标才采用精检”的描述）。

---

## 7. 配置项（环境变量 / `.env`）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `COARSE_DURATION_MS` | `80` | 粗筛模拟推理耗时（毫秒） |
| `FINE_DURATION_MS` | `600` | 精检模拟推理耗时（毫秒） |
| `COARSE_CONFIDENCE_THRESHOLD` | `0.75` | 粗筛置信度达标阈值（0.5–0.999） |
| `EARLY_START_DEFAULT` | `false` | 新送检是否默认允许精检提前开跑 |
| `MAX_RECORDS` | `2000` | 内存记录软上限 |
| `PORT` | `8000` | Compose 宿主机映射端口 |
| `HOST` | `0.0.0.0` | uvicorn 监听地址（容器内固定 0.0.0.0） |

运行时也可用 `PUT /api/config` 热改，立即对后续推理生效（见第 4 节）。
复制 [`.env.example`](./.env.example) 为 `.env` 后，Compose 会自动插值。

---

## 8. 目录结构

```
/workspace
├── app/
│   ├── __init__.py
│   ├── main.py            # FastAPI 路由、lifespan、OpenAPI 元信息
│   ├── config.py          # 环境变量 Settings
│   ├── schemas.py         # /docs 请求体（多别名、时限二选一）
│   ├── models.py          # 两个本地模型样例（分类规则 + 可调耗时）
│   ├── engine.py          # 状态机 / 单精检位 worker / 优先级队列 / 时限看门狗
│   └── dashboard.py        # 根路径可视化面板（内联 HTML/JS，无外部依赖）
├── scripts/
│   └── verify_scenario.py # 零依赖端到端实测（65 项断言，可对任意 base-url）
├── tests/
│   └── test_gateway.py    # 12 个 pytest 进程内集成测试
├── reports/                # 实测日志与样例 JSON（证据）
├── Dockerfile
├── docker-compose.yml      # gateway + 可选 verify profile
├── .dockerignore / .gitignore / .env.example
├── requirements.txt / requirements-dev.txt / pytest.ini
├── README.md
└── REPORT.md               # 完成内容、实测结果、余项
```

## 9. 复现实验的最短路径

```bash
# 终端 1：起服务（或 docker compose up --build）
.venv/bin/python -m uvicorn app.main:app --port 8000

# 终端 2：
.venv/bin/python -m pytest -q
.venv/bin/python scripts/verify_scenario.py --base-url http://127.0.0.1:8000
```

# 交付报告：分拣线推理网关（FastAPI + Docker Compose）

- 日期：2026-12-03
- 仓库：`/workspace`（初始提交为平台档案；本次修复改动 `app/engine.py` 等，尚未提交）
- 结论：**需求全部落地；本次修复了“提前精检先出结果即越过粗筛定去向”的判定顺序缺陷；pytest 12/12 通过；对真实运行的 uvicorn 服务执行端到端实测 65/65 断言通过，覆盖粗筛达标、粗筛不达标、到期未回、精检接位四条路径。**
- 唯一环境限制：本沙箱内没有 Docker CLI / 守护进程 / socket，且无 root，因此**未能在本机实际执行 `docker compose up`**；Compose/Dockerfile 已通过结构与插值校验，容器启动命令与本地实测命令完全一致（详见第 3、5 节）。

---

## 1. 完成内容

### 1.1 交付文件

```
/workspace
├── app/
│   ├── __init__.py
│   ├── main.py            # FastAPI 应用：12 个路由、lifespan 启停引擎、CORS、OpenAPI 中文描述
│   ├── config.py          # 环境变量 Settings（耗时/阈值/提前开跑默认/记录上限）
│   ├── schemas.py         # InspectionCreate / ConfigUpdate / ModelDurationUpdate
│   ├── models.py          # 两个本地模型样例（确定性特征分类 + 可调 duration_ms + 计时）
│   ├── engine.py          # 编排核心：Submission 状态机、FineJob 队列、单 worker、优先级、看门狗
│   └── dashboard.py       # 根路径可视化面板（原生 JS，语法经 node --check 通过）
├── scripts/
│   └── verify_scenario.py # 零第三方依赖端到端实测脚本（65 项断言，可打任意 base-url）
├── tests/
│   └── test_gateway.py    # 12 个 FastAPI TestClient 集成测试
├── reports/               # 实测证据（日志/JSON/样例单据）
│   ├── verify_run.log         # 端到端实测完整输出（65 PASS）
│   ├── verify_result.json     # 断言机器可读结果
│   ├── pytest.log             # pytest 输出（12 passed）
│   ├── uvicorn.log            # 实测期间服务日志（仅 1 条预期 404，无 Traceback/5xx）
│   ├── sample_timeout_record.json  # 超时工件最终单据（manual/timeout + 迟到精检留档）
│   └── sample_slot_after_drain.json
├── Dockerfile             # python:3.12-slim + requirements + app/scripts + HEALTHCHECK
├── docker-compose.yml     # gateway（默认）+ verify（profiles: [verify]）
├── requirements.txt       # fastapi 0.115.6 / uvicorn[standard] 0.34.0 / pydantic>=2.7,<3
├── requirements-dev.txt   # + httpx / pytest
├── pytest.ini             # pythonpath=.
├── .env.example           # 全部环境变量与默认值说明
├── .dockerignore / .gitignore
├── README.md              # 完整使用文档（启动、API、语义、模型公式、复现路径）
└── REPORT.md              # 本报告
```

### 1.2 本次修复：提前精检先出结果时的判定顺序

**缺陷**：开启 `early_start` 后，若精检先返回，`_execute_fine_job` 会在单据仍
`processing` 时直接用精检结论终判（`decision_source=fine`），完全不看粗筛是否已返回。
即使粗筛随后达标，也已无法改判；且精检位被“已定案”占用语义掩盖。

**修复**（`app/engine.py`）：

1. 精检完成时若 `sub.coarse is None`（粗筛尚未返回）且单据仍 `processing`：
   仅记录结果（`fine.state=completed`、`awaiting_coarse=true`、`result_used=false`），
   单据保持 `processing`、去向为空，时间线记 `fine_completed_awaiting_coarse`。
   **查单显示“精检已完成、工件仍待判”。**
2. 粗筛回调成为唯一定夺入口（`sub.coarse` 已写入后）：
   - 粗筛达标 → 终判 `coarse`；若精检已完成，调 `_archive_fine_result_locked`
     记 `fine.superseded_by=coarse` / `fine_result_archived_not_used`，`result_used=false`；
   - 粗筛不达标且精检已完成 → 调 `_decide_with_fine_locked` 复用该结果终判 `fine`
     （时间线 `fine_result_reused_after_coarse_failed`），不新建任务、不重复推理。
3. 时限看门狗：精检已完成但粗筛未返回时，到点仍转 `manual/timeout`，
   已完成的精检结果按留档处理；随后迟到的粗筛只写 `coarse.late=true` +
   `coarse_result_ignored`，不改 `destination/decision_source/decided_at`。
4. 精检位不变：`slot_job_id` 只在模型实际返回后清空；提前精检先完成后
   照常释放并按 `(priority_rank, enqueue_seq)` 接下一条任务。
5. 兜底：粗筛推理异常转人工时，若精检已完成待判，同样归档其结果。

### 1.3 需求逐条落地

1. **FastAPI 推理网关，`/docs` 提交三要素**：`POST /api/inspections` 的请求体
   `InspectionCreate` 含 `scratch_length_mm`（划痕长度）、`brightness_diff`（亮度差）、
   `deadline_ms`（判定时限，另兼容 `deadline_seconds` 及 `scratch_length/brightness/deadline`
   乃至中文字段名）。FastAPI 自动生成 `/docs` Swagger 表单（已实测 `/docs` 200、
   `/openapi.json` 200 且 schema 含全部字段与示例）。另附 `/` 可视化面板。
2. **两个按特征分类、耗时可调的本地模型样例**：
   - `coarse-screen-v1` 粗筛：双特征归一化加权风险分，输出 `pass/reject + confidence`，
     置信度在决策边界处最低（0.5）、远处趋近 1；默认 80ms。
   - `fine-inspect-v1` 精检：更细断点 + 划痕×亮度交互项的 logit/sigmoid；默认 600ms。
   - 耗时通过模型实例 `duration_ms` 在 `predict` 内 `sleep` 模拟，可经环境变量、
     `PUT /api/config`、`PUT /api/models/{coarse|fine}/duration` 热调，下一次推理即生效；
     每次推理回传 `configured_duration_ms` 与实测 `inference_ms`。
3. **粗筛达标用粗筛，未达标才用精检**：粗筛完成时 `confidence >= threshold`（默认 0.75）
   即终判 `destination=pass|reject, decision_source=coarse`，精检状态保持
   `not_required`；否则精检结论成为终判 `decision_source=fine`。
4. **精检可提前开跑 + 单执行位 + 优先级**：`early_start=true`（或
   `EARLY_START_DEFAULT=true`）时受理即入 P1 `speculative_early` 任务；粗筛未达标则
   把同一任务原地升级为 P0 `coarse_failed`，粗筛高置信则撤销仍在排队的预判任务
   （已在跑的不打断）。唯一 worker `fine-worker-1` 串行消费，选择键
   `(priority_rank, enqueue_seq)`，保证空出执行位时已知粗筛未达标者优先。
5. **转人工后在跑精检仍等到实际结束才腾位**：`slot_job_id` 仅在
   `await asyncio.to_thread(fine.predict, ...)` 真正返回后的同一把状态锁内清空；
   超时看门狗只取消 `queued` 任务，绝不取消 `running` 任务。
6. **排队与推理共用送检起算时限、到点转人工、迟到不改判**：受理即记录 `t0` 与
   `deadline_mono=t0+deadline_ms` 并武装看门狗；到点在锁内检查仍 `processing` 才置
   `manual/timeout`；精检/粗筛晚到的结果在终态单据上只归档
   （`fine.late=true, result_used=false` + `late_fine_result_discarded` 时间线），
   不改 `destination / decision_source / decided_at`。
7. **按送检号查询去向和判定来源**：`GET /api/inspections/{id}` 返回中英文状态/去向/来源、
   粗筛与精检明细、相对毫秒时间线；另有列表与统计接口。
8. **查看精检位占用者**：`GET /api/fine-slot` 返回 `occupied`、`occupant`
   （送检号、任务号、优先级、特征、已运行毫秒、配置耗时）与有序 `queue`。
9. **Docker Compose 启动**：`Dockerfile`（非 root 外的标准 slim 镜像、层缓存、
   urllib HEALTHCHECK）+ `docker-compose.yml`（端口映射、环境变量插值、健康检查、
   `verify` 可选 profile 一键实测）。

### 1.4 并发正确性手段

- 所有状态迁移集中在单个 `asyncio.Lock` 内完成；看门狗、粗筛回调、精检完成回调之间
  的竞争由“加锁 → 重读单据状态 → 条件迁移”串行化。
- 阻塞式模型推理一律 `asyncio.to_thread`，事件循环不被 sleep 阻塞；精检并发度由
  单 worker 严格限制为 1。
- worker 采用“每轮先加锁取任务、队空才 `Event.wait()`，唤醒后重新加锁检查”的模式，
  无丢失唤醒。
- 每个送检的看门狗/粗筛任务纳入引擎任务集合，关闭 lifespan 时统一取消、回收。

---

## 2. 实测环境与方式

- 环境：Debian 12 容器（内核 6.8），Python 3.11.2（系统无 pip、无 `python3-venv`），
  无 docker/podman 二进制、无 `/var/run/docker.sock`、无 sudo/root。
- 依赖引导：下载官方 `get-pip.py` 到独立目录，以 `python -I` 引导出
  `/workspace/.venv`，安装 `fastapi==0.115.6`、`uvicorn[standard]==0.34.0`、
  `pydantic==2.14.4`、`httpx==0.28.1`、`pytest==8.3.4`、`pyyaml==6.0.2`（PyPI 可达）。
- 实测三层：
  1. `python -m compileall` 全部源码编译通过；
  2. `pytest` 进程内 ASGI 集成测试（`TestClient` 走完整 lifespan）；
  3. 用 venv uvicorn 按 Dockerfile CMD 等价方式启动真实服务（127.0.0.1:8000），
     运行零依赖 `scripts/verify_scenario.py` 打真实 HTTP，并另在 8001 端口按容器
     `CMD ["uvicorn","app.main:app",...]` 的原始调用做冒烟。
- Compose 校验：因无守护进程且 GitHub release 资产下载极慢（4 分钟仅 ~0.8MB），
  未能取得 Compose 二进制；改用 PyYAML 解析 + 插值模拟 + 上下文/Dockerfile 一致性
  校验脚本（36 项检查全部 PASS、0 FAIL，脚本在 `/tmp/gsb-scripts/validate_compose.py`）。

---

## 3. 实测结果

### 3.1 自动化测试

```
$ python3 -m pytest -q
............                                                             [100%]
12 passed, 5 warnings in 5.91s
```

12 个用例（`reports/pytest.log`），新增 4 个判定顺序/接位回归用例：

1. `test_health_docs_and_two_models` — health、`/docs`、两个模型卡片与可调标记；
2. `test_unknown_submission_404`；
3. `test_coarse_high_confidence_routes_pass_and_reject` — 清晰件粗筛 1.0 置信分流；
4. `test_coarse_below_threshold_uses_fine` — 模糊件粗筛不达标→精检采用；
5. `test_deadline_timeout_escalates_but_running_fine_keeps_slot` — **超时占位核心用例**
   （deadline 150ms / fine 500ms：到点 manual 时 slot 仍占用、fine=running；
   ~500ms 后才释放；迟到结果 `late=true/result_used=false`，`decided_at` 不变，
   `inference_ms>=450`）；
6. `test_priority_known_coarse_failed_beats_speculative_early` — **优先级核心用例**
   （A 占 slot；K 以 P0 排队；E 以 P1 提前入队且粗筛调慢到 2000ms 身份未知；
   A 结束后选中 K，E 仍在队列 rank=1 且 `coarse is None`；最终全部排空终判）；
7. `test_early_start_high_confidence_coarse_decides_but_running_fine_finishes` —
   提前精检已在跑时粗筛高置信定案，精检跑完仅留档（`superseded_by=coarse`）不改判；
8. `test_config_and_model_duration_endpoints` — 模型耗时/阈值热调、未知模型 404、
   缺时限 422；
9. `test_early_fine_first_waits_for_coarse_then_reuses_fine_when_coarse_fails` —
   精检先完成（粗筛 300ms / 精检 40ms）：精检完成时单据仍 `processing`、
   `awaiting_coarse=true`、去向为空、执行位已释放；粗筛随后未达标 -> 复用精检结果
   终判 `fine` 且只推理一次；
10. `test_early_fine_first_coarse_high_confidence_wins_and_fine_archived` —
   同一时序下粗筛达标 -> 终判 `coarse/pass`，精检结果 `result_used=false`、
   `superseded_by=coarse`，时间线 `fine_result_archived_not_used`；
11. `test_deadline_with_completed_fine_but_missing_coarse_escalates_manual` —
   精检已完成、粗筛 600ms 未回、时限 200ms -> 转 `manual/timeout`；迟到粗筛
   `coarse.late=true` 且不改判、`decided_at` 不变；
12. `test_fine_slot_releases_and_serves_next_priority_job` — 提前精检先完成后
   执行位释放，随后的 P0 任务被正常接上，两件均 `source=fine` 终判。

5 条 warning 均为 pydantic 2.14 对 FastAPI 0.115 生成 schema 时
`Field(validation_alias=...)` 的 `UnsupportedFieldAttributeWarning` 噪声；
**运行时别名经直接校验和 HTTP 实测均生效**（见 3.2 别名用例），不影响功能与 `/docs`。

### 3.2 端到端场景实测（真实 HTTP 服务，65/65 PASS）

完整输出：`reports/verify_run.log`；机器结果：`reports/verify_result.json`。
下面是与题目两个重点直接相关的实测数字（均为本次真实运行值）。

**A. 粗筛分流（配置 coarse=20ms / fine=120ms / 阈值 0.75）**

| 工件（划痕mm/亮度差） | 送检号 | 粗筛置信度 | 结果 | 来源 |
| --- | --- | --- | --- | --- |
| 0.05 / 5（清晰合格） | `INS-20261203200403-19DFC7` | 1.000（risk=0） | `pass` 放行 | `coarse`，`fine.state=not_required` |
| 1.20 / 60（清晰缺陷） | — | 1.000（risk=1） | `reject` 剔除 | `coarse` |
| 0.50 / 25（边界模糊） | — | **0.5836 < 0.75**（risk=0.4164） | `reject`（精检 p_reject≈0.592） | **`fine`，result_used=true** |
| 用别名 `scratch_length/brightness/deadline_seconds` 提交 0.05/5/5s | — | — | `pass` | `coarse`（别名链路可用） |

脚本中第 1 组 16 项断言全部 PASS，含未知送检号 404。

**B. 超时占位（配置 coarse=30ms / fine=1200ms；单据 `INS-20261203200403-664095`，deadline=600ms）**

- 客户端观察到转人工耗时 **629ms**（时限 600ms + 轮询/调度余量）；
  单据 `status=manual, destination=manual, decision_source=timeout`，
  `reason=deadline_reached_without_usable_conclusion`。
- 转人工后立即 `GET /api/fine-slot`：`occupied=true`，占用者正是
  `INS-20261203200403-664095`，`occupant.started_elapsed_ms=597`，
  单据 `fine.state=running`；时间线含
  `deadline_reached_escalate_manual` 与
  `fine_still_running_waits_for_actual_finish`。
- 执行位在转人工之后**又持有 617ms** 才释放（精检实际
  `inference_ms=1200.112`，与 1200ms 配置吻合；即从送检起约 1250ms 才真正结束）。
- 结束后单据（`reports/sample_timeout_record.json`）：
  `fine.state=completed, fine.late=true, fine.result_used=false`，
  晚到标签 `reject` 被记录但未采用；
  `destination` 仍为 `manual`、`decision_source` 仍为 `timeout`、
  `decided_at=2026-12-03T20:04:04.562+00:00`（转人工时刻，未被更新）；
  时间线含 `late_fine_result_discarded`。
- 该组 15 项断言全部 PASS。

**C. 优先级调度（coarse=100ms→中途调 2500ms，fine=700ms，deadline=30s）**

- A=`INS-20261203200407-...`：粗筛未达标，精检立即占用唯一执行位。
- K=`INS-20261203200407-5E0503`：提交后粗筛 100ms 确认未达标，**P0 `coarse_failed` 入队**。
- E=`INS-20261203200407-2F1CF6`：`early_start=true`，**P1 `speculative_early`
  立即入队**（`enqueued_at=2026-12-03T20:04:07.866+00:00`，早于 K 上执行位），
  此时粗筛耗时已调到 2500ms，调度时刻 E 的 `coarse=None`（身份未知）。
- A 的 700ms 精检结束、执行位空出后，快照显示占用者为 **K（priority_rank=0，
  `started_at=2026-12-03T20:04:08.209+00:00`）**，队列中仅剩 E 且
  `priority_rank=1`；时间证据断言 `E.enqueued <= K.started` 成立——
  即“更早提前入队的未知任务”没有抢占“已知粗筛未达标”的 K。
- 随后 K、E 依次执行，A/K/E 最终均为 `decided / reject / fine`；
  收尾 `GET /api/fine-slot` 为 `occupied=false, queue_length=0`。
- 该组及收尾共 10 项断言全部 PASS。

**C2. 判定顺序（coarse=400ms / fine=50ms，early_start=true；coarse=900ms / deadline=250ms）**

| 路径 | 配置 | 观察结果 |
| --- | --- | --- |
| 精检先出、粗筛达标 | coarse=400 / fine=50，0.05/5 | `t≈51ms` 精检完成，单据 `processing`、`awaiting_coarse=true`；`t≈401ms` 粗筛返回 conf=1.0 → **`coarse/pass`**，精检 `result_used=false, superseded_by=coarse`，时间线 `fine_result_archived_not_used` |
| 精检先出、粗筛不达标 | coarse=400 / fine=50，0.5/25 | 精检完成时 `processing/待判`；粗筛 conf=0.584 未达标 → **复用精检结果 `fine/reject`**，`result_used=true, awaiting_coarse=false`，`fine_finished` 仅 1 次（未重复推理） |
| 到期粗筛未回 | coarse=900 / fine=50，deadline=250 | 精检已完成；`t≈250ms` 仍转 **`manual/timeout`**，精检 `result_used=false` 留档；`t≈900ms` 迟到粗筛 `coarse.late=true`、`coarse_result_ignored`，`decided_at` 不变 |
| 精检接位 | coarse=300 / fine=60 | 提前精检先完成后执行位释放（`occupied=false`）；随后 P0 的 K 接上执行位（E `fine_finished=61ms` < K `fine_started=301ms`），E/K 均 `source=fine` 终判 |

该组 24 项断言全部 PASS（`[PASS] 粗筛达标：…` / `粗筛不达标：…` / `到期未回：…` / `精检接位：…`）。

**D. 服务端统计（实测结束时）**

```json
{"total_submissions": 15,
 "status_counts": {"processing": 0, "decided": 13, "manual": 2},
 "destination_counts": {"pass": 3, "reject": 9, "manual": 2},
 "decision_source_counts": {"coarse": 5, "fine": 8, "timeout": 2, "error": 0},
 "fine_slot_occupied": false, "fine_queue_length": 0}
```

### 3.3 其他核对

- `GET /openapi.json` 200，标题“分拣线推理网关 · Sorting Inference Gateway 1.0.0”，
  POST schema 字段 `scratch_length_mm / brightness_diff / deadline_ms /
  deadline_seconds / early_start`，模型示例已内嵌。
- `GET /` 面板 200（含提交表单/轮询脚本）；面板精检字段新增
  “已完成待粗筛定夺（去向未定）”提示。
- 按 Dockerfile 的 CMD 原始方式（工作目录下
  `python -m uvicorn app.main:app --host 127.0.0.1 --port 8001`）冒烟：
  `/health` 200、`POST /api/inspections` 201，关闭时优雅 shutdown。
- 实测期间 `reports/uvicorn.log` 全量扫描：无 `Traceback/ERROR/Exception/5xx`，
  唯一 4xx 是脚本主动验证的 `INS-DOES-NOT-EXIST → 404`。
- Compose/Dockerfile 一致性校验 36 项全过（YAML 语法、服务/profile/健康依赖、
  端口、环境变量与 `${VAR:-default}` 插值、COPY 源路径存在、Dockerfile 关键指令）。

---

## 4. 复现方式

```bash
# 方式一：Docker Compose（交付的主路径；在有 Docker 的环境）
docker compose up --build                 # 然后打开 http://localhost:8000/docs
docker compose --profile verify up --build --abort-on-container-exit verify

# 方式二：本地 venv（本报告的实测方式）
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 &
.venv/bin/python -m pytest -q
.venv/bin/python scripts/verify_scenario.py --base-url http://127.0.0.1:8000 \
    --json-out reports/verify_result.json
```

手工复现判定顺序（精检先出、粗筛未回时“已完成待判”）：开启 `early_start`，
让精检快于粗筛（粗筛 400ms、精检 50ms）：

```bash
curl -X PUT localhost:8000/api/config -H 'Content-Type: application/json' \
  -d '{"coarse_duration_ms":400,"fine_duration_ms":50}'
SID=$(curl -s -X POST localhost:8000/api/inspections -H 'Content-Type: application/json' \
  -d '{"scratch_length_mm":0.5,"brightness_diff":25,"deadline_ms":5000,"early_start":true}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["submission_id"])')
sleep 0.2; curl -s localhost:8000/api/inspections/$SID | python3 -m json.tool
#   -> status=processing, destination=null, fine.state=completed, awaiting_coarse=true
sleep 0.4; curl -s localhost:8000/api/inspections/$SID | python3 -m json.tool
#   -> 粗筛未达标 -> destination=reject, decision_source=fine, result_used=true
```

把特征换成清晰合格件 `{"scratch_length_mm":0.05,"brightness_diff":5,...}` 重跑：
粗筛随后达标 -> `decision_source=coarse`，精检 `result_used=false, superseded_by=coarse`。
把 `deadline_ms` 调到 150、粗筛 900ms，则精检先完成也会在到点转 `manual/timeout`，
迟到粗筛 `coarse.late=true` 不改判。

---

## 5. 余项与已知限制（如实说明）

1. **未在本沙箱实际运行 Docker Compose**：环境仍无 docker CLI/守护进程/socket、无 root。
   本次同样以“Compose/Dockerfile 结构校验 + 与 CMD 等价的本地 uvicorn 实测”替代，
   服务在 `127.0.0.1:8000` 按 `uvicorn app.main:app --host 0.0.0.0 --port 8000` 启动，
   状态机改动是与部署方式无关的纯应用层逻辑。在具备 Docker 的环境执行
   `docker compose up --build`，打开 `http://localhost:8000/docs` 即可按第 4 节复现。
2. **存储为进程内存**：送检单/队列不落盘，重启即清空，多副本/多 worker 不共享状态。
   题目定位是“推理网关样例”，单进程 asyncio 单精检位与需求模型一致；若要生产化，
   需换 SQLite/Redis + 持久化队列，并把精检位做成分布式锁/独立 worker 服务。
3. **模型是可解释的确定性规则样例**，不是训练得到的 ML 模型，特征尺度与权重为
   演示设定（公式见 README 第 6 节）；`duration_ms` 是 sleep 模拟耗时而非真实推理
   延迟。接入真实模型时只需让 `CoarseScreenModel/FineInspectionModel.predict`
   返回同样的 `ModelResult(label, confidence, detail)`，编排层无需改动。
4. **无认证/鉴权、无速率限制、无 TLS**，CORS 全开；作为内网网关样例可直接用，
   上线前需补 API Token、审计日志、配额与 HTTPS。
5. **时限语义基于服务端 monotonic 时钟 + asyncio 调度**：在极端 CPU 饥饿或线程池
   排队下，到点迁移与精检完成/粗筛返回的先后可能有毫秒级抖动；但锁内状态检查保证
   “先到粗筛者定夺、到点无粗筛结论才转人工、终判后迟到结果不改判”的不变量成立。
   实测各场景余量充足（判定顺序用例 400ms 粗筛对 50ms 精检；超时用例 250ms 时限对
   900ms 粗筛、600ms 时限对 1200ms 精检；断言阈值留了宽余量）。
6. 本次工作区改动**尚未 git commit**（按约定仅在用户明确要求时提交）；所有文件
   均在 `/workspace` 工作树中。`__pycache__/`、`.pytest_cache/` 由 `.gitignore` 排除；
   本次环境无 `ensurepip`，依赖安装在 `/tmp/gsb-venv/site`（未在工作区创建 `.venv`）。
   验证用 uvicorn 进程已手动停止，端口 8000/8001 均已关闭。

---

## 6. 一句话总结

网关完整实现了“粗筛置信度分流 → 精检单执行位优先级调度（支持提前开跑与提权）→
送检统一时限看门狗 → 超时转人工且在跑精检跑完才腾位、迟到结果不改判 →
按送检号查询去向/来源与精检位占用”的全部要求，并修正了提前精检先出结果时越过
粗筛定去向的判定顺序；`pytest 12/12` 与真实服务 `verify_scenario.py 65/65` 均通过，
粗筛达标 / 粗筛不达标 / 到期未回 / 精检接位四条路径均有实测证据。

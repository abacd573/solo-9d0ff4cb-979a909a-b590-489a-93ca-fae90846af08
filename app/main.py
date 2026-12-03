"""FastAPI 推理网关入口。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build

交互文档：http://localhost:8000/docs （可直接提交划痕长度、亮度差、判定时限）
可视化面板：http://localhost:8000/
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse

from . import __version__
from .config import Settings
from .dashboard import DASHBOARD_HTML
from .engine import InspectionEngine
from .models import CoarseScreenModel, Features, FineInspectionModel
from .schemas import ConfigUpdate, InspectionCreate, ModelDurationUpdate


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings.from_env()
    engine = InspectionEngine(
        coarse_model=CoarseScreenModel(duration_ms=settings.coarse_duration_ms),
        fine_model=FineInspectionModel(duration_ms=settings.fine_duration_ms),
        settings=settings,
    )
    app.state.engine = engine
    await engine.start()
    try:
        yield
    finally:
        await engine.stop()


app = FastAPI(
    title="分拣线推理网关 · Sorting Inference Gateway",
    version=__version__,
    description=(
        "工件到岔口前的决策网关：提交**划痕长度**、**亮度差**与**判定时限**，"
        "返回送检号；按送检号查询去向（放行 pass / 剔除 reject / 转人工 manual）"
        "与判定来源（粗筛 coarse / 精检 fine / 超时 timeout）。\n\n"
        "规则：粗筛置信度达标即采用粗筛；未达标才使用唯一精检位上的精检。"
        "精检可提前开跑，执行位空出时优先已知粗筛未达标的工件；"
        "提前精检即使先出结果，也须等粗筛返回才定去向（粗筛达标用粗筛，不达标复用精检）；"
        "时限从送检起算、排队与推理共用，到点无可用结论即转人工（粗筛未回也算），迟到结果不改判。"
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_engine() -> InspectionEngine:
    engine: Optional[InspectionEngine] = getattr(app.state, "engine", None)
    if engine is None:  # 仅在未走 lifespan 的极端情况下出现
        raise HTTPException(status_code=503, detail="引擎尚未启动")
    return engine


@app.get("/", response_class=HTMLResponse, include_in_schema=False, summary="可视化面板")
async def dashboard() -> HTMLResponse:
    return HTMLResponse(DASHBOARD_HTML)


@app.get("/health", tags=["运维"], summary="健康检查")
async def health() -> dict[str, Any]:
    engine = get_engine()
    return {
        "status": "ok",
        "service": "sorting-inference-gateway",
        "version": __version__,
        "fine_slot_occupied": engine.is_slot_occupied(),
    }


@app.get("/api", tags=["元信息"], summary="API 索引")
async def api_index() -> dict[str, Any]:
    return {
        "service": "sorting-inference-gateway",
        "version": __version__,
        "docs": "/docs",
        "dashboard": "/",
        "endpoints": {
            "submit": "POST /api/inspections",
            "get_by_id": "GET /api/inspections/{submission_id}",
            "list": "GET /api/inspections",
            "fine_slot": "GET /api/fine-slot",
            "models": "GET /api/models",
            "config_get": "GET /api/config",
            "config_update": "PUT /api/config",
            "model_duration": "PUT /api/models/{model_name}/duration",
            "stats": "GET /api/stats",
            "health": "GET /health",
        },
        "semantics": {
            "destination": {"pass": "放行", "reject": "剔除", "manual": "转人工"},
            "decision_source": {
                "coarse": "粗筛置信度达标，直接采用",
                "fine": "粗筛未达标，采用精检（含提前精检先出结果后复用）",
                "timeout": "时限到点无可用结论，转人工；迟到精检/粗筛只留档不改判",
            },
        },
    }


@app.post(
    "/api/inspections",
    status_code=201,
    tags=["送检与查询"],
    summary="提交一件工件（划痕长度、亮度差、判定时限）",
)
async def create_inspection(body: InspectionCreate) -> dict[str, Any]:
    try:
        deadline_ms = body.resolved_deadline_ms()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    features = Features(
        scratch_length_mm=body.scratch_length_mm,
        brightness_diff=body.brightness_diff,
    )
    sub = await get_engine().submit(features, deadline_ms, body.early_start)
    return {
        "submission_id": sub.submission_id,
        "status": sub.status,
        "status_cn": "处理中",
        "deadline_ms": deadline_ms,
        "deadline_at": sub.deadline_at,
        "early_start": sub.early_start,
        "query_url": f"/api/inspections/{sub.submission_id}",
        "message": "已受理：请用送检号轮询查询去向与判定来源；时限自本次受理时刻起算。",
    }


@app.get(
    "/api/inspections/{submission_id}",
    tags=["送检与查询"],
    summary="按送检号查询去向和判定来源（含完整时间线）",
)
async def get_inspection(submission_id: str) -> dict[str, Any]:
    record = await get_engine().record_dict(submission_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"未知送检号：{submission_id}")
    return record


@app.get("/api/inspections", tags=["送检与查询"], summary="列出最近送检记录")
async def list_inspections(
    limit: int = Query(default=50, ge=1, le=500),
    destination: Optional[str] = Query(
        default=None, pattern="^(pass|reject|manual)$", description="按去向过滤：pass/reject/manual"
    ),
) -> dict[str, Any]:
    items = await get_engine().list_records(limit=limit, destination=destination)
    return {"total": len(items), "items": items}


@app.get("/api/fine-slot", tags=["精检位"], summary="查看唯一精检执行位由谁占用及排队队列")
async def fine_slot() -> dict[str, Any]:
    return await get_engine().slot_snapshot()


@app.get("/api/models", tags=["模型与配置"], summary="查看两个本地模型样例及其当前耗时")
async def list_models() -> dict[str, Any]:
    return {"models": get_engine().config_snapshot()["models"]}


@app.get("/api/config", tags=["模型与配置"], summary="查看运行时配置（耗时/阈值/提前开跑默认）")
async def get_config() -> dict[str, Any]:
    return get_engine().config_snapshot()


@app.put("/api/config", tags=["模型与配置"], summary="运行时调整模型耗时、粗筛阈值、提前开跑默认")
async def update_config(body: ConfigUpdate) -> dict[str, Any]:
    updates = body.model_dump(exclude_unset=True)
    return await get_engine().update_config(**updates)


@app.put(
    "/api/models/{model_name}/duration",
    tags=["模型与配置"],
    summary="调整指定模型的模拟推理耗时（毫秒）",
)
async def update_model_duration(model_name: str, body: ModelDurationUpdate) -> dict[str, Any]:
    try:
        model = get_engine().set_model_duration(model_name, body.duration_ms)
    except KeyError as exc:
        raise HTTPException(
            status_code=404,
            detail=(
                f"未知模型 {model_name!r}；可选：coarse（粗筛）、fine（精检），"
                "或完整模型名 coarse-screen-v1 / fine-inspect-v1"
            ),
        ) from exc
    return {"updated": True, "model": model.card()}


@app.get("/api/stats", tags=["运维"], summary="去向/来源计数与精检位状态")
async def stats() -> dict[str, Any]:
    return await get_engine().stats()

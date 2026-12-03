"""FastAPI 请求/响应相关的 Pydantic 模型（也是 /docs 的表单 schema）。"""
from __future__ import annotations

from typing import Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class InspectionCreate(BaseModel):
    """提交一件工件到推理网关。

    三个必填业务要素：划痕长度、亮度差、判定时限（从送检时刻起算）。
    时限同时接受 ``deadline_ms``（毫秒，推荐）或 ``deadline_seconds``（秒）；
    字段名也兼容常见别名，方便脚本/评测直接构造请求。
    """

    model_config = ConfigDict(
        populate_by_name=True,
        extra="ignore",
        json_schema_extra={
            "example": {
                "scratch_length_mm": 0.5,
                "brightness_diff": 25.0,
                "deadline_ms": 3000,
                "early_start": False,
            }
        },
    )

    scratch_length_mm: float = Field(
        ...,
        ge=0.0,
        le=20.0,
        description="划痕长度（毫米，0..20）。越大越可能剔除。",
        validation_alias=AliasChoices(
            "scratch_length_mm", "scratch_length", "scratch_len", "scratch", "划痕长度"
        ),
        json_schema_extra={"example": 0.5},
    )
    brightness_diff: float = Field(
        ...,
        ge=0.0,
        le=255.0,
        description="亮度差（灰度对比度，0..255）。越大越可能剔除。",
        validation_alias=AliasChoices(
            "brightness_diff",
            "brightness_difference",
            "brightness_contrast",
            "brightness",
            "亮度差",
        ),
        json_schema_extra={"example": 25.0},
    )
    deadline_ms: Optional[int] = Field(
        default=None,
        ge=1,
        le=3_600_000,
        description="判定时限（毫秒），从网关受理送检的时刻起算；排队与推理共用。",
        validation_alias=AliasChoices("deadline_ms", "deadline", "timeout_ms", "deadline_millis", "判定时限"),
        json_schema_extra={"example": 3000},
    )
    deadline_seconds: Optional[float] = Field(
        default=None,
        ge=0.001,
        le=3600.0,
        description="判定时限（秒），与 deadline_ms 二选一。",
        validation_alias=AliasChoices("deadline_seconds", "deadline_sec", "deadline_s"),
        json_schema_extra={"example": 3.0},
    )
    early_start: Optional[bool] = Field(
        default=None,
        description=(
            "精检是否允许提前开跑：true 时受理后立即把精检作为低优先级“预判任务”入队，"
            "粗筛未达标会把它提升为高优先级；false（或留空走默认配置）时粗筛未达标才入队。"
        ),
        json_schema_extra={"example": False},
    )

    def resolved_deadline_ms(self) -> int:
        if self.deadline_ms is not None:
            return int(self.deadline_ms)
        if self.deadline_seconds is not None:
            return max(1, int(round(self.deadline_seconds * 1000.0)))
        raise ValueError("必须提供判定时限：deadline_ms 或 deadline_seconds 至少一个")


class ConfigUpdate(BaseModel):
    """运行时调整网关参数；所有字段均可选，只更新传入项。"""

    model_config = ConfigDict(extra="ignore")

    coarse_duration_ms: Optional[int] = Field(default=None, ge=0, le=10_000, description="粗筛模型模拟耗时（毫秒）")
    fine_duration_ms: Optional[int] = Field(default=None, ge=0, le=10_000, description="精检模型模拟耗时（毫秒）")
    coarse_confidence_threshold: Optional[float] = Field(
        default=None, ge=0.5, le=0.999, description="粗筛置信度达标阈值，达到即采用粗筛结论"
    )
    early_start_default: Optional[bool] = Field(default=None, description="新送检是否默认允许精检提前开跑")


class ModelDurationUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    duration_ms: int = Field(..., ge=0, le=10_000, description="该模型的模拟推理耗时（毫秒），0 表示不模拟等待")

"""运行时配置。

静态默认值来自环境变量（Docker Compose 注入）；模型耗时、粗筛置信度阈值、
精检提前开跑默认值还可以在进程运行期间通过 ``PUT /api/config`` 调整，
两个模型样例持有同一个可变 ``duration_ms``，调整后下一次推理即生效。
"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _env_int(name: str, default: int, *, minimum: int = 0, maximum: int = 10_000) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"环境变量 {name} 必须是整数，实际为 {raw!r}") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(f"环境变量 {name}={value} 超出允许范围 [{minimum}, {maximum}]")
    return value


def _env_float(name: str, default: float, *, minimum: float = 0.0, maximum: float = 1.0) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise RuntimeError(f"环境变量 {name} 必须是数字，实际为 {raw!r}") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(f"环境变量 {name}={value} 超出允许范围 [{minimum}, {maximum}]")
    return value


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    coarse_duration_ms: int
    fine_duration_ms: int
    coarse_confidence_threshold: float
    early_start_default: bool
    max_records: int

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            host=os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=_env_int("PORT", 8000, minimum=1, maximum=65535),
            coarse_duration_ms=_env_int("COARSE_DURATION_MS", 80),
            fine_duration_ms=_env_int("FINE_DURATION_MS", 600),
            coarse_confidence_threshold=_env_float(
                "COARSE_CONFIDENCE_THRESHOLD", 0.75, minimum=0.5, maximum=0.999
            ),
            early_start_default=_env_bool("EARLY_START_DEFAULT", False),
            max_records=_env_int("MAX_RECORDS", 2000, minimum=10, maximum=100_000),
        )

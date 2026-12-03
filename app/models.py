"""两个自带的本地模型样例。

它们都是**按特征分类**的确定性本地模型（纯 Python 规则/线性评分，无网络、
无外部模型文件），用来模拟分拣线上的两档检测：

- :class:`CoarseScreenModel` 粗筛：快、轻，输出标签与置信度；置信度是否达标
  由网关的阈值决定（达标直接采用粗筛结论）。
- :class:`FineInspectionModel` 精检：更细的特征归一化 + 交互项，耗时通常更长；
  粗筛未达标时才采用它的结论。

``duration_ms`` 模拟本地推理耗时（在 ``predict`` 内阻塞 sleep），可通过环境
变量或 ``PUT /api/models/{name}/duration`` 运行时调整。调用方会把
``predict`` 放到工作线程中执行，因此事件循环不会被阻塞；精检的“唯一执行位”
由引擎层的单 worker 保证，而不是模型自身。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

LABEL_PASS = "pass"        # 放行
LABEL_REJECT = "reject"    # 剔除

LABEL_CN = {LABEL_PASS: "放行", LABEL_REJECT: "剔除"}


@dataclass(frozen=True)
class Features:
    """工件的两个检测特征。

    - scratch_length_mm: 划痕长度（毫米，>=0）
    - brightness_diff:    亮度差（灰度对比度，0..255）
    """

    scratch_length_mm: float
    brightness_diff: float


@dataclass
class ModelResult:
    label: str
    confidence: float
    detail: dict[str, Any]
    duration_ms_configured: int
    inference_ms: float
    evaluated_at: float


def _clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


class ModelSample:
    """本地模型样例基类：持有可调耗时并负责计时。"""

    name = "base-model"
    display_name_cn = "基础模型样例"
    version = "0.1.0"
    description = ""
    input_features = ("scratch_length_mm", "brightness_diff")
    labels = (LABEL_PASS, LABEL_REJECT)

    def __init__(self, duration_ms: int = 0) -> None:
        # 运行时可调：配置接口直接修改该属性，下一次 predict 即生效。
        self.duration_ms = int(duration_ms)

    def classify(self, features: Features) -> tuple[str, float, dict[str, Any]]:
        """纯分类逻辑，返回 (标签, 置信度, 可解释明细)。"""
        raise NotImplementedError

    def predict(self, features: Features) -> ModelResult:
        """执行一次推理；``duration_ms`` 用于模拟模型计算耗时。"""
        started = time.perf_counter()
        if self.duration_ms > 0:
            time.sleep(self.duration_ms / 1000.0)
        label, confidence, detail = self.classify(features)
        return ModelResult(
            label=label,
            confidence=round(float(confidence), 6),
            detail=detail,
            duration_ms_configured=self.duration_ms,
            inference_ms=round((time.perf_counter() - started) * 1000.0, 3),
            evaluated_at=time.time(),
        )

    def card(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name_cn": self.display_name_cn,
            "version": self.version,
            "kind": "local-deterministic-rule-sample",
            "description": self.description,
            "input_features": list(self.input_features),
            "labels": list(self.labels),
            "label_meanings_cn": LABEL_CN,
            "duration_ms": self.duration_ms,
            "duration_adjustable": True,
        }


class CoarseScreenModel(ModelSample):
    """粗筛模型：快速特征加权评分。

    两个特征先映射为 0..1 的缺陷分（划痕 >=1.0mm 或亮度差 >=48 视为满分），
    再按 0.65/0.35 加权得到风险分 ``risk``；``risk >= 0.5`` 判剔除。
    置信度 = ``0.5 + |risk-0.5|``：正好在决策边界时只有 0.5（最没把握），
    远离边界时趋近 1.0。网关用 ``coarse_confidence_threshold``（默认 0.75）
    判断“粗筛置信度是否达标”。
    """

    name = "coarse-screen-v1"
    display_name_cn = "粗筛模型（快速特征评分）"
    version = "1.0.0"
    description = (
        "粗筛样例：划痕长度与亮度差归一化为缺陷分后加权求风险，"
        "输出 pass/reject 与置信度；边界附近置信度低，网关据此转精检。"
    )

    def classify(self, features: Features) -> tuple[str, float, dict[str, Any]]:
        scratch_score = _clamp01((features.scratch_length_mm - 0.15) / 0.85)
        brightness_score = _clamp01((features.brightness_diff - 8.0) / 40.0)
        risk = 0.65 * scratch_score + 0.35 * brightness_score
        label = LABEL_REJECT if risk >= 0.5 else LABEL_PASS
        confidence = min(1.0, 0.5 + abs(risk - 0.5))
        detail = {
            "scratch_score": round(scratch_score, 4),
            "brightness_score": round(brightness_score, 4),
            "risk_score": round(risk, 4),
            "decision_boundary": 0.5,
            "rule": "risk = 0.65*scratch_score + 0.35*brightness_score; reject if risk >= 0.5",
        }
        return label, confidence, detail


class FineInspectionModel(ModelSample):
    """精检模型：更细的归一化断点 + 特征交互项的逻辑评分。

    ``logit = 2.2*x_scratch + 1.6*x_bright + 0.8*x_scratch*x_bright - 1.35``，
    经 sigmoid 得到剔除概率，``p_reject >= 0.5`` 判剔除。它对“中等划痕 +
    中等亮度差”的组合比粗筛更敏感（交互项），用于承接粗筛没把握的工件。
    """

    name = "fine-inspect-v1"
    display_name_cn = "精检模型（逻辑评分 + 特征交互）"
    version = "1.0.0"
    description = (
        "精检样例：更细的特征归一化与划痕×亮度交互项，逻辑回归式打分；"
        "单执行位串行调用，默认耗时高于粗筛；粗筛未达标时以本模型结论为准。"
    )

    def classify(self, features: Features) -> tuple[str, float, dict[str, Any]]:
        x_scratch = _clamp01(features.scratch_length_mm / 1.2)
        x_brightness = _clamp01(features.brightness_diff / 60.0)
        logit = 2.2 * x_scratch + 1.6 * x_brightness + 0.8 * x_scratch * x_brightness - 1.35
        p_reject = 1.0 / (1.0 + math.exp(-logit))
        label = LABEL_REJECT if p_reject >= 0.5 else LABEL_PASS
        confidence = max(p_reject, 1.0 - p_reject)
        detail = {
            "x_scratch": round(x_scratch, 4),
            "x_brightness": round(x_brightness, 4),
            "logit": round(logit, 4),
            "p_reject": round(p_reject, 4),
            "rule": "logit = 2.2*x_scratch + 1.6*x_brightness + 0.8*x_scratch*x_brightness - 1.35",
        }
        return label, confidence, detail

    def model_card_dict(self) -> dict[str, Any]:
        return self.card()

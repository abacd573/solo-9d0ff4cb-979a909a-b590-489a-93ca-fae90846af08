"""推理编排引擎：把“粗筛分流 + 唯一精检位 + 共用时限”的业务规则落成状态机。

关键语义（与需求逐条对应）：

1. 每件送检在受理瞬间记录 ``t0``（送检起算），并武装一个时限看门狗；
   排队等待 + 粗筛 + 精检的全部耗时都计入同一个 ``deadline_ms``。
2. 粗筛立即在工作线程中执行；置信度 ``>= threshold`` 时直接终判
   ``destination=pass/reject, decision_source=coarse``。
3. 粗筛未达标才需要精检。精检只有**一个执行位**，由单个 worker 串行消费队列。
4. 精检可以“提前开跑”：``early_start=true`` 时，受理即入一条低优先级
   ``speculative_early`` 任务；粗筛确认未达标后把同一条任务提升为
   ``coarse_failed``（优先级 0）。调度永远先取 ``(priority, seq)`` 最小者，
   因此空出执行位时，已知粗筛未达标的工件优先于结果未知的提前任务。
   精检位只在模型实际返回后释放，随后照常按队列优先级接下一单。
5. **判定顺序以粗筛为准**：即使提前精检先返回，只要粗筛尚未出结果且未到时限，
   送检单保持 ``processing``（精检 ``state=completed``、``awaiting_coarse=true``，
   去向待判），不得越过粗筛直接定去向：
   - 粗筛在时限内返回且置信度达标 -> 采用粗筛，已完成的精检结果仅留档；
   - 粗筛在时限内返回但未达标 -> 复用已完成的精检结果作为终判（不再重复推理）。
6. 时限到达仍无可用结论 -> 终判 ``manual / timeout``（转人工），
   即使精检已经完成而粗筛仍未返回也一样：
   - 仍在队列里的精检任务直接取消；
   - **已经在跑的精检绝不中断**：执行位保持占用，直到模型调用真正返回；
   - 精检晚到的结果只记录在案（``fine.late=true`` / ``result_used=false``），
     不得改写已经做出的转人工（或粗筛）结论；终判后迟到的粗筛结果同样只留档。
7. 所有状态迁移都在同一把 ``asyncio.Lock`` 下完成，看门狗、粗筛回调与精检完成回调
   之间的竞争由锁 + 状态检查串行化，保证“判序不越过粗筛、到点无结论才转人工、
   终判之后迟到结果不改判”。
"""
from __future__ import annotations

import asyncio
import itertools
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from .config import Settings
from .models import CoarseScreenModel, Features, FineInspectionModel, ModelResult

# 队列优先级：数字越小越先被唯一精检位拾取。
PRIORITY_COARSE_FAILED = 0   # 已知粗筛未达标
PRIORITY_SPECULATIVE = 1     # 提前开跑、粗筛结果尚未确认

# 送检单整体状态。
STATUS_PROCESSING = "processing"  # 时限内仍在流转
STATUS_DECIDED = "decided"        # 已有放行/剔除结论
STATUS_MANUAL = "manual"          # 转人工（超时）

# 判定来源。
SOURCE_COARSE = "coarse"
SOURCE_FINE = "fine"
SOURCE_TIMEOUT = "timeout"
SOURCE_ERROR = "error"

DESTINATION_CN = {"pass": "放行", "reject": "剔除", "manual": "转人工"}
SOURCE_CN = {
    SOURCE_COARSE: "粗筛",
    SOURCE_FINE: "精检",
    SOURCE_TIMEOUT: "超时转人工",
    SOURCE_ERROR: "推理异常转人工",
}
STATUS_CN = {
    STATUS_PROCESSING: "处理中",
    STATUS_DECIDED: "已判定",
    STATUS_MANUAL: "转人工",
}

_PRIORITY_NAME = {
    PRIORITY_COARSE_FAILED: "coarse_failed",
    PRIORITY_SPECULATIVE: "speculative_early",
}

_MODEL_ALIASES = {
    "coarse": "coarse-screen-v1",
    "coarse-screen": "coarse-screen-v1",
    "coarse_screen": "coarse-screen-v1",
    "coarse-screen-v1": "coarse-screen-v1",
    "粗筛": "coarse-screen-v1",
    "fine": "fine-inspect-v1",
    "fine-inspect": "fine-inspect-v1",
    "fine_inspect": "fine-inspect-v1",
    "fine-inspect-v1": "fine-inspect-v1",
    "精检": "fine-inspect-v1",
}


def now_iso() -> str:
    """带毫秒的本地时区 ISO 时间字符串（仅用于展示）。"""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def deadline_iso(deadline_ms: int) -> str:
    return datetime.fromtimestamp(
        time.time() + deadline_ms / 1000.0, tz=timezone.utc
    ).astimezone().isoformat(timespec="milliseconds")


def new_submission_id() -> str:
    return "INS-" + datetime.now().strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6].upper()


def new_job_id(seq: int) -> str:
    return f"FJ-{seq:06d}-{uuid.uuid4().hex[:4].upper()}"


@dataclass
class FineJob:
    """精检队列中的一个执行任务（全系统最多一个处于 running）。"""

    job_id: str
    submission_id: str
    seq: int
    priority: int
    enqueued_mono: float
    enqueued_at: str
    status: str = "queued"  # queued | running | done | cancelled
    started_mono: Optional[float] = None
    started_at: Optional[str] = None
    finished_mono: Optional[float] = None
    finished_at: Optional[str] = None


@dataclass
class Submission:
    submission_id: str
    features: Features
    deadline_ms: int
    t0_mono: float
    submitted_at: str
    deadline_mono: float
    deadline_at: str
    early_start: bool
    status: str = STATUS_PROCESSING
    destination: Optional[str] = None
    decision_source: Optional[str] = None
    reason: Optional[str] = None
    decided_at: Optional[str] = None
    coarse: Optional[dict[str, Any]] = None
    fine: dict[str, Any] = field(
        default_factory=lambda: {
            "state": "not_required",  # not_required|queued|running|completed|cancelled|error
            "job_id": None,
            "label": None,
            "confidence": None,
            "detail": None,
            "configured_duration_ms": None,
            "inference_ms": None,
            "queued_at": None,
            "started_at": None,
            "finished_at": None,
            "result_used": False,
            "late": False,
            "superseded_by": None,
            # 提前精检先于粗筛完成时为 True：结果已拿到，但必须等粗筛结果才能定去向。
            "awaiting_coarse": False,
            # 终判已经作出后该精检结果是否已按“仅留档”处理过，避免重复记录事件。
            "archived": False,
        }
    )
    timeline: list[dict[str, Any]] = field(default_factory=list)

    def add_event(self, event: str, **detail: Any) -> None:
        self.timeline.append(
            {
                "t_ms": max(0, int((time.monotonic() - self.t0_mono) * 1000)),
                "at": now_iso(),
                "event": event,
                "detail": detail,
            }
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "submission_id": self.submission_id,
            "status": self.status,
            "status_cn": STATUS_CN[self.status],
            "destination": self.destination,
            "destination_cn": DESTINATION_CN.get(self.destination) if self.destination else None,
            "decision_source": self.decision_source,
            "decision_source_cn": SOURCE_CN.get(self.decision_source)
            if self.decision_source
            else None,
            "reason": self.reason,
            "features": {
                "scratch_length_mm": self.features.scratch_length_mm,
                "brightness_diff": self.features.brightness_diff,
            },
            "deadline_ms": self.deadline_ms,
            "submitted_at": self.submitted_at,
            "deadline_at": self.deadline_at,
            "decided_at": self.decided_at,
            "early_start": self.early_start,
            "coarse": self.coarse,
            "fine": self.fine,
            "timeline": self.timeline,
        }


class InspectionEngine:
    def __init__(
        self,
        coarse_model: CoarseScreenModel,
        fine_model: FineInspectionModel,
        settings: Settings,
    ) -> None:
        self.coarse_model = coarse_model
        self.fine_model = fine_model
        self.settings = settings

        # 运行时可调参数（与模型实例的 duration_ms 保持同步）。
        self.coarse_duration_ms = settings.coarse_duration_ms
        self.fine_duration_ms = settings.fine_duration_ms
        self.coarse_threshold = settings.coarse_confidence_threshold
        self.early_start_default = settings.early_start_default
        self.max_records = settings.max_records

        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._seq = itertools.count(1)

        self.records: dict[str, Submission] = {}
        self._record_order: list[str] = []
        self.jobs: dict[str, FineJob] = {}

        # 唯一精检执行位：指向当前 running 的 FineJob；只有实际推理结束才清空。
        self.slot_job_id: Optional[str] = None

        self._worker_task: Optional[asyncio.Task] = None
        self._tasks: set[asyncio.Task] = set()
        self.started_at = now_iso()

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self._worker_task is None:
            self._worker_task = self._spawn(self._fine_worker(), name="fine-slot-worker-1")

    async def stop(self) -> None:
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except BaseException:  # noqa: BLE001 - 关闭时吞掉取消异常
                pass
            self._worker_task = None
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        self._tasks.clear()

    def _spawn(self, coro: Any, *, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ------------------------------------------------------------------ submit
    async def submit(
        self,
        features: Features,
        deadline_ms: int,
        early_start: Optional[bool],
    ) -> Submission:
        early = self.early_start_default if early_start is None else bool(early_start)
        t0 = time.monotonic()
        sub = Submission(
            submission_id=new_submission_id(),
            features=features,
            deadline_ms=deadline_ms,
            t0_mono=t0,
            submitted_at=now_iso(),
            deadline_mono=t0 + deadline_ms / 1000.0,
            deadline_at=deadline_iso(deadline_ms),
            early_start=early,
        )
        sub.add_event(
            "submitted",
            scratch_length_mm=features.scratch_length_mm,
            brightness_diff=features.brightness_diff,
            deadline_ms=deadline_ms,
            early_start=early,
            t0="accepted",
        )

        async with self._lock:
            self.records[sub.submission_id] = sub
            self._record_order.append(sub.submission_id)
            self._evict_locked()
            if early:
                # 精检提前开跑：先以低优先级预判任务入队，粗筛结果出来后再升级/撤销。
                job = self._add_job_locked(sub, PRIORITY_SPECULATIVE)
                sub.fine.update(
                    state="queued",
                    job_id=job.job_id,
                    queued_at=job.enqueued_at,
                    configured_duration_ms=self.fine_duration_ms,
                )
                sub.add_event(
                    "fine_early_enqueued",
                    job_id=job.job_id,
                    priority=_PRIORITY_NAME[PRIORITY_SPECULATIVE],
                )
            self._wake.set()

        # 粗筛与时限看门狗并行启动；二者都不阻塞受理响应。
        self._spawn(self._run_coarse(sub.submission_id), name=f"coarse-{sub.submission_id}")
        self._spawn(self._deadline_watchdog(sub.submission_id), name=f"deadline-{sub.submission_id}")
        return sub

    # ------------------------------------------------------------------ coarse
    async def _run_coarse(self, sub_id: str) -> None:
        sub = self.records.get(sub_id)
        if sub is None:
            return
        sub.add_event(
            "coarse_started",
            model=self.coarse_model.name,
            configured_duration_ms=self.coarse_model.duration_ms,
        )
        try:
            result: ModelResult = await asyncio.to_thread(self.coarse_model.predict, sub.features)
        except Exception as exc:  # 模型样例本身是纯确定性的，这里仅做兜底
            async with self._lock:
                sub = self.records.get(sub_id)
                if sub is None:
                    return
                sub.coarse = {"model": self.coarse_model.name, "error": repr(exc), "late": False}
                sub.add_event("coarse_error", error=repr(exc))
                if sub.status == STATUS_PROCESSING:
                    sub.status = STATUS_MANUAL
                    sub.destination = "manual"
                    sub.decision_source = SOURCE_ERROR
                    sub.reason = "coarse_inference_error"
                    sub.decided_at = now_iso()
                    if sub.fine.get("state") == "completed":
                        # 精检先完成、正待粗筛定夺：粗筛异常转人工后，精检结果仅留档。
                        self._archive_fine_result_locked(sub, superseded_by=SOURCE_ERROR)
                self._cancel_queued_jobs_locked(sub_id, reason="coarse_error")
            return

        async with self._lock:
            sub = self.records.get(sub_id)
            if sub is None:
                return
            threshold = self.coarse_threshold
            accepted = result.confidence >= threshold
            sub.coarse = {
                "model": self.coarse_model.name,
                "version": self.coarse_model.version,
                "label": result.label,
                "label_cn": DESTINATION_CN[result.label],
                "confidence": result.confidence,
                "threshold": threshold,
                "accepted": accepted,
                "detail": result.detail,
                "configured_duration_ms": result.duration_ms_configured,
                "inference_ms": result.inference_ms,
                "finished_at": now_iso(),
            }
            sub.add_event(
                "coarse_finished",
                label=result.label,
                confidence=result.confidence,
                threshold=threshold,
                accepted=accepted,
                inference_ms=result.inference_ms,
            )

            if sub.status != STATUS_PROCESSING:
                # 时限已到并转人工：粗筛晚到同样不得改判。
                sub.coarse["late"] = True
                sub.add_event(
                    "coarse_result_ignored",
                    final_destination=sub.destination,
                    final_source=sub.decision_source,
                )
                self._cancel_queued_jobs_locked(sub_id, reason="submission_already_terminal")
                return

            if accepted:
                # 粗筛置信度达标 -> 直接采用粗筛，不走精检。
                sub.status = STATUS_DECIDED
                sub.destination = result.label
                sub.decision_source = SOURCE_COARSE
                sub.reason = "coarse_confidence_threshold_met"
                sub.decided_at = now_iso()
                sub.add_event("verdict", destination=result.label, source=SOURCE_COARSE)

                job = self._latest_job_for_submission_locked(sub_id)
                if job is not None and job.status == "queued":
                    # 提前入队但还没上执行位：精检不再需要，直接撤销。
                    job.status = "cancelled"
                    sub.fine["state"] = "cancelled"
                    sub.fine["job_id"] = job.job_id
                    sub.fine["superseded_by"] = SOURCE_COARSE
                    sub.add_event(
                        "fine_cancelled_queued",
                        job_id=job.job_id,
                        reason="coarse_high_confidence",
                    )
                elif job is not None and job.status == "running":
                    # 已经在跑的提前精检不能打断：等它自然结束，结果仅留档。
                    sub.fine["superseded_by"] = SOURCE_COARSE
                    sub.add_event(
                        "fine_running_continues_after_coarse_verdict",
                        job_id=job.job_id,
                    )
                elif sub.fine.get("state") == "completed":
                    # 提前精检已经先出结果、按规则一直待判：粗筛达标即按粗筛定案，
                    # 已完成的精检结果仅留档，不参与去向。
                    self._archive_fine_result_locked(sub, superseded_by=SOURCE_COARSE)
                return

            # 粗筛未达标 -> 采用精检。
            job = self._latest_job_for_submission_locked(sub_id)
            if sub.fine.get("state") == "completed":
                # 提前精检在粗筛返回前就已完成（或已上执行位跑完）：直接复用结果定案。
                if job is not None and job.status == "queued":
                    # 若还有排队的同名任务（正常工作流不会出现），撤销以免重复推理。
                    job.status = "cancelled"
                    sub.add_event("fine_queued_job_cancelled_after_completed", job_id=job.job_id)
                self._decide_with_fine_locked(sub)
                return
            if job is None:
                job = self._add_job_locked(sub, PRIORITY_COARSE_FAILED)
                sub.fine.update(
                    state="queued",
                    job_id=job.job_id,
                    queued_at=job.enqueued_at,
                    configured_duration_ms=self.fine_duration_ms,
                )
                sub.add_event(
                    "fine_enqueued",
                    job_id=job.job_id,
                    priority=_PRIORITY_NAME[PRIORITY_COARSE_FAILED],
                )
            else:
                if job.priority != PRIORITY_COARSE_FAILED:
                    old = _PRIORITY_NAME[job.priority]
                    job.priority = PRIORITY_COARSE_FAILED
                    sub.add_event(
                        "fine_priority_upgraded",
                        job_id=job.job_id,
                        from_priority=old,
                        to_priority=_PRIORITY_NAME[PRIORITY_COARSE_FAILED],
                    )
                if job.status == "queued":
                    sub.fine["state"] = "queued"
            self._wake.set()

    def _decide_with_fine_locked(self, sub: Submission) -> None:
        """粗筛未达标、精检结果已可用时复用该结果作出终判（不再重复推理）。"""
        label = sub.fine.get("label")
        confidence = sub.fine.get("confidence")
        sub.fine["awaiting_coarse"] = False
        sub.fine["archived"] = False
        sub.status = STATUS_DECIDED
        sub.destination = label
        sub.decision_source = SOURCE_FINE
        sub.reason = "coarse_below_confidence_threshold_fine_verdict"
        sub.decided_at = now_iso()
        sub.fine["result_used"] = True
        sub.add_event(
            "fine_result_reused_after_coarse_failed",
            destination=label,
            source=SOURCE_FINE,
            confidence=confidence,
        )
        sub.add_event("verdict", destination=label, source=SOURCE_FINE, confidence=confidence)

    # ------------------------------------------------------------------ deadline
    async def _deadline_watchdog(self, sub_id: str) -> None:
        sub = self.records.get(sub_id)
        if sub is None:
            return
        delay = sub.deadline_mono - time.monotonic()
        if delay > 0:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
        async with self._lock:
            sub = self.records.get(sub_id)
            if sub is None or sub.status != STATUS_PROCESSING:
                # 已在时限内拿到结论（粗筛或精检），看门狗无事可做。
                return
            # 到点仍无可用结论 -> 转人工；判定来源记为 timeout。
            sub.status = STATUS_MANUAL
            sub.destination = "manual"
            sub.decision_source = SOURCE_TIMEOUT
            sub.reason = "deadline_reached_without_usable_conclusion"
            sub.decided_at = now_iso()
            sub.add_event(
                "deadline_reached_escalate_manual",
                deadline_ms=sub.deadline_ms,
                coarse_state=(sub.coarse or {}).get("label") if sub.coarse else None,
                fine_state=sub.fine.get("state"),
                slot_occupied=self.slot_job_id is not None,
            )

            job = self._latest_job_for_submission_locked(sub_id)
            if job is not None and job.status == "queued":
                # 还在排队、从未占用执行位：取消即可，不必再跑。
                job.status = "cancelled"
                sub.fine["state"] = "cancelled"
                sub.fine["job_id"] = job.job_id
                sub.fine["superseded_by"] = SOURCE_TIMEOUT
                sub.add_event(
                    "fine_cancelled_while_queued_at_timeout",
                    job_id=job.job_id,
                )
            elif job is not None and job.status == "running":
                # 关键语义：在跑的精检必须等实际结束才腾位；迟到结果不得改判。
                sub.fine["superseded_by"] = SOURCE_TIMEOUT
                sub.add_event(
                    "fine_still_running_waits_for_actual_finish",
                    job_id=job.job_id,
                    note="slot remains occupied until inference returns; late result discarded",
                )
            elif sub.fine.get("state") == "completed":
                # 精检先出结果、粗筛到点仍未返回：即使精检已完成也转人工，结果仅留档。
                self._archive_fine_result_locked(sub, superseded_by=SOURCE_TIMEOUT)

    # ------------------------------------------------------------------ fine worker
    async def _fine_worker(self) -> None:
        """唯一精检执行位的消费者：一次只跑一个 FineJob。"""
        while True:
            async with self._lock:
                job = self._pop_next_locked()
            if job is None:
                # 队列为空：等待入队信号。每次醒来都会重新加锁检查队列，不会丢任务。
                await self._wake.wait()
                self._wake.clear()
                continue
            await self._execute_fine_job(job)

    def _pop_next_locked(self) -> Optional[FineJob]:
        candidates = [job for job in self.jobs.values() if job.status == "queued"]
        if not candidates:
            return None
        # 空出执行位时：已知粗筛未达标（priority=0）优先；同优先级按入队序号 FIFO。
        job = min(candidates, key=lambda j: (j.priority, j.seq))
        job.status = "running"
        job.started_mono = time.monotonic()
        job.started_at = now_iso()
        self.slot_job_id = job.job_id  # 执行位被占用，直到 _execute_fine_job 结束才清空

        sub = self.records.get(job.submission_id)
        if sub is not None:
            sub.fine.update(
                state="running",
                job_id=job.job_id,
                started_at=job.started_at,
                configured_duration_ms=self.fine_model.duration_ms,
            )
            sub.add_event(
                "fine_started",
                job_id=job.job_id,
                priority=_PRIORITY_NAME[job.priority],
                configured_duration_ms=self.fine_model.duration_ms,
            )
        return job

    async def _execute_fine_job(self, job: FineJob) -> None:
        sub = self.records.get(job.submission_id)
        features = sub.features if sub is not None else Features(0.0, 0.0)
        try:
            result: ModelResult = await asyncio.to_thread(self.fine_model.predict, features)
            error: Optional[str] = None
        except Exception as exc:  # noqa: BLE001 - 兜底，保证执行位一定释放
            result = None
            error = repr(exc)

        finished_mono = time.monotonic()
        async with self._lock:
            job.finished_mono = finished_mono
            job.finished_at = now_iso()
            job.status = "done" if result is not None else "cancelled"
            # 只有精检推理“实际结束”（含 sleep 模拟耗时）后才释放唯一执行位。
            if self.slot_job_id == job.job_id:
                self.slot_job_id = None

            sub = self.records.get(job.submission_id)
            if sub is None:
                return

            sub.fine.update(
                state="completed" if result is not None else "error",
                finished_at=job.finished_at,
                label=result.label if result is not None else None,
                confidence=result.confidence if result is not None else None,
                detail=result.detail if result is not None else {"error": error},
                configured_duration_ms=result.duration_ms_configured
                if result is not None
                else None,
                inference_ms=result.inference_ms if result is not None else None,
            )
            sub.add_event(
                "fine_finished",
                job_id=job.job_id,
                label=result.label if result is not None else None,
                confidence=result.confidence if result is not None else None,
                inference_ms=result.inference_ms if result is not None else None,
            )

            if result is None:
                if sub.status == STATUS_PROCESSING:
                    sub.status = STATUS_MANUAL
                    sub.destination = "manual"
                    sub.decision_source = SOURCE_ERROR
                    sub.reason = "fine_inference_error"
                    sub.decided_at = now_iso()
                    sub.add_event("verdict", destination="manual", source=SOURCE_ERROR)
                return

            if sub.status == STATUS_PROCESSING and sub.coarse is None:
                # 关键语义：精检先于粗筛出结果时不得越过粗筛定去向。
                # 先记下结果，送检单保持“处理中”，等粗筛返回再按规则定夺：
                # 粗筛达标 -> 用粗筛；不达标 -> 复用本结果；到点仍无粗筛 -> 转人工。
                sub.fine["awaiting_coarse"] = True
                sub.add_event(
                    "fine_completed_awaiting_coarse",
                    job_id=job.job_id,
                    label=result.label,
                    confidence=result.confidence,
                    note="verdict deferred until coarse returns or deadline reached",
                )
                return

            if sub.status == STATUS_PROCESSING:
                # 正常路径：粗筛未达标（已被粗筛回调复用则会提前定案）-> 精检结论兜底。
                sub.status = STATUS_DECIDED
                sub.destination = result.label
                sub.decision_source = SOURCE_FINE
                sub.reason = "coarse_below_confidence_threshold_fine_verdict"
                sub.decided_at = now_iso()
                sub.fine["result_used"] = True
                sub.add_event(
                    "verdict",
                    destination=result.label,
                    source=SOURCE_FINE,
                    confidence=result.confidence,
                )
            else:
                # 终态已由超时（或粗筛高置信）确定：迟到/被取代的精检结果一律不改判。
                self._archive_fine_result_locked(sub, late_result=result)

    # ------------------------------------------------------------------ helpers
    def _archive_fine_result_locked(
        self, sub: Submission, *, superseded_by: Optional[str] = None, late_result: Any = None
    ) -> None:
        """把已完成但与终判无关的精检结果仅留档（不改写去向/来源/decided_at）。

        - ``superseded_by`` 显式传入：提前精检先出结果、粗筛随后达标时，记为该来源取代。
        - ``late_result`` 传入：精检在终判之后才返回，按迟到结果留档。
        """
        if sub.fine.get("archived"):
            return
        sub.fine["archived"] = True
        sub.fine["result_used"] = False
        sub.fine["awaiting_coarse"] = False
        if superseded_by is not None:
            sub.fine["superseded_by"] = superseded_by
        if late_result is not None:
            if sub.decision_source == SOURCE_TIMEOUT:
                sub.fine["late"] = True
                sub.add_event(
                    "late_fine_result_discarded",
                    late_label=late_result.label,
                    late_confidence=late_result.confidence,
                    final_destination=sub.destination,
                    final_source=sub.decision_source,
                )
            else:
                sub.add_event(
                    "superseded_fine_result_discarded",
                    late_label=late_result.label,
                    final_destination=sub.destination,
                    final_source=sub.decision_source,
                )
        else:
            sub.add_event(
                "fine_result_archived_not_used",
                label=sub.fine.get("label"),
                confidence=sub.fine.get("confidence"),
                final_destination=sub.destination,
                final_source=sub.decision_source,
                superseded_by=superseded_by,
            )

    def _add_job_locked(self, sub: Submission, priority: int) -> FineJob:
        seq = next(self._seq)
        job = FineJob(
            job_id=new_job_id(seq),
            submission_id=sub.submission_id,
            seq=seq,
            priority=priority,
            enqueued_mono=time.monotonic(),
            enqueued_at=now_iso(),
        )
        self.jobs[job.job_id] = job
        return job

    def _latest_job_for_submission_locked(self, sub_id: str) -> Optional[FineJob]:
        matches = [job for job in self.jobs.values() if job.submission_id == sub_id]
        if not matches:
            return None
        return max(matches, key=lambda j: j.seq)

    def _cancel_queued_jobs_locked(self, sub_id: str, *, reason: str) -> None:
        for job in self.jobs.values():
            if job.submission_id == sub_id and job.status == "queued":
                job.status = "cancelled"

    def _evict_locked(self) -> None:
        if len(self._record_order) <= self.max_records:
            return
        excess = len(self._record_order) - self.max_records
        for sid in list(self._record_order)[:excess]:
            sub = self.records.get(sid)
            if sub is not None and sub.status == STATUS_PROCESSING:
                continue  # 活动记录不淘汰，容量仅作软上限
            self.records.pop(sid, None)
            if sid in self._record_order:
                self._record_order.remove(sid)
            for jid in [j.job_id for j in self.jobs.values() if j.submission_id == sid]:
                self.jobs.pop(jid, None)

    # ------------------------------------------------------------------ queries
    async def record_dict(self, submission_id: str) -> Optional[dict[str, Any]]:
        async with self._lock:
            sub = self.records.get(submission_id)
            return sub.to_dict() if sub is not None else None

    async def list_records(
        self, *, limit: int = 50, destination: Optional[str] = None
    ) -> list[dict[str, Any]]:
        async with self._lock:
            ids = list(reversed(self._record_order))
            items: list[dict[str, Any]] = []
            for sid in ids:
                sub = self.records.get(sid)
                if sub is None:
                    continue
                if destination is not None and sub.destination != destination:
                    continue
                items.append(sub.to_dict())
                if len(items) >= limit:
                    break
            return items

    async def slot_snapshot(self) -> dict[str, Any]:
        async with self._lock:
            now_mono = time.monotonic()
            current = self.jobs.get(self.slot_job_id) if self.slot_job_id else None
            queued = sorted(
                (job for job in self.jobs.values() if job.status == "queued"),
                key=lambda j: (j.priority, j.seq),
            )
            return {
                "slot_id": "fine-slot-1",
                "slot_name_cn": "精检执行位（全局唯一）",
                "capacity": 1,
                "worker": "fine-worker-1",
                "occupied": current is not None,
                "occupant": self._job_view_locked(current, now_mono) if current else None,
                "queue_length": len(queued),
                "queue": [self._job_view_locked(job, now_mono) for job in queued],
                "updated_at": now_iso(),
            }

    def _job_view_locked(self, job: FineJob, now_mono: float) -> dict[str, Any]:
        sub = self.records.get(job.submission_id)
        view: dict[str, Any] = {
            "job_id": job.job_id,
            "submission_id": job.submission_id,
            "priority": _PRIORITY_NAME[job.priority],
            "priority_rank": job.priority,
            "status": job.status,
            "enqueue_seq": job.seq,
            "enqueued_at": job.enqueued_at,
            "enqueued_elapsed_ms": int((now_mono - job.enqueued_mono) * 1000),
            "started_at": job.started_at,
            "started_elapsed_ms": int((now_mono - job.started_mono) * 1000)
            if job.started_mono is not None
            else None,
            "finished_at": job.finished_at,
        }
        if sub is not None:
            view["features"] = {
                "scratch_length_mm": sub.features.scratch_length_mm,
                "brightness_diff": sub.features.brightness_diff,
            }
            view["deadline_ms"] = sub.deadline_ms
            view["deadline_at"] = sub.deadline_at
            view["submission_status"] = sub.status
            view["destination"] = sub.destination
            view["decision_source"] = sub.decision_source
            view["configured_duration_ms"] = sub.fine.get("configured_duration_ms")
        return view

    async def stats(self) -> dict[str, Any]:
        async with self._lock:
            status_counts = {STATUS_PROCESSING: 0, STATUS_DECIDED: 0, STATUS_MANUAL: 0}
            destination_counts = {"pass": 0, "reject": 0, "manual": 0, None: 0}
            source_counts = {SOURCE_COARSE: 0, SOURCE_FINE: 0, SOURCE_TIMEOUT: 0, SOURCE_ERROR: 0, None: 0}
            for sub in self.records.values():
                status_counts[sub.status] = status_counts.get(sub.status, 0) + 1
                destination_counts[sub.destination] = destination_counts.get(sub.destination, 0) + 1
                source_counts[sub.decision_source] = source_counts.get(sub.decision_source, 0) + 1
            queue_length = sum(1 for j in self.jobs.values() if j.status == "queued")
            return {
                "total_submissions": len(self.records),
                "status_counts": status_counts,
                "destination_counts": {k: v for k, v in destination_counts.items() if k is not None},
                "decision_source_counts": {k: v for k, v in source_counts.items() if k is not None},
                "fine_slot_occupied": self.slot_job_id is not None,
                "fine_queue_length": queue_length,
                "started_at": self.started_at,
            }

    # ------------------------------------------------------------------ config
    def config_snapshot(self) -> dict[str, Any]:
        return {
            "coarse_duration_ms": self.coarse_duration_ms,
            "fine_duration_ms": self.fine_duration_ms,
            "coarse_confidence_threshold": self.coarse_threshold,
            "early_start_default": self.early_start_default,
            "max_records": self.max_records,
            "models": [self.coarse_model.card(), self.fine_model.card()],
        }

    async def update_config(
        self,
        *,
        coarse_duration_ms: Optional[int] = None,
        fine_duration_ms: Optional[int] = None,
        coarse_confidence_threshold: Optional[float] = None,
        early_start_default: Optional[bool] = None,
    ) -> dict[str, Any]:
        async with self._lock:
            if coarse_duration_ms is not None:
                self.coarse_duration_ms = coarse_duration_ms
                self.coarse_model.duration_ms = coarse_duration_ms
            if fine_duration_ms is not None:
                self.fine_duration_ms = fine_duration_ms
                self.fine_model.duration_ms = fine_duration_ms
            if coarse_confidence_threshold is not None:
                self.coarse_threshold = coarse_confidence_threshold
            if early_start_default is not None:
                self.early_start_default = early_start_default
        return self.config_snapshot()

    def set_model_duration(self, model_name: str, duration_ms: int) -> Any:
        canonical = _MODEL_ALIASES.get(model_name.strip().lower())
        if canonical is None:
            raise KeyError(model_name)
        if canonical == self.coarse_model.name:
            self.coarse_model.duration_ms = duration_ms
            self.coarse_duration_ms = duration_ms
            return self.coarse_model
        self.fine_model.duration_ms = duration_ms
        self.fine_duration_ms = duration_ms
        return self.fine_model

    def is_slot_occupied(self) -> bool:
        return self.slot_job_id is not None

"""pytest 集成测试：通过 FastAPI TestClient 走完整 ASGI 链路。

运行：
    /workspace/.venv/bin/python -m pytest -q
或在装有依赖的环境中：
    pytest -q
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

import pytest
from fastapi.testclient import TestClient

from app.main import app

AMBIGUOUS = {"scratch_length_mm": 0.5, "brightness_diff": 25.0}
CLEAR_PASS = {"scratch_length_mm": 0.05, "brightness_diff": 5.0}
CLEAR_REJECT = {"scratch_length_mm": 1.2, "brightness_diff": 60.0}


def wait_for(
    predicate: Callable[[], Optional[Any]],
    timeout: float = 5.0,
    interval: float = 0.02,
    message: str = "condition not met",
) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"{message}; last={last!r}")


def record(client: TestClient, sid: str) -> dict[str, Any]:
    resp = client.get(f"/api/inspections/{sid}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def wait_terminal(client: TestClient, sid: str, timeout: float = 5.0) -> dict[str, Any]:
    return wait_for(
        lambda: (lambda r: r if r.get("status") in ("decided", "manual") else None)(record(client, sid)),
        timeout=timeout,
        message=f"record {sid} terminal",
    )


@pytest.fixture
def client() -> Any:
    # 进入上下文才触发 lifespan：启动精检 worker 与引擎；退出时取消任务。
    with TestClient(app) as test_client:
        yield test_client


def test_health_docs_and_two_models(client: TestClient) -> None:
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    docs = client.get("/docs")
    assert docs.status_code == 200
    assert b"swagger" in docs.content.lower()

    models = client.get("/api/models").json()["models"]
    names = {m["name"] for m in models}
    assert {"coarse-screen-v1", "fine-inspect-v1"} <= names
    for model in models:
        assert model["duration_adjustable"] is True


def test_unknown_submission_404(client: TestClient) -> None:
    assert client.get("/api/inspections/INS-NOPE").status_code == 404


def test_coarse_high_confidence_routes_pass_and_reject(client: TestClient) -> None:
    client.put(
        "/api/config",
        json={"coarse_duration_ms": 5, "fine_duration_ms": 30, "coarse_confidence_threshold": 0.75},
    )

    resp = client.post("/api/inspections", json={**CLEAR_PASS, "deadline_ms": 5000})
    assert resp.status_code == 201, resp.text
    sid_pass = resp.json()["submission_id"]
    rec = wait_terminal(client, sid_pass)
    assert rec["destination"] == "pass"
    assert rec["decision_source"] == "coarse"
    assert rec["coarse"]["accepted"] is True
    assert rec["coarse"]["confidence"] >= 0.75
    assert rec["fine"]["state"] == "not_required"

    resp = client.post("/api/inspections", json={**CLEAR_REJECT, "deadline_ms": 5000})
    sid_rej = resp.json()["submission_id"]
    rec = wait_terminal(client, sid_rej)
    assert rec["destination"] == "reject"
    assert rec["decision_source"] == "coarse"
    assert rec["coarse"]["accepted"] is True


def test_coarse_below_threshold_uses_fine(client: TestClient) -> None:
    client.put(
        "/api/config",
        json={"coarse_duration_ms": 5, "fine_duration_ms": 60, "coarse_confidence_threshold": 0.75},
    )
    resp = client.post("/api/inspections", json={**AMBIGUOUS, "deadline_ms": 5000})
    sid = resp.json()["submission_id"]
    rec = wait_terminal(client, sid)
    assert rec["coarse"]["accepted"] is False
    assert rec["coarse"]["confidence"] < 0.75
    assert rec["decision_source"] == "fine"
    assert rec["destination"] in ("pass", "reject")
    assert rec["fine"]["state"] == "completed"
    assert rec["fine"]["result_used"] is True
    assert rec["fine"]["inference_ms"] >= 50


def test_deadline_timeout_escalates_but_running_fine_keeps_slot(client: TestClient) -> None:
    client.put(
        "/api/config",
        json={"coarse_duration_ms": 10, "fine_duration_ms": 500, "coarse_confidence_threshold": 0.75},
    )
    sid = client.post(
        "/api/inspections", json={**AMBIGUOUS, "deadline_ms": 150}
    ).json()["submission_id"]

    # 到点转人工（约 150ms）。
    rec = wait_for(
        lambda: (lambda r: r if r["status"] == "manual" else None)(record(client, sid)),
        timeout=3.0,
        message="timeout manual",
    )
    assert rec["destination"] == "manual"
    assert rec["decision_source"] == "timeout"
    decided_at = rec["decided_at"]
    events = {e["event"] for e in rec["timeline"]}
    assert "deadline_reached_escalate_manual" in events
    assert "fine_still_running_waits_for_actual_finish" in events

    # 转人工瞬间，唯一精检位仍被该工件占用，精检仍在 running。
    slot = client.get("/api/fine-slot").json()
    assert slot["occupied"] is True
    assert slot["occupant"]["submission_id"] == sid
    assert record(client, sid)["fine"]["state"] == "running"

    # 等精检实际跑完（约 500ms）执行位才释放。
    wait_for(
        lambda: (lambda s: s if s["occupied"] is False else None)(client.get("/api/fine-slot").json()),
        timeout=3.0,
        message="slot released",
    )

    late = record(client, sid)
    assert late["status"] == "manual"
    assert late["destination"] == "manual"
    assert late["decision_source"] == "timeout"
    assert late["decided_at"] == decided_at  # 结论时间不被迟到结果更新
    assert late["fine"]["state"] == "completed"
    assert late["fine"]["result_used"] is False
    assert late["fine"]["late"] is True
    assert late["fine"]["inference_ms"] >= 450
    assert "late_fine_result_discarded" in {e["event"] for e in late["timeline"]}


def test_priority_known_coarse_failed_beats_speculative_early(client: TestClient) -> None:
    client.put(
        "/api/config",
        json={"coarse_duration_ms": 80, "fine_duration_ms": 400, "coarse_confidence_threshold": 0.75},
    )

    # A：首个未达标件，精检立即占住唯一执行位 400ms。
    sid_a = client.post(
        "/api/inspections", json={**AMBIGUOUS, "deadline_ms": 30000, "early_start": False}
    ).json()["submission_id"]
    wait_for(
        lambda: (lambda s: s if (s.get("occupant") or {}).get("submission_id") == sid_a else None)(
            client.get("/api/fine-slot").json()
        ),
        timeout=3.0,
        message="A occupies slot",
    )
    time.sleep(0.1)

    # K：粗筛 80ms 后确认未达标，以 P0 排队。
    sid_k = client.post(
        "/api/inspections", json={**AMBIGUOUS, "deadline_ms": 30000, "early_start": False}
    ).json()["submission_id"]
    wait_for(
        lambda: (lambda r: r if r["fine"].get("state") == "queued" else None)(record(client, sid_k)),
        timeout=3.0,
        message="K queued",
    )
    time.sleep(0.03)

    # 调大粗筛耗时（只影响之后的粗筛），E 提前开跑：P1 入队，粗筛身份未知。
    client.put("/api/config", json={"coarse_duration_ms": 2000})
    sid_e = client.post(
        "/api/inspections", json={**AMBIGUOUS, "deadline_ms": 30000, "early_start": True}
    ).json()["submission_id"]
    wait_for(
        lambda: (lambda s: s if any(q["submission_id"] == sid_e for q in s.get("queue", [])) else None)(
            client.get("/api/fine-slot").json()
        ),
        timeout=2.0,
        message="E queued",
    )

    # A 结束后，执行位必须给 P0 的 K，而不是 P1 的 E。
    slot = wait_for(
        lambda: (lambda s: s if (s.get("occupant") or {}).get("submission_id") == sid_k else None)(
            client.get("/api/fine-slot").json()
        ),
        timeout=5.0,
        message="K picked",
    )
    assert slot["occupant"]["priority_rank"] == 0
    e_queue = next(q for q in slot["queue"] if q["submission_id"] == sid_e)
    assert e_queue["priority_rank"] == 1
    e_rec = record(client, sid_e)
    assert e_rec["coarse"] is None or e_rec["coarse"].get("label") is None

    # 队列最终排空，三件都正常终判。
    for sid in (sid_a, sid_k, sid_e):
        rec = wait_terminal(client, sid, timeout=10.0)
        assert rec["destination"] in ("pass", "reject", "manual")

    final_slot = client.get("/api/fine-slot").json()
    assert final_slot["occupied"] is False
    assert final_slot["queue_length"] == 0


def test_early_start_high_confidence_coarse_decides_but_running_fine_finishes(client: TestClient) -> None:
    # 粗筛 150ms、精检 400ms：提前入队的精检必然先上执行位并在跑，
    # 随后粗筛高置信达标 -> 粗筛结论为准；在跑精检不打断，结束后仅留档。
    client.put(
        "/api/config",
        json={"coarse_duration_ms": 150, "fine_duration_ms": 400, "coarse_confidence_threshold": 0.75},
    )
    sid = client.post(
        "/api/inspections", json={**CLEAR_PASS, "deadline_ms": 5000, "early_start": True}
    ).json()["submission_id"]

    rec = wait_terminal(client, sid, timeout=4.0)
    assert rec["destination"] == "pass"
    assert rec["decision_source"] == "coarse"

    # 粗筛终判时提前精检可能仍在跑；等执行位释放后检查留档结果。
    wait_for(
        lambda: (lambda s: s if s["occupied"] is False else None)(client.get("/api/fine-slot").json()),
        timeout=3.0,
        message="speculative fine slot release",
    )
    final = record(client, sid)
    assert final["fine"]["state"] == "completed"
    assert final["fine"]["result_used"] is False
    assert final["fine"]["superseded_by"] == "coarse"
    assert final["destination"] == "pass"  # 精检晚到/被取代不改判


def test_early_fine_first_waits_for_coarse_then_reuses_fine_when_coarse_fails(client: TestClient) -> None:
    """精检先出结果、粗筛未回：不得直接定去向；粗筛未达标后复用已完成的精检。"""
    client.put(
        "/api/config",
        json={"coarse_duration_ms": 300, "fine_duration_ms": 40, "coarse_confidence_threshold": 0.75},
    )
    sid = client.post(
        "/api/inspections", json={**AMBIGUOUS, "deadline_ms": 5000, "early_start": True}
    ).json()["submission_id"]

    # 精检（40ms）先完成：此时粗筛（300ms）还没返回，单据必须仍为处理中。
    rec = wait_for(
        lambda: (lambda r: r if r["fine"]["state"] == "completed" else None)(record(client, sid)),
        timeout=3.0,
        message="fine completed first",
    )
    assert rec["status"] == "processing"
    assert rec["destination"] is None and rec["decision_source"] is None
    assert rec["coarse"] is None
    assert rec["fine"]["awaiting_coarse"] is True
    assert rec["fine"]["result_used"] is False
    assert rec["fine"]["label"] in ("pass", "reject")
    assert "fine_completed_awaiting_coarse" in {e["event"] for e in rec["timeline"]}
    # 精检实际返回后执行位已释放（未因“待判”被错误占用）。
    assert client.get("/api/fine-slot").json()["occupied"] is False

    # 粗筛随后返回且未达标 -> 复用这份已完成的精检结果定案，不再重复推理。
    rec = wait_terminal(client, sid, timeout=3.0)
    assert rec["status"] == "decided"
    assert rec["decision_source"] == "fine"
    assert rec["destination"] == rec["fine"]["label"]
    assert rec["coarse"]["accepted"] is False
    assert rec["fine"]["result_used"] is True
    assert rec["fine"]["awaiting_coarse"] is False
    times = {e["event"]: e["t_ms"] for e in rec["timeline"]}
    assert times["fine_started"] < times["coarse_finished"]
    events = {e["event"] for e in rec["timeline"]}
    assert "fine_result_reused_after_coarse_failed" in events
    assert "fine_finished" in events  # 只跑了一次，没有二次推理


def test_early_fine_first_coarse_high_confidence_wins_and_fine_archived(client: TestClient) -> None:
    """精检先完成但粗筛随后达标：采用粗筛，已完成的精检结果只留档。"""
    client.put(
        "/api/config",
        json={"coarse_duration_ms": 300, "fine_duration_ms": 40, "coarse_confidence_threshold": 0.75},
    )
    sid = client.post(
        "/api/inspections", json={**CLEAR_PASS, "deadline_ms": 5000, "early_start": True}
    ).json()["submission_id"]

    rec = wait_for(
        lambda: (lambda r: r if r["fine"]["state"] == "completed" else None)(record(client, sid)),
        timeout=3.0,
        message="fine completed first",
    )
    assert rec["status"] == "processing"
    assert rec["coarse"] is None
    assert rec["fine"]["awaiting_coarse"] is True

    rec = wait_terminal(client, sid, timeout=3.0)
    assert rec["destination"] == "pass"
    assert rec["decision_source"] == "coarse"
    assert rec["coarse"]["accepted"] is True
    assert rec["fine"]["result_used"] is False
    assert rec["fine"]["awaiting_coarse"] is False
    assert rec["fine"]["superseded_by"] == "coarse"
    events = {e["event"] for e in rec["timeline"]}
    assert "fine_result_archived_not_used" in events
    assert "superseded_fine_result_discarded" not in events


def test_deadline_with_completed_fine_but_missing_coarse_escalates_manual(client: TestClient) -> None:
    """精检已完成但送检到期、粗筛仍未返回：转人工；迟到粗筛结果只留档。"""
    client.put(
        "/api/config",
        json={"coarse_duration_ms": 600, "fine_duration_ms": 40, "coarse_confidence_threshold": 0.75},
    )
    sid = client.post(
        "/api/inspections", json={**AMBIGUOUS, "deadline_ms": 200, "early_start": True}
    ).json()["submission_id"]

    manual = wait_for(
        lambda: (lambda r: r if r["status"] == "manual" else None)(record(client, sid)),
        timeout=3.0,
        message="timeout manual",
    )
    assert manual["destination"] == "manual"
    assert manual["decision_source"] == "timeout"
    assert manual["fine"]["state"] == "completed"
    assert manual["fine"]["result_used"] is False
    assert manual["coarse"] is None  # 粗筛此时仍未返回
    decided_at = manual["decided_at"]
    assert "fine_result_archived_not_used" in {e["event"] for e in manual["timeline"]}

    # 粗筛 600ms 后才返回：不改判，只标记 late 留档。
    late = wait_for(
        lambda: (lambda r: r if r["coarse"] is not None else None)(record(client, sid)),
        timeout=4.0,
        message="late coarse",
    )
    assert late["status"] == "manual"
    assert late["destination"] == "manual"
    assert late["decision_source"] == "timeout"
    assert late["decided_at"] == decided_at
    assert late["coarse"]["late"] is True
    assert "coarse_result_ignored" in {e["event"] for e in late["timeline"]}
    assert late["fine"]["result_used"] is False


def test_fine_slot_releases_and_serves_next_priority_job(client: TestClient) -> None:
    """提前精检先完成（待判）后执行位照常释放，并按优先级接下一条 P0 任务。"""
    client.put(
        "/api/config",
        json={"coarse_duration_ms": 300, "fine_duration_ms": 60, "coarse_confidence_threshold": 0.75},
    )
    sid_e = client.post(
        "/api/inspections", json={**AMBIGUOUS, "deadline_ms": 10000, "early_start": True}
    ).json()["submission_id"]
    wait_for(
        lambda: (lambda r: r if r["fine"]["state"] == "completed" else None)(record(client, sid_e)),
        timeout=3.0,
        message="E fine first",
    )
    wait_for(
        lambda: (lambda s: s if s["occupied"] is False else None)(client.get("/api/fine-slot").json()),
        timeout=3.0,
        message="slot free after E fine",
    )

    sid_k = client.post(
        "/api/inspections", json={**AMBIGUOUS, "deadline_ms": 10000, "early_start": False}
    ).json()["submission_id"]
    # K 粗筛未达标后，执行位立即接下 K 的 P0 任务。
    wait_for(
        lambda: (lambda s: s if (s.get("occupant") or {}).get("submission_id") == sid_k else None)(
            client.get("/api/fine-slot").json()
        ),
        timeout=3.0,
        message="K picked after E",
    )
    e_rec = wait_terminal(client, sid_e, timeout=5.0)
    assert e_rec["decision_source"] == "fine"
    assert e_rec["fine"]["result_used"] is True

    k_rec = wait_terminal(client, sid_k, timeout=5.0)
    assert k_rec["decision_source"] == "fine"
    assert k_rec["fine"]["result_used"] is True
    times_e = {e["event"]: e["t_ms"] for e in e_rec["timeline"]}
    times_k = {e["event"]: e["t_ms"] for e in k_rec["timeline"]}
    assert times_e["fine_finished"] < times_k["fine_started"]


def test_config_and_model_duration_endpoints(client: TestClient) -> None:
    resp = client.put("/api/models/fine/duration", json={"duration_ms": 250})
    assert resp.status_code == 200
    assert resp.json()["model"]["duration_ms"] == 250
    cfg = client.get("/api/config").json()
    assert cfg["fine_duration_ms"] == 250

    resp = client.put("/api/models/nope/duration", json={"duration_ms": 1})
    assert resp.status_code == 404

    resp = client.put("/api/config", json={"coarse_confidence_threshold": 0.9})
    assert resp.status_code == 200
    assert resp.json()["coarse_confidence_threshold"] == 0.9

    bad = client.post("/api/inspections", json={"scratch_length_mm": 0.1, "brightness_diff": 10})
    assert bad.status_code == 422  # 缺少判定时限

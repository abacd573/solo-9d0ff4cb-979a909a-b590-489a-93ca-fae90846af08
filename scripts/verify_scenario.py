#!/usr/bin/env python3
"""端到端实测脚本（仅用 Python 标准库，可在宿主机或 Compose verify 容器里运行）。

覆盖需求中的三条主链路：
  1. 粗筛分流：高置信 -> coarse 结论（放行/剔除）；低置信 -> fine 结论。
  2. 超时占位：精检耗时 > 判定时限时，到点转人工；精检继续占用唯一执行位直到
     实际结束；晚到结果标记为 discarded/late，送检单仍为 manual/timeout。
  3. 优先级：执行位被长精检占用时，已知粗筛未达标的 P0 任务优先于
     已提前入队但粗筛尚未确认的 P1 预判任务。

用法：
  python3 scripts/verify_scenario.py --base-url http://127.0.0.1:8000
  docker compose --profile verify run --rm verify   # 容器内运行

退出码：全部断言通过为 0，否则为 1。
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Callable, Optional

AMBIGUOUS = {"scratch_length_mm": 0.5, "brightness_diff": 25.0}
CLEAR_PASS = {"scratch_length_mm": 0.05, "brightness_diff": 5.0}
CLEAR_REJECT = {"scratch_length_mm": 1.2, "brightness_diff": 60.0}


class Api:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        body: Optional[dict[str, Any]] = None,
        *,
        timeout: float = 10.0,
    ) -> Any:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {"raw": raw}
            raise ApiError(exc.code, parsed) from exc
        if not raw:
            return None
        parsed = json.loads(raw)
        if status >= 400:
            raise ApiError(status, parsed)
        return parsed

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def put(self, path: str, body: dict[str, Any]) -> Any:
        return self.request("PUT", path, body)

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self.request("POST", path, body)


class ApiError(RuntimeError):
    def __init__(self, status: int, payload: Any) -> None:
        super().__init__(f"HTTP {status}: {json.dumps(payload, ensure_ascii=False)[:500]}")
        self.status = status
        self.payload = payload


class Report:
    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []
        self.section = ""

    def section_start(self, title: str) -> None:
        self.section = title
        print("\n" + "=" * 78)
        print(f"  {title}")
        print("=" * 78)

    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        ok = bool(condition)
        self.checks.append({"section": self.section, "name": name, "ok": ok, "detail": detail})
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f"  -- {detail}" if detail else ""))
        return ok

    def summary(self) -> int:
        total = len(self.checks)
        failed = [c for c in self.checks if not c["ok"]]
        print("\n" + "-" * 78)
        print(f"  断言合计 {total} 项，通过 {total - len(failed)}，失败 {len(failed)}")
        if failed:
            print("  失败项：")
            for c in failed:
                print(f"    - [{c['section']}] {c['name']} :: {c['detail']}")
        print("-" * 78)
        return 1 if failed else 0


def wait_until(
    predicate: Callable[[], Optional[dict[str, Any]]],
    timeout: float,
    interval: float = 0.03,
    *,
    label: str = "condition",
) -> dict[str, Any]:
    """轮询直到 predicate 返回非 None（返回该值）；超时抛出 TimeoutError。"""
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = predicate()
        if last is not None:
            return last
        time.sleep(interval)
    raise TimeoutError(f"等待条件超时: {label}; last={json.dumps(last, ensure_ascii=False)[:400] if last else None}")


def get_record(api: Api, sid: str) -> dict[str, Any]:
    return api.get(f"/api/inspections/{sid}")


def wait_terminal(api: Api, sid: str, timeout: float = 5.0) -> dict[str, Any]:
    return wait_until(
        lambda: (lambda r: r if r.get("status") in ("decided", "manual") else None)(
            get_record(api, sid)
        ),
        timeout,
        label=f"record {sid} terminal",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="分拣网关端到端实测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--json-out", default=None, help="把断言结果写入该 JSON 文件")
    args = parser.parse_args()

    api = Api(args.base_url)
    rep = Report()
    t_wall0 = time.monotonic()

    # ------------------------------------------------------------- 0. 就绪检查
    rep.section_start("0. 服务就绪 / /docs 可访问")
    health = wait_until(lambda: _safe_health(api), timeout=15.0, label="health")
    rep.check("GET /health 返回 ok", health and health.get("status") == "ok", json.dumps(health, ensure_ascii=False))
    try:
        with urllib.request.urlopen(args.base_url.rstrip("/") + "/docs", timeout=5) as resp:
            docs_ok = resp.status == 200 and b"swagger" in resp.read(20000).lower()
    except Exception as exc:  # noqa: BLE001
        docs_ok = False
        print("  /docs 访问异常:", exc)
    rep.check("GET /docs 返回 Swagger 页面", docs_ok)
    models = api.get("/api/models")["models"]
    rep.check(
        "内置两个本地模型样例（coarse + fine）",
        {m["name"] for m in models} >= {"coarse-screen-v1", "fine-inspect-v1"},
        ", ".join(f"{m['name']}@{m['duration_ms']}ms" for m in models),
    )

    # ------------------------------------------------------------- 1. 粗筛分流
    rep.section_start("1. 粗筛分流：置信度达标用粗筛，未达标用精检")
    api.put(
        "/api/config",
        {"coarse_duration_ms": 20, "fine_duration_ms": 120, "coarse_confidence_threshold": 0.75,
         "early_start_default": False},
    )

    # 1a. 清晰合格件 -> 粗筛高置信 pass
    r = api.post("/api/inspections", {**CLEAR_PASS, "deadline_ms": 5000})
    sid_pass = r["submission_id"]
    rec = wait_terminal(api, sid_pass)
    c = rec["coarse"]
    rep.check("清晰合格件受理返回送检号", bool(sid_pass), sid_pass)
    rep.check("清晰合格件去向=放行 pass", rec["destination"] == "pass",
              f"destination={rec['destination']} source={rec['decision_source']}")
    rep.check("清晰合格件判定来源=粗筛 coarse", rec["decision_source"] == "coarse",
              f"source={rec['decision_source']}")
    rep.check("粗筛置信度达标(>=0.75)", c and c.get("accepted") is True and c["confidence"] >= 0.75,
              f"confidence={c.get('confidence')} threshold={c.get('threshold')}")
    rep.check("粗筛达标时不触发精检", rec["fine"]["state"] == "not_required",
              f"fine.state={rec['fine']['state']}")

    # 1b. 清晰缺陷件 -> 粗筛高置信 reject
    r = api.post("/api/inspections", {**CLEAR_REJECT, "deadline_ms": 5000})
    sid_rej = r["submission_id"]
    rec = wait_terminal(api, sid_rej)
    rep.check("清晰缺陷件去向=剔除 reject", rec["destination"] == "reject",
              f"destination={rec['destination']} conf={rec['coarse']['confidence']}")
    rep.check("清晰缺陷件判定来源=粗筛 coarse", rec["decision_source"] == "coarse",
              f"source={rec['decision_source']}")
    rep.check("粗筛对清晰缺陷件置信度达标", rec["coarse"]["accepted"] is True,
              f"confidence={rec['coarse']['confidence']}")

    # 1c. 边界模糊件 -> 粗筛不达标 -> 精检结论
    r = api.post("/api/inspections", {**AMBIGUOUS, "deadline_ms": 5000})
    sid_fine = r["submission_id"]
    t0 = time.monotonic()
    rec = wait_terminal(api, sid_fine, timeout=5.0)
    dt_fine = (time.monotonic() - t0) * 1000
    rep.check("模糊件粗筛置信度未达标", rec["coarse"]["accepted"] is False and rec["coarse"]["confidence"] < 0.75,
              f"coarse conf={rec['coarse']['confidence']} risk={rec['coarse']['detail'].get('risk_score')}")
    rep.check("模糊件最终来源=精检 fine", rec["decision_source"] == "fine",
              f"source={rec['decision_source']} destination={rec['destination']}")
    rep.check("模糊件去向为 pass/reject 之一", rec["destination"] in ("pass", "reject"),
              f"destination={rec['destination']}")
    rep.check("精检结果被采用(result_used=true)", rec["fine"].get("result_used") is True,
              f"fine.label={rec['fine'].get('label')} conf={rec['fine'].get('confidence')}")
    rep.check("精检耗时按配置生效(>=100ms)", (rec["fine"].get("inference_ms") or 0) >= 100,
              f"inference_ms={rec['fine'].get('inference_ms')} configured={rec['fine'].get('configured_duration_ms')} "
              f"端到端轮询观察={dt_fine:.0f}ms")

    # 1d. 字段别名 / 秒级时限 / 404
    r = api.post("/api/inspections", {"scratch_length": 0.05, "brightness": 5, "deadline_seconds": 5})
    rec_alias = wait_terminal(api, r["submission_id"])
    rep.check("兼容别名(scratch_length/brightness/deadline_seconds)可提交并分流",
              rec_alias["decision_source"] == "coarse" and rec_alias["destination"] == "pass",
              f"id={r['submission_id']} source={rec_alias['decision_source']}")
    try:
        api.get("/api/inspections/INS-DOES-NOT-EXIST")
        rep.check("未知送检号返回 404", False, "未返回 404")
    except ApiError as exc:
        rep.check("未知送检号返回 404", exc.status == 404, f"status={exc.status}")

    # ------------------------------------------------------------- 2. 超时占位
    rep.section_start("2. 超时转人工与精检位占位（在跑的精检必须跑完才腾位，迟到不改判）")
    api.put("/api/config",
            {"coarse_duration_ms": 30, "fine_duration_ms": 1200, "coarse_confidence_threshold": 0.75})

    t_submit = time.monotonic()
    r = api.post("/api/inspections", {**AMBIGUOUS, "deadline_ms": 600})
    sid_to = r["submission_id"]
    rep.check("超时样例已受理（deadline=600ms，fine=1200ms）", bool(sid_to), sid_to)

    # 等到转人工（应在送检后约 600ms）。
    rec_to = wait_until(
        lambda: (lambda x: x if x.get("status") == "manual" else None)(get_record(api, sid_to)),
        timeout=4.0, label="timeout manual",
    )
    t_manual_obs = time.monotonic()
    dt_to_manual = (t_manual_obs - t_submit) * 1000
    rep.check("到点转为 manual", rec_to["status"] == "manual" and rec_to["destination"] == "manual",
              f"观察到转人工耗时 {dt_to_manual:.0f}ms（时限 600ms）")
    rep.check("判定来源记为 timeout", rec_to["decision_source"] == "timeout",
              f"source={rec_to['decision_source']} reason={rec_to['reason']}")
    decided_at_manual = rec_to.get("decided_at")
    events = {e["event"] for e in rec_to["timeline"]}
    rep.check("时间线含 deadline_reached_escalate_manual",
              "deadline_reached_escalate_manual" in events, f"events={sorted(events)}")
    rep.check("时间线记录在跑精检需等实际结束",
              "fine_still_running_waits_for_actual_finish" in events, "")

    # 此刻精检必须仍在占用唯一执行位，且占用者就是该超时工件。
    slot = api.get("/api/fine-slot")
    occ = slot.get("occupant") or {}
    rep.check("转人工瞬间精检位仍被该送检号占用",
              slot["occupied"] is True and occ.get("submission_id") == sid_to,
              f"occupied={slot['occupied']} occupant={occ.get('submission_id')} "
              f"started_elapsed={occ.get('started_elapsed_ms')}ms")
    rec_now = get_record(api, sid_to)
    rep.check("超时瞬间精检状态=running（未被取消）", rec_now["fine"]["state"] == "running",
              f"fine.state={rec_now['fine']['state']}")

    # 等执行位真正空出来（精检 1200ms 才结束）。
    slot_free = wait_until(
        lambda: (lambda s: s if s.get("occupied") is False else None)(api.get("/api/fine-slot")),
        timeout=5.0, interval=0.05, label="fine slot released",
    )
    hold_after_manual = (time.monotonic() - t_manual_obs) * 1000
    rep.check("精检实际结束后执行位才释放", slot_free["occupied"] is False,
              f"转人工后继续占位 {hold_after_manual:.0f}ms 才释放")
    rep.check("占位时长符合 1200ms 精检耗时（转人工后还持有 ~500-900ms）",
              300 <= hold_after_manual <= 1500, f"hold_after_manual={hold_after_manual:.0f}ms")

    rec_late = get_record(api, sid_to)
    rep.check("迟到精检已完成但结果未采用",
              rec_late["fine"]["state"] == "completed" and rec_late["fine"].get("result_used") is False,
              f"fine.state={rec_late['fine']['state']} result_used={rec_late['fine'].get('result_used')}")
    rep.check("迟到结果被标记 late=true", rec_late["fine"].get("late") is True,
              f"late={rec_late['fine'].get('late')} label={rec_late['fine'].get('label')}")
    rep.check("精检实际推理耗时约 1200ms", (rec_late["fine"].get("inference_ms") or 0) >= 1100,
              f"inference_ms={rec_late['fine'].get('inference_ms')}")
    rep.check("送检单结论未被迟到结果改写（仍 manual/timeout，decided_at 不变）",
              rec_late["destination"] == "manual" and rec_late["decision_source"] == "timeout"
              and rec_late.get("decided_at") == decided_at_manual,
              f"destination={rec_late['destination']} source={rec_late['decision_source']} "
              f"decided_at={rec_late.get('decided_at')} vs {decided_at_manual}")
    late_events = {e["event"] for e in rec_late["timeline"]}
    rep.check("时间线含 late_fine_result_discarded",
              "late_fine_result_discarded" in late_events, f"events={sorted(late_events)}")

    # ------------------------------------------------------------- 2.5 判定顺序
    rep.section_start("2.5 提前精检先出结果时的判定顺序（精检不得越过粗筛定去向）")
    api.put("/api/config",
            {"coarse_duration_ms": 400, "fine_duration_ms": 50, "coarse_confidence_threshold": 0.75})

    def submit_early(features: dict[str, Any], deadline_ms: int) -> tuple[str, dict[str, Any]]:
        r = api.post("/api/inspections", {**features, "deadline_ms": deadline_ms, "early_start": True})
        return r["submission_id"], r

    def wait_fine_completed_first(sid: str) -> dict[str, Any]:
        return wait_until(
            lambda: (lambda x: x if x["fine"]["state"] == "completed" else None)(get_record(api, sid)),
            timeout=3.0, interval=0.02, label=f"fine completed first {sid}",
        )

    def assert_pending(rec: dict[str, Any], label: str) -> None:
        rep.check(f"{label}：精检完成时粗筛未返回 -> 单据仍为 processing",
                  rec["status"] == "processing" and rec["destination"] is None
                  and rec["decision_source"] is None,
                  f"status={rec['status']} destination={rec['destination']} coarse={rec['coarse']}")
        rep.check(f"{label}：精检已完成、其结果待判（awaiting_coarse=true, result_used=false）",
                  rec["fine"].get("awaiting_coarse") is True and rec["fine"]["result_used"] is False,
                  f"fine.state={rec['fine']['state']} label={rec['fine']['label']} "
                  f"awaiting_coarse={rec['fine'].get('awaiting_coarse')}")

    # 2.5a 精检先完成、粗筛随后达标 -> 用粗筛，精检结果只留档。
    sid, _ = submit_early(CLEAR_PASS, 5000)
    rec = wait_fine_completed_first(sid)
    assert_pending(rec, "粗筛达标")
    events = {e["event"] for e in rec["timeline"]}
    rep.check("粗筛达标：精检完成时留有待判事件", "fine_completed_awaiting_coarse" in events,
              f"events={sorted(events)}")
    final = wait_terminal(api, sid, timeout=3.0)
    rep.check("粗筛达标：最终来源=粗筛 coarse、去向=pass",
              final["decision_source"] == "coarse" and final["destination"] == "pass",
              f"source={final['decision_source']} dest={final['destination']}")
    rep.check("粗筛达标：精检结果未采用(result_used=false)",
              final["fine"]["result_used"] is False,
              f"fine.label={final['fine']['label']} superseded_by={final['fine']['superseded_by']}")
    final_events = {e["event"] for e in final["timeline"]}
    rep.check("粗筛达标：时间线记录已完成精检被留档",
              "fine_result_archived_not_used" in final_events, f"events={sorted(final_events)}")
    times = {e["event"]: e["t_ms"] for e in final["timeline"]}
    rep.check("粗筛达标：精检确实先于粗筛出结果",
              times.get("fine_finished", 10**9) < times.get("coarse_finished", -1),
              f"fine_finished={times.get('fine_finished')} coarse_finished={times.get('coarse_finished')}")

    # 2.5b 精检先完成、粗筛随后不达标 -> 复用已完成的精检结果。
    sid, _ = submit_early(AMBIGUOUS, 5000)
    rec = wait_fine_completed_first(sid)
    assert_pending(rec, "粗筛不达标")
    final = wait_terminal(api, sid, timeout=3.0)
    rep.check("粗筛不达标：最终来源=精检 fine",
              final["decision_source"] == "fine", f"source={final['decision_source']}")
    rep.check("粗筛不达标：去向与已完成的精检标签一致",
              final["destination"] == final["fine"]["label"],
              f"dest={final['destination']} fine.label={final['fine']['label']}")
    rep.check("粗筛不达标：复用已完成精检(result_used=true, awaiting_coarse=false)",
              final["fine"]["result_used"] is True and final["fine"].get("awaiting_coarse") is False,
              f"result_used={final['fine']['result_used']} awaiting={final['fine'].get('awaiting_coarse')}")
    final_events = {e["event"] for e in final["timeline"]}
    rep.check("粗筛不达标：时间线含 fine_result_reused_after_coarse_failed",
              "fine_result_reused_after_coarse_failed" in final_events, f"events={sorted(final_events)}")
    fine_finish_events = [e for e in final["timeline"] if e["event"] == "fine_finished"]
    rep.check("粗筛不达标：精检只推理一次（无第二次 fine_started）",
              len(fine_finish_events) == 1
              and sum(1 for e in final["timeline"] if e["event"] == "fine_started") == 1,
              f"fine_finished={len(fine_finish_events)}")

    # 2.5c 精检完成但到点粗筛仍未返回 -> 转人工；迟到粗筛只留档。
    api.put("/api/config", {"coarse_duration_ms": 900, "fine_duration_ms": 50})
    sid, _ = submit_early(AMBIGUOUS, 250)
    manual = wait_until(
        lambda: (lambda x: x if x["status"] == "manual" else None)(get_record(api, sid)),
        timeout=3.0, interval=0.02, label="manual while fine completed",
    )
    rep.check("到期未回：精检已完成但粗筛未回 -> 转人工 manual/timeout",
              manual["destination"] == "manual" and manual["decision_source"] == "timeout"
              and manual["fine"]["state"] == "completed" and manual["coarse"] is None,
              f"dest={manual['destination']} source={manual['decision_source']} "
              f"fine.state={manual['fine']['state']} coarse={manual['coarse']}")
    rep.check("到期未回：已完成的精检结果未采用",
              manual["fine"]["result_used"] is False,
              f"result_used={manual['fine']['result_used']}")
    decided_at = manual["decided_at"]
    rep.check("到期未回：时间线记录精检结果留档",
              "fine_result_archived_not_used" in {e["event"] for e in manual["timeline"]}, "")
    late = wait_until(
        lambda: (lambda x: x if x["coarse"] is not None else None)(get_record(api, sid)),
        timeout=3.0, interval=0.02, label="late coarse result",
    )
    rep.check("到期未回：迟到粗筛不改判（仍 manual/timeout，decided_at 不变）",
              late["destination"] == "manual" and late["decision_source"] == "timeout"
              and late["decided_at"] == decided_at and late["coarse"]["late"] is True,
              f"dest={late['destination']} source={late['decision_source']} late={late['coarse']['late']}")
    rep.check("到期未回：时间线含 coarse_result_ignored",
              "coarse_result_ignored" in {e["event"] for e in late["timeline"]}, "")

    # 2.5d 精检实际返回后执行位照常释放，并按队列优先级接下一条任务。
    api.put("/api/config", {"coarse_duration_ms": 300, "fine_duration_ms": 60})
    sid_e, _ = submit_early(AMBIGUOUS, 5000)
    wait_fine_completed_first(sid_e)
    slot_free = wait_until(
        lambda: (lambda s: s if s["occupied"] is False else None)(api.get("/api/fine-slot")),
        timeout=3.0, interval=0.02, label="slot released after early fine",
    )
    rep.check("精检接位：提前精检实际返回后执行位释放（待判不占位）",
              slot_free["occupied"] is False, f"occupied={slot_free['occupied']}")
    sid_k = api.post("/api/inspections", {**AMBIGUOUS, "deadline_ms": 5000, "early_start": False})["submission_id"]
    wait_until(
        lambda: (lambda s: s if (s.get("occupant") or {}).get("submission_id") == sid_k else None)(
            api.get("/api/fine-slot")
        ),
        timeout=3.0, interval=0.02, label="K takes slot",
    )
    rep.check("精检接位：下一条粗筛未达标任务按 P0 接上执行位",
              True, f"occupant={sid_k}")
    e_final = wait_terminal(api, sid_e, timeout=5.0)
    k_final = wait_terminal(api, sid_k, timeout=5.0)
    rep.check("精检接位：E 复用精检结果终判 fine",
              e_final["decision_source"] == "fine" and e_final["fine"]["result_used"] is True,
              f"E source={e_final['decision_source']} dest={e_final['destination']}")
    rep.check("精检接位：K 正常走精检终判",
              k_final["decision_source"] == "fine" and k_final["fine"]["result_used"] is True,
              f"K source={k_final['decision_source']} dest={k_final['destination']}")
    times_e = {e["event"]: e["t_ms"] for e in e_final["timeline"]}
    times_k = {e["event"]: e["t_ms"] for e in k_final["timeline"]}
    rep.check("精检接位：E 精检先结束，K 才上执行位",
              times_e.get("fine_finished", 10**9) < times_k.get("fine_started", -1),
              f"E fine_finished={times_e.get('fine_finished')} K fine_started={times_k.get('fine_started')}")

    # ------------------------------------------------------------- 3. 优先级
    rep.section_start("3. 唯一精检位调度：空出时优先已知粗筛未达标者（P0 压过提前 P1）")
    api.put("/api/config",
            {"coarse_duration_ms": 100, "fine_duration_ms": 700, "coarse_confidence_threshold": 0.75})

    # A：第一个粗筛未达标件，其精检立即上占位 700ms。
    r = api.post("/api/inspections", {**AMBIGUOUS, "deadline_ms": 30000, "early_start": False})
    sid_a = r["submission_id"]
    wait_until(
        lambda: (lambda s: s if (s.get("occupant") or {}).get("submission_id") == sid_a else None)(
            api.get("/api/fine-slot")
        ),
        timeout=3.0, label="A occupying slot",
    )
    print(f"  · A={sid_a} 已占用精检位（fine=700ms）")
    time.sleep(0.15)

    # K：随后提交、粗筛 100ms 即确认未达标 -> P0 入队等待。
    rk = api.post("/api/inspections", {**AMBIGUOUS, "deadline_ms": 30000, "early_start": False})
    sid_k = rk["submission_id"]
    wait_until(
        lambda: (lambda rec: rec if rec["fine"].get("state") == "queued" else None)(get_record(api, sid_k)),
        timeout=3.0, label="K queued as coarse_failed",
    )
    k_enqueued_at = get_record(api, sid_k)["fine"].get("queued_at")
    print(f"  · K={sid_k} 粗筛未达标，已以 P0 入队（queued_at={k_enqueued_at}）")
    time.sleep(0.05)

    # 把粗筛耗时调大（只影响之后启动的粗筛），再提交 E 并允许精检提前开跑：
    # E 的 P1 预判任务立刻入队，但它的粗筛要 2500ms 后才出结果（身份未知）。
    api.put("/api/config", {"coarse_duration_ms": 2500})
    re_ = api.post("/api/inspections", {**AMBIGUOUS, "deadline_ms": 30000, "early_start": True})
    sid_e = re_["submission_id"]
    e_enqueued_at = (api.get("/api/fine-slot") or {}).get("queue")
    # 等 E 出现在队列里。
    wait_until(
        lambda: (lambda s: s if any(q["submission_id"] == sid_e for q in s.get("queue", [])) else None)(
            api.get("/api/fine-slot")
        ),
        timeout=2.0, label="E speculative queued",
    )
    e_slot_before = api.get("/api/fine-slot")
    e_q = next(q for q in e_slot_before["queue"] if q["submission_id"] == sid_e)
    e_enqueued_at = e_q["enqueued_at"]
    print(f"  · E={sid_e} 提前预判任务以 P1 入队（enqueued_at={e_enqueued_at}, "
          f"priority={e_q['priority']}）；其粗筛仍在跑（2500ms）")

    # A 的 700ms 精检结束后，worker 必须选 K(P0) 而不是 E(P1)。
    slot_k = wait_until(
        lambda: (lambda s: s if (s.get("occupant") or {}).get("submission_id") == sid_k else None)(
            api.get("/api/fine-slot")
        ),
        timeout=6.0, interval=0.05, label="K picked after A",
    )
    occ_k = slot_k["occupant"]
    queue_now = slot_k.get("queue", [])
    e_in_queue = next((q for q in queue_now if q["submission_id"] == sid_e), None)
    rep.check("执行位空出后选中已知粗筛未达标的 K", occ_k["submission_id"] == sid_k,
              f"occupant={occ_k['submission_id']} priority={occ_k['priority']}")
    rep.check("被选中的 K 优先级为 P0 coarse_failed", occ_k["priority_rank"] == 0,
              f"rank={occ_k['priority_rank']}")
    rep.check("提前预判的 E 仍在队列且为 P1 speculative_early",
              e_in_queue is not None and e_in_queue["priority_rank"] == 1,
              f"queue={[(q['submission_id'][-6:], q['priority']) for q in queue_now]}")
    rec_e_mid = get_record(api, sid_e)
    rep.check("调度时刻 E 的粗筛尚未出结果（未知工件不抢占 P0）",
              rec_e_mid.get("coarse") is None or rec_e_mid["coarse"].get("label") is None,
              f"coarse={rec_e_mid.get('coarse')}")
    try:
        k_started = datetime.fromisoformat(occ_k["started_at"])
        e_enqueued = datetime.fromisoformat(e_enqueued_at)
        rep.check("时间证据：E 提前入队早于 K 上执行位（仍先选 K）",
                  e_enqueued <= k_started,
                  f"E enqueued={e_enqueued_at} <= K started={occ_k['started_at']}")
    except Exception as exc:  # noqa: BLE001
        rep.check("时间证据解析", False, repr(exc))

    # 让队列自然排空，确认没有死锁/异常，并把配置恢复为常规默认。
    rep.section_start("4. 收尾：等待队列排空、恢复默认配置、汇总统计")
    for sid, name in [(sid_a, "A"), (sid_k, "K"), (sid_e, "E")]:
        try:
            rec = wait_terminal(api, sid, timeout=20.0)
            print(f"  · {name}={sid} -> {rec['destination']} / {rec['decision_source']}")
            rep.check(f"优先级场景工件 {name} 最终正常终判",
                      rec["status"] in ("decided", "manual") and rec["destination"] in ("pass", "reject", "manual"),
                      f"status={rec['status']} dest={rec['destination']} source={rec['decision_source']}")
        except TimeoutError:
            rep.check(f"优先级场景工件 {name} 最终正常终判", False, "20s 内未终判")
    api.put("/api/config",
            {"coarse_duration_ms": 80, "fine_duration_ms": 600, "coarse_confidence_threshold": 0.75,
             "early_start_default": False})
    final_slot = api.get("/api/fine-slot")
    rep.check("队列最终排空、精检位空闲", final_slot["occupied"] is False and final_slot["queue_length"] == 0,
              f"occupied={final_slot['occupied']} queue={final_slot['queue_length']}")
    stats = api.get("/api/stats")
    print("  · 统计:", json.dumps(stats, ensure_ascii=False))

    elapsed = time.monotonic() - t_wall0
    print(f"\n  实测脚本总耗时 {elapsed:.1f}s，目标服务：{args.base_url}")

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump({"base_url": args.base_url, "elapsed_s": round(elapsed, 2),
                       "checks": rep.checks}, fh, ensure_ascii=False, indent=2)
        print(f"  断言结果已写入 {args.json_out}")

    return rep.summary()


def _safe_health(api: Api) -> Optional[dict[str, Any]]:
    try:
        return api.get("/health")
    except Exception:  # noqa: BLE001
        return None


if __name__ == "__main__":
    raise SystemExit(main())

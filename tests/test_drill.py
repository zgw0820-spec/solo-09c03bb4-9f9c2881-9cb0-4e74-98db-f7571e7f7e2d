"""演练台后端/状态机测试（FastAPI TestClient）。

运行：/tmp/poe-venv/bin/python -m pytest tests/ -v
"""
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app


def wait_phase(client: TestClient, expected: set[str], timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = client.get("/api/state")
        assert resp.status_code == 200
        state = resp.json()
        last = state["phase"]
        if last in expected:
            return state
        time.sleep(0.05)
    raise AssertionError(f"未在 {timeout}s 内到达阶段 {expected}，最后阶段={last}")


@pytest.fixture
def client():
    with TestClient(app) as c:
        c.post("/api/reset")
        yield c
        c.post("/api/reset")


def test_health_index_and_static(client: TestClient):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"

    r = client.get("/")
    assert r.status_code == 200
    html = r.text
    assert "PoE" in html and "门禁" in html and "功率预算" in html

    r = client.get("/static/app.js")
    assert r.status_code == 200 and "executeBtn" in r.text
    r = client.get("/static/styles.css")
    assert r.status_code == 200 and "--primary" in r.text


def test_seed_ports_and_negotiated_total(client: TestClient):
    state = client.get("/api/state").json()
    assert len(state["ports"]) == 10
    critical = {p["id"] for p in state["ports"] if p["critical"]}
    assert critical == {"Gi1/0/1", "Gi1/0/2"}
    # 6.5+6.5+18+7.2+12.95+6.3+8.5+7.0+3.8+5.5 = 82.25
    assert state["totals"]["total_negotiated_w"] == pytest.approx(82.25, abs=0.01)
    assert state["phase"] == "idle"


def test_validate_critical_port_rejected_without_mutation(client: TestClient):
    r = client.post("/api/plan/validate", json={"budget_w": 90, "port_ids": ["Gi1/0/1"]})
    assert r.status_code == 200
    report = r.json()
    assert report["ok"] is False
    assert report["critical_selected"][0]["id"] == "Gi1/0/1"
    assert any("关键端口" in reason and "Gi1/0/1" in reason for reason in report["reasons"])

    state = client.get("/api/state").json()
    assert state["phase"] == "idle"
    assert all(p["status"] == "powered" for p in state["ports"])


def test_validate_over_budget_rejected(client: TestClient):
    ids = ["Gi1/0/6", "Gi1/0/7", "Gi1/0/8", "Gi1/0/9", "Gi1/0/10"]
    r = client.post("/api/plan/validate", json={"budget_w": 40, "port_ids": ids})
    report = r.json()
    assert report["ok"] is False
    # 82.25 - 31.10 = 51.15 > 40
    assert report["after_load_w"] == pytest.approx(51.15, abs=0.01)
    assert any("超过剩余电源预算" in reason for reason in report["reasons"])


def test_validate_good_plan_numbers(client: TestClient):
    r = client.post("/api/plan/validate", json={"budget_w": 75, "port_ids": ["Gi1/0/3"]})
    report = r.json()
    assert report["ok"] is True, report["reasons"]
    assert report["selected_load_w"] == pytest.approx(18.0, abs=0.01)
    assert report["after_load_w"] == pytest.approx(64.25, abs=0.01)
    assert report["headroom_w"] == pytest.approx(10.75, abs=0.01)


def test_validate_unknown_port_and_empty_selection(client: TestClient):
    r = client.post("/api/plan/validate", json={"budget_w": 75, "port_ids": ["Gi9/0/99"]})
    assert r.json()["ok"] is False

    r = client.post("/api/execute", json={"budget_w": 75, "port_ids": []})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "PLAN_REJECTED"


def test_execute_rejects_critical_over_http(client: TestClient):
    r = client.post(
        "/api/execute",
        json={"budget_w": 100, "port_ids": ["Gi1/0/2"], "delay_min": 0.01, "delay_max": 0.02},
    )
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "PLAN_REJECTED"
    state = client.get("/api/state").json()
    assert state["phase"] == "idle"


def test_invalid_delay_range_returns_422(client: TestClient):
    r = client.post(
        "/api/execute",
        json={"budget_w": 75, "port_ids": ["Gi1/0/3"], "delay_min": 2, "delay_max": 1},
    )
    assert r.status_code == 422


def test_success_path_all_off_then_ready_and_reset(client: TestClient):
    payload = {
        "budget_w": 75,
        "port_ids": ["Gi1/0/3"],
        "delay_min": 0.02,
        "delay_max": 0.05,
        "restore_delay": 0.02,
    }
    r = client.post("/api/execute", json=payload)
    assert r.status_code == 200, r.text

    state = wait_phase(client, {"ready_remove"})
    run = state["run"]
    assert run["phase"] == "ready_remove"
    assert run["off_confirmed"] == ["Gi1/0/3"]
    port = next(p for p in state["ports"] if p["id"] == "Gi1/0/3")
    assert port["status"] == "off"
    assert state["totals"]["off_count"] == 1
    assert state["totals"]["active_load_w"] == pytest.approx(64.25, abs=0.01)

    # 已满足拆卸条件时不允许直接再开一轮
    r2 = client.post("/api/execute", json=payload)
    assert r2.status_code == 409
    assert r2.json()["detail"]["code"] == "RUN_BUSY"

    reset_state = client.post("/api/reset").json()
    assert all(p["status"] == "powered" for p in reset_state["ports"])
    assert reset_state["totals"]["active_load_w"] == pytest.approx(82.25, abs=0.01)
    assert reset_state["phase"] == "idle"


def test_busy_phase_rejects_concurrent_execute(client: TestClient):
    payload = {
        "budget_w": 75,
        "port_ids": ["Gi1/0/3", "Gi1/0/4"],
        "delay_min": 0.6,
        "delay_max": 1.0,
        "restore_delay": 0.2,
    }
    r = client.post("/api/execute", json=payload)
    assert r.status_code == 200, r.text
    r2 = client.post("/api/execute", json=payload)
    assert r2.status_code == 409
    assert r2.json()["detail"]["phase"] == "executing"

    client.post("/api/reset")
    state = client.get("/api/state").json()
    assert all(p["status"] == "powered" for p in state["ports"])


def test_failure_rollback_restores_all_then_retry_succeeds(client: TestClient):
    payload = {
        "budget_w": 75,
        "port_ids": ["Gi1/0/3", "Gi1/0/4", "Gi1/0/5"],
        "delay_min": 0.02,
        "delay_max": 0.08,
        "restore_delay": 0.02,
        "fault_port_id": "Gi1/0/5",
        "fault_mode": "timeout",
    }
    r = client.post("/api/execute", json=payload)
    assert r.status_code == 200, r.text

    state = wait_phase(client, {"restored"}, timeout=15)
    run = state["run"]
    assert run["phase"] == "restored"
    assert run["failures"][0]["port_id"] == "Gi1/0/5"
    assert "超时" in run["failures"][0]["detail"]

    # 失败端口 + 已断/晚断端口全部恢复供电
    for pid in payload["port_ids"]:
        port = next(p for p in state["ports"] if p["id"] == pid)
        assert port["status"] == "powered", (pid, port["status"], port["message"])
    assert state["totals"]["active_load_w"] == pytest.approx(82.25, abs=0.01)
    assert set(run["restored_ports"]) == {"Gi1/0/3", "Gi1/0/4"}

    messages = " ".join(log["msg"] for log in state["logs"])
    assert "整体回滚" in messages
    assert "回滚完成" in messages
    assert "Gi1/0/3" in messages and "Gi1/0/4" in messages

    # 回滚完成前的锁已释放：去掉故障注入后重试，走通成功路径
    retry_payload = dict(payload)
    retry_payload["fault_port_id"] = None
    r = client.post("/api/execute", json=retry_payload)
    assert r.status_code == 200, r.text
    state2 = wait_phase(client, {"ready_remove"})
    assert set(state2["run"]["off_confirmed"]) == {"Gi1/0/3", "Gi1/0/4", "Gi1/0/5"}


def test_rejected_fault_mode_also_rolls_back(client: TestClient):
    payload = {
        "budget_w": 100,
        "port_ids": ["Gi1/0/6", "Gi1/0/7"],
        "delay_min": 0.02,
        "delay_max": 0.05,
        "restore_delay": 0.02,
        "fault_port_id": "Gi1/0/6",
        "fault_mode": "rejected",
    }
    r = client.post("/api/execute", json=payload)
    assert r.status_code == 200, r.text
    state = wait_phase(client, {"restored"})
    assert "拒绝" in state["run"]["failures"][0]["detail"]
    assert all(p["status"] == "powered" for p in state["ports"])


# ---------------------------------------------------------------------------
# 重置 ↔ 执行 交接（一次断电失败并恢复后，一页重置、另一页执行已校验方案）
# ---------------------------------------------------------------------------

def test_execute_during_reset_is_deferred_then_runs(client: TestClient, monkeypatch):
    """重置期间受理的执行必须等重置完成后才下发，回执的演练号能查到实际进度。"""
    import app.engine as engine_mod

    # 让重置在取消旧作业时停留一会儿，制造“重置进行中”的窗口。
    original_gather = engine_mod.asyncio.gather

    async def slow_gather(*aws, **kwargs):
        await original_gather(engine_mod.asyncio.sleep(0.4))
        return await original_gather(*aws, **kwargs)

    old_payload = {
        "budget_w": 75, "port_ids": ["Gi1/0/3"],
        "delay_min": 1.5, "delay_max": 1.5, "restore_delay": 0.1,
    }
    r = client.post("/api/execute", json=old_payload)
    assert r.status_code == 200
    old_run_id = r.json()["run_id"]

    monkeypatch.setattr(engine_mod.asyncio, "gather", slow_gather)
    reset_task_future = None
    # TestClient 是同步的：用线程并发发起 reset，再从主线程执行 execute。
    import threading

    def do_reset():
        nonlocal reset_task_future
        reset_task_future = client.post("/api/reset")

    t = threading.Thread(target=do_reset)
    t.start()
    time.sleep(0.1)
    state = client.get("/api/state").json()
    assert state["phase"] == "resetting"

    new_payload = {
        "budget_w": 80, "port_ids": ["Gi1/0/4"],
        "delay_min": 0.05, "delay_max": 0.05, "restore_delay": 0.05,
    }
    r = client.post("/api/execute", json=new_payload)
    assert r.status_code == 200, r.text
    new_run_id = r.json()["run_id"]
    t.join(timeout=10)

    state = client.get("/api/state").json()
    # 重置已完成，新执行是当前 run，且会话没有被重置吞掉。
    assert state["phase"] in {"executing", "ready_remove"}
    assert state["run"]["run_id"] == new_run_id

    # 按回执的演练号能查到实际进度。
    r = client.get(f"/api/runs/{new_run_id}")
    assert r.status_code == 200
    assert r.json()["run"]["run_id"] == new_run_id
    assert r.json()["current"] is True

    # 旧演练被取消，可按回执号查询到 cancelled，绝不改动端口。
    r = client.get(f"/api/runs/{old_run_id}")
    assert r.status_code == 200
    assert r.json()["run"]["phase"] == "cancelled"

    state = wait_phase(client, {"ready_remove"})
    p3 = next(p for p in state["ports"] if p["id"] == "Gi1/0/3")
    p4 = next(p for p in state["ports"] if p["id"] == "Gi1/0/4")
    assert p3["status"] == "powered"  # 旧演练迟到的断电未生效
    assert p4["status"] == "off"
    assert state["totals"]["active_load_w"] == pytest.approx(82.25 - 7.2, abs=0.01)


def test_late_old_workers_cannot_touch_ports_after_reset(client: TestClient):
    """旧演练迟到的断电/恢复作业在重置完成后都不能再改动端口。"""
    # 长延迟断电，重置后旧的断电协程才到期。
    payload = {
        "budget_w": 75, "port_ids": ["Gi1/0/3", "Gi1/0/4"],
        "delay_min": 0.6, "delay_max": 0.6, "restore_delay": 0.05,
    }
    r = client.post("/api/execute", json=payload)
    assert r.status_code == 200
    client.post("/api/reset")
    state = client.get("/api/state").json()
    assert all(p["status"] == "powered" for p in state["ports"])

    # 等过原作业到期时间，端口仍必须保持供电。
    time.sleep(0.9)
    state = client.get("/api/state").json()
    assert state["phase"] == "idle"
    assert all(p["status"] == "powered" for p in state["ports"])


def test_reset_snapshot_reports_all_ports_powered(client: TestClient):
    """重置成功的返回快照必须已全部恢复供电（不能是中间态）。"""
    payload = {
        "budget_w": 75, "port_ids": ["Gi1/0/3"],
        "delay_min": 0.4, "delay_max": 0.4, "restore_delay": 0.05,
    }
    client.post("/api/execute", json=payload)
    reset_state = client.post("/api/reset").json()
    assert reset_state["phase"] == "idle"
    assert all(p["status"] == "powered" for p in reset_state["ports"])
    assert reset_state["totals"]["active_load_w"] == pytest.approx(82.25, abs=0.01)


def test_run_lookup_unknown_returns_404(client: TestClient):
    r = client.get("/api/runs/does-not-exist")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "RUN_NOT_FOUND"


def test_execute_during_slow_reset_is_rejected_with_retry_hint(client: TestClient, monkeypatch):
    """重置迟迟未完成时，执行不被受理，返回 409 RESET_IN_PROGRESS 提示稍后重试。"""
    import threading

    import app.engine as engine_mod

    original_gather = engine_mod.asyncio.gather

    async def slow_gather(*aws, **kwargs):
        await original_gather(engine_mod.asyncio.sleep(0.8))
        return await original_gather(*aws, **kwargs)

    payload = {
        "budget_w": 75, "port_ids": ["Gi1/0/3"],
        "delay_min": 1.5, "delay_max": 1.5, "restore_delay": 0.1,
    }
    assert client.post("/api/execute", json=payload).status_code == 200

    monkeypatch.setattr(engine_mod.asyncio, "gather", slow_gather)
    monkeypatch.setattr(engine_mod.DrillEngine, "RESET_WAIT_TIMEOUT", 0.15)

    t = threading.Thread(target=lambda: client.post("/api/reset"))
    t.start()
    time.sleep(0.1)

    r = client.post(
        "/api/execute",
        json={"budget_w": 80, "port_ids": ["Gi1/0/4"],
              "delay_min": 0.05, "delay_max": 0.05, "restore_delay": 0.05},
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "RESET_IN_PROGRESS"
    assert "稍后" in detail["message"]
    assert detail["phase"] == "resetting"
    t.join(timeout=10)

    # 重置完成后端口全部供电，可以正常再执行。
    state = client.get("/api/state").json()
    assert state["phase"] == "idle"
    assert all(p["status"] == "powered" for p in state["ports"])
    r = client.post(
        "/api/execute",
        json={"budget_w": 80, "port_ids": ["Gi1/0/4"],
              "delay_min": 0.05, "delay_max": 0.05, "restore_delay": 0.05},
    )
    assert r.status_code == 200

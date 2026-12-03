"""FastAPI 应用：PoE 交换机换电源功率核验演练台。

启动（开发/自测）：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
交付启动：
    docker compose up --build
"""
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .engine import BusyError, DrillEngine, PlanRejected, ResetInProgress
from .models import ExecuteIn, ValidateIn

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(
    title="PoE 交换机换电源 · 功率核验演练台",
    version="1.0.0",
    description=(
        "接入交换机更换电源前的演练：填写剩余电源功率预算、勾选拟断电端口，"
        "按端口 PoE 协商功率核算；选中门禁等关键端口或断电后仍超预算即退回并保持原供电；"
        "样例交换机模拟端口断电延迟与失败；失败时所有已断/晚断端口自动恢复，恢复后才可重试。"
    ),
)

engine = DrillEngine()

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    """演练页面（单页应用）。"""
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health", tags=["meta"])
def health() -> dict[str, str]:
    return {"status": "ok", "service": "poe-psu-drill"}


@app.get("/api/state", tags=["drill"])
def get_state() -> dict:
    """完整演练快照：阶段、运行态、每端口实际状态、核算汇总、事件日志。"""
    return engine.snapshot()


@app.get("/api/ports", tags=["drill"])
def get_ports() -> dict:
    """端口台账 + 实时状态（轻量接口）。"""
    snapshot = engine.snapshot()
    return {
        "switch": snapshot["switch"],
        "ports": snapshot["ports"],
        "totals": snapshot["totals"],
        "sim_defaults": snapshot["sim_defaults"],
    }


@app.get("/api/runs/{run_id}", tags=["drill"])
def get_run(run_id: str) -> dict:
    """按执行回执的演练号查询该次演练的实际进度（含已重置的旧演练）。"""
    run = engine.get_run(run_id)
    if run is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "RUN_NOT_FOUND", "message": f"演练 {run_id} 不存在或已过期。"},
        )
    current = engine.run is run
    return {
        "run": run.to_dict(),
        "current": current,
        "ports": [
            port.to_dict() for port in engine.ports.values() if port.id in run.port_ids
        ],
    }


@app.post("/api/plan/validate", tags=["drill"])
def validate_plan(body: ValidateIn) -> dict:
    """只做方案核算，不改变任何供电状态。"""
    report = engine.evaluate(body.budget_w, body.port_ids)
    if report["ok"]:
        engine.add_log("info", "方案校验通过：" + report["summary"])
    else:
        engine.add_log("warn", "方案校验未通过（保持原供电）：" + "；".join(report["reasons"]))
    return report


@app.post("/api/execute", tags=["drill"])
async def execute(body: ExecuteIn) -> dict:
    """校验并启动断电演练（异步执行，进度走 GET /api/state 轮询）。"""
    try:
        run = await engine.start_execution(
            budget_w=body.budget_w,
            port_ids=body.port_ids,
            delay_min=body.delay_min,
            delay_max=body.delay_max,
            restore_delay=body.restore_delay,
            fault_port_id=body.fault_port_id,
            fault_mode=body.fault_mode,
        )
    except PlanRejected as exc:
        engine.add_log(
            "warn", "执行被拒绝，交换机保持原供电：" + "；".join(exc.report["reasons"])
        )
        raise HTTPException(
            status_code=400,
            detail={"code": "PLAN_REJECTED", "report": exc.report},
        ) from exc
    except BusyError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "RUN_BUSY",
                "message": str(exc),
                "phase": engine.run.phase if engine.run is not None else None,
            },
        ) from exc
    except ResetInProgress as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "RESET_IN_PROGRESS", "message": str(exc), "phase": "resetting"},
        ) from exc
    return {"ok": True, "run_id": run.run_id, "phase": run.phase}


@app.post("/api/reset", tags=["drill"])
async def reset() -> dict:
    """重置演练：取消在途作业，全部端口恢复初始供电。"""
    return await engine.reset()

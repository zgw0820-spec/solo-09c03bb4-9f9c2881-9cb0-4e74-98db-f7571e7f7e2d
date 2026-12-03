"""样例 PoE 交换机仿真引擎与演练状态机。

业务规则（服务端权威，前端只做展示与交互）：
1. 按每个端口的 **PoE 协商功率** 核算，而不是 PoE 等级上限。
2. 勾选端口中若包含门禁等关键端口 -> 方案退回，不改变任何供电状态。
3. 断开所选端口后，剩余协商负载仍大于剩余电源预算 -> 方案退回，保持原供电。
4. 方案通过后并发执行各端口断电，每个端口带可配置的模拟延迟；
   可注入一个端口断电失败（超时 / 被拒）。
5. 全部所选端口确认断电 -> 阶段 ``ready_remove``，页面提示可以拆卸电源。
6. 任一断电失败 -> 进入 ``rolling_back``：等待所有断电作业落定（包含延迟较晚、
   稍后才断电的端口），把所有处于 off 的端口逐一恢复供电；失败端口本就仍供电。
   回滚完成前禁止再次执行；完成后阶段 ``restored``，才允许重试。

状态字符串（端口实际供电状态）：
    powered     供电中（含断电失败但实际仍供电的端口）
    shutting    断电指令已下发，延迟等待中（实际尚未断电）
    off         已确认断电，无 PoE 输出
    error       断电失败，端口实际仍供电
    restoring   回滚恢复供电中

交接语义（重置与执行交错）：
* 重置开始时先把当前 run 标记为 ``cancelled``，取消并等待其全部作业落定，
  随后才把 ``self.run`` 置空、把全部端口归一化为 ``powered``。旧 run 的作业在
  每次触碰端口前都检查 ``run 仍是当前 run 且未被取消``，因此迟到的断电/恢复
  作业不可能在重置完成后改动端口。
* 重置期间到达的执行请求不会与重置交错：它等待重置完成（返回的 ``run_id``
  必定对应一个已真正下发的 run，可用 ``GET /api/runs/{run_id}`` 查询进度）；
  若等待超时则明确拒绝并提示稍后重试（``ResetInProgress``）。
"""
from __future__ import annotations

import asyncio
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional


def _now() -> float:
    return time.time()


def _clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts)) + f".{int((ts % 1) * 1000):03d}"


@dataclass
class Port:
    """交换机端口台账 + 运行时实际状态。"""

    id: str
    name: str
    location: str
    device_type: str
    negotiated_w: float
    poe_class: str
    critical: bool = False
    critical_note: str = ""
    status: str = "powered"
    message: str = "供电正常"
    updated_at: float = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "location": self.location,
            "device_type": self.device_type,
            "negotiated_w": round(self.negotiated_w, 2),
            "poe_class": self.poe_class,
            "critical": self.critical,
            "critical_note": self.critical_note,
            "status": self.status,
            "message": self.message,
            "updated_at": round(self.updated_at, 3),
        }


@dataclass
class Run:
    """一次断电演练（含失败回滚）的运行态。"""

    run_id: str
    budget_w: float
    port_ids: list[str]
    delay_min: float
    delay_max: float
    restore_delay: float
    fault_port_id: Optional[str]
    fault_mode: str
    phase: str = "executing"  # executing | ready_remove | rolling_back | restored | cancelled
    cancelled: bool = False
    started_at: float = field(default_factory=_now)
    finished_at: Optional[float] = None
    off_confirmed: list[str] = field(default_factory=list)
    restored_ports: list[str] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    failure_summary: Optional[str] = None
    cancelled_at: Optional[float] = None
    tasks: set[asyncio.Task] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "budget_w": round(self.budget_w, 2),
            "port_ids": self.port_ids,
            "delay_min": self.delay_min,
            "delay_max": self.delay_max,
            "restore_delay": self.restore_delay,
            "fault_port_id": self.fault_port_id,
            "fault_mode": self.fault_mode,
            "phase": self.phase,
            "cancelled": self.cancelled,
            "started_at": round(self.started_at, 3),
            "finished_at": round(self.finished_at, 3) if self.finished_at else None,
            "cancelled_at": round(self.cancelled_at, 3) if self.cancelled_at else None,
            "off_confirmed": self.off_confirmed,
            "restored_ports": self.restored_ports,
            "failures": self.failures,
            "failure_summary": self.failure_summary,
        }


class PlanRejected(Exception):
    """方案核算未通过（关键端口 / 超预算 / 端口不存在等）。"""

    def __init__(self, report: dict[str, Any]):
        self.report = report
        super().__init__("plan rejected")


class BusyError(RuntimeError):
    """当前演练尚未到达可再次执行的阶段。"""


class ResetInProgress(RuntimeError):
    """重置尚未完成，本次执行未被受理，请稍后重试。"""


class DrillEngine:
    """单例式仿真引擎：端口台账、演练运行态、事件日志。"""

    #: 重置期间到达的执行请求最长等待时间；超时则明确拒绝并提示稍后重试。
    RESET_WAIT_TIMEOUT = 5.0
    #: 保留多少条已结束 run 的快照供按演练号查询。
    HISTORY_LIMIT = 50

    def __init__(self) -> None:
        self.ports: dict[str, Port] = {}
        for port in self._seed_ports():
            self.ports[port.id] = port
        self.run: Optional[Run] = None
        # 已结束/被取消的 run 保留快照，供按回执的演练号查询实际进度。
        self.history: dict[str, Run] = {}
        self._resetting = False
        self._reset_done: Optional[asyncio.Event] = None
        self.logs: list[dict[str, Any]] = []
        self._log_seq = 0
        self.sim_defaults: dict[str, Any] = {
            "delay_min": 0.3,
            "delay_max": 1.2,
            "restore_delay": 0.5,
            "fault_mode": "timeout",
        }
        self.switch: dict[str, Any] = {
            "name": "POE-SW-24P-G2",
            "vendor": "样例接入交换机（仿真）",
            "location": "一楼弱电间",
            "psu_a": {"id": "PSU1", "role": "故障电源模块 · 待更换", "state": "faulty"},
            "psu_b": {"id": "PSU2", "role": "剩余电源模块 · 本次承载 PoE", "state": "active"},
        }
        total = sum(p.negotiated_w for p in self.ports.values())
        self.add_log(
            "info",
            f"演练台已就绪：{len(self.ports)} 个 PoE 端口在线，按协商功率合计 {total:.2f}W。",
        )
        self.add_log("info", "操作流程：填写 PSU2 功率预算 → 勾选拟断电端口 → 校验方案 → 执行断电。")

    # ---------------------------------------------------------------- 台账
    @staticmethod
    def _seed_ports() -> list[Port]:
        return [
            Port("Gi1/0/1", "东门门禁控制器", "一楼东门", "门禁控制器", 6.5, "Class 3",
                 critical=True, critical_note="门禁系统（安防关键设备，断电会导致出入口失控）"),
            Port("Gi1/0/2", "西门门禁控制器", "一楼西门", "门禁控制器", 6.5, "Class 3",
                 critical=True, critical_note="门禁系统（安防关键设备，断电会导致出入口失控）"),
            Port("Gi1/0/3", "大厅高清球机", "一楼大厅", "PoE 球型摄像机", 18.0, "Class 4",
                 ),
            Port("Gi1/0/4", "走廊半球摄像机", "二层走廊", "PoE 半球摄像机", 7.2, "Class 3"),
            Port("Gi1/0/5", "办公区无线 AP", "二层办公区", "Wi-Fi 6 AP", 12.95, "Class 4"),
            Port("Gi1/0/6", "前台 IP 话机", "一层前台", "IP 电话", 6.3, "Class 2"),
            Port("Gi1/0/7", "会议室视频终端", "三层会议室", "视频会议终端", 8.5, "Class 3"),
            Port("Gi1/0/8", "仓库半球摄像机", "负一层仓库", "PoE 半球摄像机", 7.0, "Class 3"),
            Port("Gi1/0/9", "弱电间接入交换机", "一楼弱电间", "下级 PoE 交换机", 3.8, "Class 2"),
            Port("Gi1/0/10", "茶水间半球摄像机", "二层茶水间", "PoE 半球摄像机", 5.5, "Class 3"),
        ]

    # ---------------------------------------------------------------- 日志
    def add_log(self, level: str, msg: str) -> dict[str, Any]:
        self._log_seq += 1
        entry = {
            "id": self._log_seq,
            "ts": _now(),
            "time": _clock(_now()),
            "level": level,  # info | success | warn | error
            "msg": msg,
        }
        self.logs.append(entry)
        if len(self.logs) > 400:
            self.logs = self.logs[-400:]
        return entry

    # ------------------------------------------------------------- 方案核算
    def evaluate(
        self, budget_w: float, port_ids: list[str], *, require_selection: bool = False
    ) -> dict[str, Any]:
        """纯函数式核算（不改变任何运行状态），返回结构化报告。"""
        raw_ids = [str(x) for x in port_ids]
        unique_ids: list[str] = []
        duplicates: list[str] = []
        seen: set[str] = set()
        for pid in raw_ids:
            if pid in seen:
                duplicates.append(pid)
                continue
            seen.add(pid)
            unique_ids.append(pid)

        reasons: list[str] = []
        warnings: list[str] = []

        unknown = [pid for pid in unique_ids if pid not in self.ports]
        if unknown:
            reasons.append("以下端口不存在：" + "、".join(unknown))
        valid_ids = [pid for pid in unique_ids if pid in self.ports]

        if not valid_ids:
            warnings.append("未勾选任何端口：不会断开任何 PoE 设备。")
            if require_selection:
                reasons.append("请至少勾选一个拟断电端口。")
        if duplicates:
            warnings.append("重复勾选已自动去重：" + "、".join(duplicates))

        critical_selected = [
            {
                "id": pid,
                "name": self.ports[pid].name,
                "critical_note": self.ports[pid].critical_note,
            }
            for pid in valid_ids
            if self.ports[pid].critical
        ]
        for item in critical_selected:
            reasons.append(
                f"端口 {item['id']}（{item['name']}）是关键端口（{item['critical_note']}），"
                "按规程禁止断电；方案退回，交换机保持原供电。"
            )

        current_load = round(sum(p.negotiated_w for p in self.ports.values()), 2)
        selected_load = round(sum(self.ports[pid].negotiated_w for pid in valid_ids), 2)
        after_load = round(current_load - selected_load, 2)
        budget = round(float(budget_w), 2)
        headroom = round(budget - after_load, 2)

        if after_load > budget + 1e-9:
            reasons.append(
                f"按端口协商功率核算：断开所选端口后剩余负载 {after_load:.2f}W，"
                f"仍超过剩余电源预算 {budget:.2f}W（超出 {after_load - budget:.2f}W）；"
                "方案退回并保持原供电，请增加断电端口或据实调整预算。"
            )

        ok = not reasons
        if ok and valid_ids:
            summary = (
                f"方案可行：断开 {len(valid_ids)} 个端口（合计 {selected_load:.2f}W）后，"
                f"剩余协商负载 {after_load:.2f}W ≤ 预算 {budget:.2f}W，余量 {headroom:.2f}W；"
                "且未选中关键端口。"
            )
        elif ok:
            summary = "空方案：当前总负载未超过预算，无需断电。"
        else:
            summary = "方案未通过核算，未对交换机做任何改动。"

        return {
            "ok": ok,
            "summary": summary,
            "reasons": reasons,
            "warnings": warnings,
            "unique_ids": unique_ids,
            "valid_ids": valid_ids,
            "critical_selected": critical_selected,
            "budget_w": budget,
            "current_load_w": current_load,
            "selected_load_w": selected_load,
            "after_load_w": after_load,
            "headroom_w": headroom,
        }

    # --------------------------------------------------------------- 快照
    def _totals(self) -> dict[str, int | float]:
        total = round(sum(p.negotiated_w for p in self.ports.values()), 2)
        # off 之外的状态都视为“实际仍在供电/恢复中”，用于页面实际负载展示。
        active = round(
            sum(p.negotiated_w for p in self.ports.values() if p.status != "off"), 2
        )
        return {
            "total_negotiated_w": total,
            "active_load_w": active,
            "off_load_w": round(total - active, 2),
            "port_count": len(self.ports),
            "powered_count": sum(1 for p in self.ports.values() if p.status == "powered"),
            "off_count": sum(1 for p in self.ports.values() if p.status == "off"),
            "busy_count": sum(
                1 for p in self.ports.values() if p.status in ("shutting", "restoring")
            ),
            "error_count": sum(1 for p in self.ports.values() if p.status == "error"),
        }

    def snapshot(self) -> dict[str, Any]:
        run = self.run
        if self._resetting:
            phase = "resetting"
        else:
            phase = run.phase if run is not None else "idle"
        return {
            "server_time": _now(),
            "switch": self.switch,
            "phase": phase,
            "run": run.to_dict() if run is not None else None,
            "ports": [p.to_dict() for p in self.ports.values()],
            "totals": self._totals(),
            "logs": list(self.logs[-200:]),
            "sim_defaults": self.sim_defaults,
        }

    # ------------------------------------------------------- run 生命周期辅助
    def _run_is_current(self, run: Run) -> bool:
        """run 未被重置取消、且仍是引擎当前 run 时才允许改动端口/阶段。"""
        return not run.cancelled and self.run is run

    def _archive_run(self, run: Run) -> None:
        """保留 run 快照供 ``GET /api/runs/{run_id}`` 查询实际进度。"""
        self.history[run.run_id] = run
        while len(self.history) > self.HISTORY_LIMIT:
            oldest = min(self.history.values(), key=lambda r: r.started_at)
            del self.history[oldest.run_id]

    def get_run(self, run_id: str) -> Optional[Run]:
        run = self.run
        if run is not None and run.run_id == run_id:
            return run
        return self.history.get(run_id)

    async def _wait_for_reset(self) -> None:
        """重置期间到达的执行请求在此等待；超时则明确不受理。"""
        while self._resetting:
            event = self._reset_done
            if event is None:
                break
            try:
                await asyncio.wait_for(event.wait(), timeout=self.RESET_WAIT_TIMEOUT)
            except asyncio.TimeoutError as exc:
                raise ResetInProgress(
                    "演练正在重置，本次执行未被受理；请稍后重试（等待重置完成后再点击“执行断电”）。"
                ) from exc

    # ------------------------------------------------------------- 执行断电
    async def start_execution(
        self,
        *,
        budget_w: float,
        port_ids: list[str],
        delay_min: float,
        delay_max: float,
        restore_delay: float,
        fault_port_id: Optional[str],
        fault_mode: str,
    ) -> Run:
        # 重置期间到达的执行：先等待重置完成再继续下发；重置未完成则不受理。
        # 让出一次事件循环，确保已登记的取消/重置逻辑先推进。
        await self._wait_for_reset()

        if self.run is not None and self.run.phase in ("executing", "rolling_back"):
            raise BusyError("当前演练正在执行（断电或回滚中），请等待本次流程结束后再操作。")
        if self.run is not None and self.run.phase == "ready_remove":
            raise BusyError(
                "所选端口已全部确认断电并满足拆卸条件；请先“重置演练”开始下一轮。"
            )
        if self.run is not None:
            # 上一轮已结束（restored 等）：归档后再开始新一轮。
            self._archive_run(self.run)

        report = self.evaluate(budget_w, port_ids, require_selection=True)
        if not report["ok"]:
            raise PlanRejected(report)

        ids: list[str] = report["valid_ids"]
        fault = fault_port_id or None
        if fault is not None and fault not in ids:
            self.add_log(
                "warn",
                f"故障注入端口 {fault} 不在本次勾选列表中，本次按无故障执行。",
            )
            fault = None

        run = Run(
            run_id=uuid.uuid4().hex[:12],
            budget_w=float(budget_w),
            port_ids=ids,
            delay_min=float(delay_min),
            delay_max=float(delay_max),
            restore_delay=float(restore_delay),
            fault_port_id=fault,
            fault_mode=fault_mode,
        )
        self.run = run

        self.add_log(
            "info",
            f"演练 {run.run_id} 开始：预算 {run.budget_w:.2f}W，拟断电 {len(ids)} 个端口"
            f"（{'、'.join(ids)}）。",
        )
        self.add_log(
            "success",
            f"服务端核算通过：断电后剩余 {report['after_load_w']:.2f}W ≤ 预算 "
            f"{run.budget_w:.2f}W，余量 {report['headroom_w']:.2f}W；未选中关键端口。",
        )

        worker_tasks: list[asyncio.Task] = []
        for pid in ids:
            delay = (
                random.uniform(run.delay_min, run.delay_max)
                if run.delay_max > run.delay_min
                else run.delay_min
            )
            will_fail = pid == fault
            port = self.ports[pid]
            port.status = "shutting"
            port.message = f"断电指令已下发，模拟 {delay:.2f}s 延迟后生效"
            port.updated_at = _now()
            task = asyncio.create_task(
                self._shutdown_worker(run, pid, delay, will_fail)
            )
            run.tasks.add(task)
            worker_tasks.append(task)

        supervisor = asyncio.create_task(self._supervisor(run, worker_tasks))
        run.tasks.add(supervisor)

        fault_desc = (
            f"；故障注入：{fault}（{'超时无响应' if fault_mode == 'timeout' else '指令被拒'}）"
            if fault
            else "；无故障注入"
        )
        self.add_log(
            "info",
            f"已并发下发 {len(ids)} 路断电指令，单口延迟区间 "
            f"[{run.delay_min:.2f}, {run.delay_max:.2f}]s{fault_desc}。",
        )
        return run

    async def _shutdown_worker(
        self, run: Run, pid: str, delay: float, will_fail: bool
    ) -> dict[str, Any]:
        port = self.ports[pid]
        try:
            await asyncio.sleep(max(0.0, delay))
        except asyncio.CancelledError:
            if self._run_is_current(run):
                port.status = "powered"
                port.message = "断电作业随演练重置被取消，端口保持供电"
                port.updated_at = _now()
            raise

        # 旧演练迟到的断电作业：run 已被重置取消/替换时绝不改动端口。
        if not self._run_is_current(run):
            return {"port_id": pid, "result": "stale"}

        if will_fail:
            if run.fault_mode == "rejected":
                detail = "交换机拒绝断电指令（模拟失败）"
                msg = f"端口 {pid}（{port.name}）断电失败：{detail}，端口仍实际供电。"
            else:
                detail = "断电确认超时无响应（模拟失败）"
                msg = f"端口 {pid}（{port.name}）断电失败：{detail}，端口仍实际供电。"
            port.status = "error"
            port.message = "断电失败，仍在供电"
            port.updated_at = _now()
            run.failures.append(
                {"port_id": pid, "name": port.name, "mode": run.fault_mode,
                 "detail": detail, "at": _now()}
            )
            run.failure_summary = f"{pid} {port.name}：{detail}"
            self.add_log("error", msg)
            return {"port_id": pid, "result": "failed"}

        port.status = "off"
        port.message = "已确认断电，PoE 输出关闭"
        port.updated_at = _now()
        if pid not in run.off_confirmed:
            run.off_confirmed.append(pid)
        self.add_log(
            "success",
            f"端口 {pid}（{port.name}）已确认断电，协商功率 {port.negotiated_w:.2f}W "
            "已从实际负载中移除。",
        )
        return {"port_id": pid, "result": "off"}

    async def _supervisor(self, run: Run, worker_tasks: list[asyncio.Task]) -> None:
        results = await asyncio.gather(*worker_tasks, return_exceptions=True)
        if not self._run_is_current(run):
            return
        for result in results:
            if isinstance(result, BaseException):
                self.add_log("error", f"断电作业发生未预期异常：{result!r}")
                run.failures.append(
                    {"port_id": "unknown", "name": "-", "mode": "exception",
                     "detail": repr(result), "at": _now()}
                )

        if run.failures:
            await self._rollback(run)
            return

        # 拆卸提示以“实际状态”为准：所选端口必须全部确认断电，且实际剩余在供负载
        # 不超过预算。任一条件不满足都不得提示可拆，按失败回滚处理。
        not_off = [pid for pid in run.port_ids if self.ports[pid].status != "off"]
        active = self._totals()["active_load_w"]
        if not_off or active > run.budget_w + 1e-9:
            detail_parts: list[str] = []
            if not_off:
                detail_parts.append(
                    "所选端口未全部确认断电（" + "、".join(not_off) + "）"
                )
            if active > run.budget_w + 1e-9:
                detail_parts.append(
                    f"实际剩余在供负载 {active:.2f}W > 预算 {run.budget_w:.2f}W"
                )
            detail = "；".join(detail_parts)
            run.failures.append(
                {"port_id": "unknown", "name": "-",
                 "mode": "post_check", "detail": detail, "at": _now()}
            )
            run.failure_summary = detail
            self.add_log("error", f"拆卸条件未满足：{detail}；不得拆卸电源，启动整体回滚。")
            await self._rollback(run)
            return

        run.phase = "ready_remove"
        run.finished_at = _now()
        self.add_log(
            "success",
            f"全部 {len(run.port_ids)} 个所选端口均已确认断电；页面实际在供负载 "
            f"{active:.2f}W ≤ 剩余电源预算 {run.budget_w:.2f}W。",
        )
        self.add_log(
            "success",
            "拆卸条件满足：所选端口全部确认断电，现在可以拆卸故障电源 PSU1。"
            "更换完成前请勿恢复这些端口。",
        )

    # ------------------------------------------------------------- 失败回滚
    async def _rollback(self, run: Run) -> None:
        if not self._run_is_current(run):
            return
        run.phase = "rolling_back"
        failed_ids = [f["port_id"] for f in run.failures if f.get("port_id") in self.ports]
        self.add_log(
            "warn",
            f"检测到断电失败（{'、'.join(failed_ids) if failed_ids else '未知端口'}），"
            "启动整体回滚：已断电的端口、以及延迟较晚才断电的端口都要恢复供电；"
            "回滚完成前重试入口保持锁定。",
        )

        # 所有断电作业均已在 supervisor 中落定，off 集合同时包含“先断”和“晚断”的端口。
        off_ids = [pid for pid in run.port_ids if self.ports[pid].status == "off"]
        error_ids = [pid for pid in run.port_ids if self.ports[pid].status == "error"]
        if off_ids:
            self.add_log(
                "info",
                f"回滚清单：{len(off_ids)} 个端口已断电（{'、'.join(off_ids)}），"
                f"将逐口恢复；失败端口（{'、'.join(error_ids) if error_ids else '无'}）"
                "断电未生效，本就保持供电。",
            )
        else:
            self.add_log(
                "info",
                f"回滚清单：没有端口处于断电状态；失败端口"
                f"（{'、'.join(error_ids) if error_ids else '无'}）保持供电。",
            )

        restore_tasks: list[asyncio.Task] = []
        for pid in off_ids:
            delay = max(0.0, run.restore_delay) * (0.7 + 0.6 * random.random())
            task = asyncio.create_task(self._restore_worker(run, pid, delay))
            run.tasks.add(task)
            restore_tasks.append(task)

        if restore_tasks:
            await asyncio.gather(*restore_tasks, return_exceptions=True)
        if not self._run_is_current(run):
            return

        # 兜底 sweep：回滚结束后所选端口都应处于“实际供电中”。
        # 断电失败的端口本就未断电（error 仅表示断电动作失败），这里归一化为 powered；
        # 失败事实保留在 run.failures 与事件日志中供页面展示。
        for pid in run.port_ids:
            port = self.ports[pid]
            if port.status == "error":
                port.status = "powered"
                port.message = "断电未生效，回滚后确认供电正常"
                port.updated_at = _now()
            elif port.status != "powered":
                port.status = "powered"
                port.message = "已恢复供电"
                port.updated_at = _now()
                if pid not in run.restored_ports:
                    run.restored_ports.append(pid)

        run.phase = "restored"
        run.finished_at = _now()
        active = self._totals()["active_load_w"]
        self.add_log(
            "success",
            f"回滚完成：{len(run.restored_ports)} 个断电端口已全部恢复，所选端口均为实际供电中"
            f"（当前在供负载 {active:.2f}W，回到演练前水平）。",
        )
        self.add_log(
            "info",
            "重试已解锁：可调整勾选/预算，或把故障注入改为“无故障”，重新校验后再次执行。",
        )

    async def _restore_worker(self, run: Run, pid: str, delay: float) -> None:
        if not self._run_is_current(run):
            return
        port = self.ports[pid]
        port.status = "restoring"
        port.message = f"恢复供电指令已下发，模拟 {delay:.2f}s 后恢复"
        port.updated_at = _now()
        self.add_log(f"info", f"端口 {pid}（{port.name}）开始恢复供电（模拟延迟 {delay:.2f}s）。")
        try:
            await asyncio.sleep(max(0.0, delay))
        except asyncio.CancelledError:
            if self._run_is_current(run):
                port.status = "powered"
                port.message = "恢复作业随演练重置被取消，端口保持供电"
                port.updated_at = _now()
            raise
        # 旧演练迟到的恢复作业同样不得改动端口。
        if not self._run_is_current(run):
            return
        port.status = "powered"
        port.message = "供电正常（回滚恢复完成）"
        port.updated_at = _now()
        if pid not in run.restored_ports:
            run.restored_ports.append(pid)
        self.add_log("success", f"端口 {pid}（{port.name}）已恢复供电，页面实际状态：供电中。")

    # ---------------------------------------------------------------- 重置
    async def reset(self) -> dict[str, Any]:
        """取消未完成作业并把全部端口恢复到初始供电状态（用于开始下一轮演练）。

        交接保证：
        * 先置 ``_resetting`` 并标旧 run ``cancelled``，再取消/等待旧作业全部落定；
          旧作业在触碰端口前都会检查自己是否仍是当前 run，因此迟到作业无效。
        * 重置期间到达的 ``start_execution`` 在 ``_wait_for_reset`` 上等待，
          重置完成后才真正下发，回执的 run_id 可查到实际进度。
        * 仅当旧作业全部结束后才把端口统一归一化为 powered 并清空 ``self.run``，
          因此重置成功返回时全部端口必定已恢复供电。
        """
        # 已有重置在进行：等待它完成即可（幂等）。
        while self._resetting:
            event = self._reset_done
            if event is None:
                break
            await event.wait()

        self._resetting = True
        self._reset_done = asyncio.Event()
        try:
            run = self.run
            if run is not None:
                # 只把仍在途的 run 标记为“取消”；已完成的 run 保留真实阶段。
                if run.phase in ("executing", "rolling_back"):
                    run.cancelled = True
                    run.cancelled_at = _now()
                    tasks = list(run.tasks)
                    for task in tasks:
                        task.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)
                    run.phase = "cancelled"
                else:
                    tasks = list(run.tasks)
                    for task in tasks:
                        task.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)
                self._archive_run(run)

            # 旧作业已全部落定且不会再生效，此时归一化端口是最终状态。
            for port in self.ports.values():
                port.status = "powered"
                port.message = "供电正常（演练已重置）"
                port.updated_at = _now()
            self.run = None
            self.add_log("info", "演练已重置：未完成作业已取消，全部端口恢复初始供电状态。")
        finally:
            self._resetting = False
            event = self._reset_done
            self._reset_done = None
            if event is not None:
                event.set()
        # finally 已清掉 resetting 标志，返回的快照阶段为 idle。
        return self.snapshot()

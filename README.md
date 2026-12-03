# PoE 交换机换电源 · 功率核验演练台

接入交换机要更换一只电源（PSU1 故障），网管需要先确认剩余电源（PSU2）带得动剩下的 PoE 设备。
本项目用 **FastAPI + 原生前端 + Docker Compose** 实现一个可交互演练页：

- 填写剩余电源的功率预算，勾选要断电的端口；
- 按每个端口的 **PoE 协商功率** 核算（不是 PoE 等级上限）；
- 选中门禁等关键端口，或断完仍超预算 → 方案退回，**保持原供电**；
- 样例交换机可模拟端口断电延迟与断电失败（超时 / 指令被拒，可指定故障端口）；
- 页面每 0.5s 轮询并显示每个端口的**实际供电状态**与事件日志；
- 所选端口全部确认断电后才提示「可以拆卸 PSU1」；
- 断电失败时，已断和延迟较晚才断的端口**全部回滚恢复**，回滚完成前重试被服务端锁定（HTTP 409），恢复后才可重试。
- 重置与执行可来自两个页面：**重置期间受理的执行会等重置完成后再下发**，回执的演练号可查实际进度；
  重置不成功受理则明确提示稍后重试；旧演练迟到的断电/恢复作业不会在重置后改动端口。

---

## 一、需求与实现对照

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| FastAPI 演练页 | `app/main.py`、`app/static/` | 单页应用，`GET /` 返回页面，`/docs` 自动 API 文档 |
| 填写剩余电源功率预算 | `app/static/index.html`（`#budgetInput`）、`app/models.py` | 正数校验；快捷预算 45/60/75/100W；预算随请求提交、服务端复算 |
| 勾选要断电的端口 | `index.html` 端口勾选表 + `app/static/app.js` | 10 个样例端口，含协商功率、位置、设备类型、关键标记 |
| 按端口协商功率核算 | `app/engine.py::DrillEngine.evaluate` | `剩余负载 = Σ全部端口协商功率 − Σ所选端口协商功率`；报告含当前/所选/剩余/余量 |
| 选中门禁等关键端口 → 退回并保持原供电 | `evaluate` 关键端口规则；`POST /api/plan/validate`、`POST /api/execute` | 关键端口为 `Gi1/0/1`、`Gi1/0/2`（东门/西门门禁控制器）；校验为纯函数，不触碰端口状态；执行时再权威复算，拒绝返回 400 `PLAN_REJECTED` |
| 断完仍超预算 → 退回 | `evaluate` 预算规则（`after > budget`） | 拒绝原因含超出瓦数；任何失败都不改变供电状态 |
| 模拟端口断电延迟 | `engine.py::_shutdown_worker` | 每端口延迟在 `delay_min~delay_max` 内随机（默认 0.3~1.2s），状态经历 `shutting → off`，页面可见陆续断电 |
| 模拟断电失败 | `ExecuteIn.fault_port_id / fault_mode` | 可指定一个选中端口必然失败：`timeout`（确认超时）或 `rejected`（指令被拒）；失败端口状态 `error` 且实际仍供电 |
| 页面显示实际供电状态 | `GET /api/state` + `app.js` 轮询渲染 | 每端口 5 态：供电中 / 断电延迟中 / 已确认断电 / 断电失败·仍供电 / 恢复供电中；右侧状态卡片 + 左侧行内状态 + 汇总条 + 日志 |
| 所选端口都确认断电才提示可拆 | `engine.py::_supervisor` → `phase=ready_remove` | 仅当全部 worker 成功落定才进入 `ready_remove`，横幅出现「可以拆卸故障电源 PSU1」 |
| 失败后已断和晚些才断的端口都要恢复 | `engine.py::_rollback` | supervisor 先 `gather` 全部断电作业（含延迟最长、最晚生效的端口），再对所有 `off` 端口并发执行恢复；兜底 sweep 保证所选端口全部回到 `powered` |
| 恢复后才可重试 | 运行阶段机 + `start_execution` 守卫 | `executing/rolling_back/ready_remove` 期间执行返回 409 `RUN_BUSY`；回滚结束 `phase=restored` 后才接受新执行；前端按钮与横幅重试同样按阶段门控 |
| 重置/执行交接 | `engine.py::reset`、`_wait_for_reset`、`_run_is_current`；`GET /api/runs/{run_id}` | 重置期间受理的执行等重置完成再下发且回执号可查进度；不受理则 409 `RESET_IN_PROGRESS` 提示稍后重试；重置返回时全部端口已供电；旧演练迟到作业不生效 |
| 实际状态才提示可拆 | `engine.py::_supervisor` 收尾复核 | 仅当所选端口**实际**全部 `off` 且实际剩余在供负载 ≤ 预算才进入 `ready_remove`，否则按失败回滚 |
| Docker Compose 启动网页 | `Dockerfile`、`docker-compose.yml` | `docker compose up --build`，宿主 8000 端口（可用 `HOST_PORT` 覆盖），带健康检查 |
| 交付前核对并自测 | `tests/`、`scripts/selftest.py`、`docs/selftest-run.txt` | 17 项 pytest + 42 项 live HTTP 端到端 + jsdom 前端冒烟，全部通过（见第六节） |

---

## 二、目录结构

```
/workspace
├── Dockerfile                  # python:3.12-slim + 固定依赖，CMD 启动 uvicorn:8000
├── docker-compose.yml          # 一键启动（端口 ${HOST_PORT:-8000}:8000 + healthcheck）
├── requirements.txt            # 运行时依赖（已按实测版本固定）
├── .dockerignore / .gitignore
├── app/
│   ├── main.py                 # FastAPI 路由：/、/api/health、/api/state、/api/ports、
│   │                           #   /api/plan/validate、/api/execute、/api/runs/{run_id}、/api/reset
│   ├── models.py               # Pydantic 入参校验（预算>0、延迟区间、故障端口空值归一）
│   ├── engine.py               # 样例交换机台账 + 核算规则 + 异步演练状态机/回滚
│   └── static/
│       ├── index.html          # 演练页结构（中文运维话术）
│       ├── styles.css          # 响应式深色日志/状态主题，无外部 CDN
│       └── app.js              # 轮询、勾选、校验/执行、场景按钮、日志渲染（原生 JS）
├── tests/test_drill.py         # 17 项 pytest（TestClient，覆盖规则、状态机与重置/执行交接）
├── scripts/selftest.py         # 42 项标准库端到端自测（打运行中的服务）
├── scripts/run-dev.sh          # 无 Docker 时一键建 venv、装依赖并启动
└── docs/selftest-run.txt       # 最近一次 live 自测完整输出（42/42）
```

## 三、快速启动

### 方式 A：Docker Compose（交付约定方式）

```bash
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:8000
# 若 8000 被占用：HOST_PORT=8010 docker compose up --build
```

容器内服务：`uvicorn app.main:app --host 0.0.0.0 --port 8000`；
Compose 健康检查每 5s 访问 `/api/health`。API 交互文档：<http://localhost:8000/docs>。

### 方式 B：本地 Python 直接运行（无 Docker 时）

```bash
cd /workspace
./scripts/run-dev.sh                 # 自动创建 .venv、安装依赖并启动（默认 :8000）
# 或手动：
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> 本交付沙箱的系统 Python 为 3.11.2 且无 pip，自测时在 `/tmp` 建 venv 安装了
> `fastapi==0.165.0 / uvicorn[standard]==0.55.0 / pydantic==2.14.4`（与 `requirements.txt` 一致），
> 并以与 Dockerfile 完全相同的 uvicorn 命令实测通过。

## 四、页面操作与内置快速场景

1. **① 填预算**：默认 75W（样例交换机 10 个在线 PoE 端口协商总负载 82.25W）。
2. **② 勾端口**：默认勾选 `Gi1/0/3` 大厅高清球机（18.00W）。勾选行实时显示本地预估与实际状态。
3. **③ 模拟参数**：可调断电/恢复延迟区间，选择故障注入端口与故障类型。
4. 点 **校验方案**：服务端返回核算报告；通过后 **执行断电** 才会点亮。
5. 右侧实时状态卡 + 事件日志展示全过程；阶段横幅给出下一步动作。

四个一键场景：

- **✅ 成功路径**：预算 75W，仅断 `Gi1/0/3` → 剩余 64.25W ≤ 75W → 全断后提示可拆。
- **📉 超预算退回**：预算 40W，勾选 5 个小功率端口（合计 31.10W）→ 剩余 51.15W > 40W，拒绝。
- **🚫 选中门禁退回**：预算 90W，勾选 `Gi1/0/1` 东门门禁 → 关键端口规则拒绝（预算本身足够，专门验证关键端口闸门）。
- **⚠️ 失败回滚重试**：预算 75W，勾选 `Gi1/0/3/Gi1/0/4/Gi1/0/5`，注入 `Gi1/0/5` 超时失败
  → 其余端口陆续断电、失败端口报错 → 整体回滚恢复全部端口 → 徽标变「已恢复 · 可重试」
  → 横幅「以当前参数重新校验并执行」或把故障注入改为「无故障」后再走成功路径。

## 五、后端状态机与 API

### 阶段机（`GET /api/state` 的 `phase`）

```
idle ──execute(校验通过)──▶ executing ──全部成功且实际状态达标──▶ ready_remove（提示可拆；需 reset 开下一轮）
                                │
                                └─任一端口失败/实际状态不达标─▶ rolling_back ──恢复完成──▶ restored
                                                                             │
                                            （restored 允许再次 execute；idle 同理）
任意阶段 POST /api/reset ──取消在途作业并把全部端口归一化为 powered──▶ idle
```

- 端口运行态：`powered / shutting / off / error / restoring`；其中 `error` 表示断电动作失败、
  端口实际仍供电，回滚收尾时归一化为 `powered`，失败事实保留在 `run.failures` 与日志。
- 回滚语义：失败由监督协程在**所有**断电作业落定后触发，因此 `off` 集合同时包含
  「先断的端口」和「延迟较长、晚些才断的端口」；恢复阶段对它们逐一执行带延迟的恢复。
- **交接语义（重置 ↔ 执行）**：
  - 重置先置 `phase=resetting`、把旧 run 标记 `cancelled` 并取消/等待其全部作业，结束后才清空
    当前 run 并归一化端口；因此 `POST /api/reset` 返回的快照必然是「全部端口已供电、阶段 idle」。
  - 重置期间到达的 `POST /api/execute` 会等待重置完成后再真正下发；回执中的 `run_id` 一定对应
    一个已下发的演练，可用 `GET /api/runs/{run_id}` 查其实时进度（旧演练归档后也可查，阶段为 `cancelled`）。
  - 重置在 `RESET_WAIT_TIMEOUT`（默认 5s）内未完成时，执行**不受理**，返回
    `409 {"detail":{"code":"RESET_IN_PROGRESS","message":"…请稍后重试…","phase":"resetting"}}`。
  - 每个断电/恢复/监督协程在触碰端口前都会确认「自己仍是当前 run 且未被取消」，旧演练迟到的
    断电与恢复作业因此不可能在重置完成后改动端口。
- **可拆判定**：`ready_remove` 只在所选端口实际全部为 `off`、且实际剩余在供负载 ≤ 预算时成立；
  否则记录 `post_check` 失败并回滚，绝不提示拆卸电源。
- 并发闸门：`executing/rolling_back/resetting/ready_remove` 下 `POST /api/execute` 返回 409
  （`RUN_BUSY` 或 `RESET_IN_PROGRESS`）；方案不通过返回 `400 {"detail":{"code":"PLAN_REJECTED","report":{...}}}`；
  参数非法由 Pydantic 返回 422。

### API 一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 `{status:"ok"}`（Compose healthcheck 使用） |
| GET | `/api/state` | 完整快照：阶段、当前 run、10 端口实际状态、汇总负载、最近 200 条日志、模拟默认值 |
| GET | `/api/ports` | 端口台账 + 实时状态 + 汇总（轻量） |
| POST | `/api/plan/validate` | 入参 `{budget_w, port_ids}`；纯核算，返回 `ok/reasons/warnings/各项功率/关键端口`，不改状态 |
| POST | `/api/execute` | 入参在 validate 基础上增加 `delay_min/delay_max/restore_delay/fault_port_id/fault_mode`；服务端复算并启动异步演练，立即返回 `{ok,run_id,phase}` |
| GET | `/api/runs/{run_id}` | 按执行回执的演练号查询实际进度（`run`/`current`/所选端口状态）；已重置的旧演练归档可查（`phase=cancelled`），未知号 404 |
| POST | `/api/reset` | 取消在途任务、全部端口恢复初始供电，返回重置后快照 |

### 样例台账（协商功率，合计 82.25W）

| 端口 | 设备 | 协商 W | 关键 |
| --- | --- | --- | --- |
| Gi1/0/1 | 东门门禁控制器 | 6.50 | 是（门禁） |
| Gi1/0/2 | 西门门禁控制器 | 6.50 | 是（门禁） |
| Gi1/0/3 | 大厅高清球机 | 18.00 | — |
| Gi1/0/4 | 走廊半球摄像机 | 7.20 | — |
| Gi1/0/5 | 办公区 Wi-Fi 6 AP | 12.95 | — |
| Gi1/0/6 | 前台 IP 话机 | 6.30 | — |
| Gi1/0/7 | 会议室视频终端 | 8.50 | — |
| Gi1/0/8 | 仓库半球摄像机 | 7.00 | — |
| Gi1/0/9 | 弱电间接入交换机 | 3.80 | — |
| Gi1/0/10 | 茶水间半球摄像机 | 5.50 | — |

## 六、实测结果（交付前已执行）

测试环境：Linux 7.0（x86_64），Python 3.11.2 独立 venv，FastAPI 0.165.0 / Uvicorn 0.55.0 /
Pydantic 2.14.4 / pytest 9.2.0 / httpx 0.29.0；Node v22.23.4 + jsdom 24.1.3。

1. **静态检查**：`python -m compileall app tests scripts` 通过；`node --check app/static/app.js` 通过；
   `docker-compose.yml` 经 PyYAML 解析结构正确（服务 `poe-psu-drill`）。
2. **pytest 单元/状态机测试**：`python -m pytest tests/ -q` → **17 passed**
   （原有 12 项覆盖核算规则、关键端口/超预算退回、成功→可拆、409 锁、两种故障回滚与恢复后重试，
   新增 5 项：重置期间受理的执行延后下发且回执号可查进度、重置超时不受理返回
   `RESET_IN_PROGRESS` 并提示稍后重试、旧演练迟到断电/恢复作业不触碰端口、重置快照必为全供电 idle、未知演练号 404）。
3. **Live HTTP 端到端自测**：以与 Dockerfile 相同的命令启动 uvicorn（`--host 0.0.0.0 --port 8000`），
   运行 `python scripts/selftest.py http://127.0.0.1:8000` → **42 通过 / 0 失败**，
   完整输出留存于 [`docs/selftest-run.txt`](docs/selftest-run.txt)。覆盖页面 HTML/静态资源、
   全部核算分支、成功→可拆、409 锁、故障→回滚→恢复后重试、两种故障类型、重置，
   以及**交错操作**：先跑失败→恢复，再在另一路并发重置的同时执行已校验方案——放行时等重置完成再下发、
   回执号可查实际进度、旧演练迟到作业 1.6s 后仍未改动端口；不放行时返回 `RESET_IN_PROGRESS`。
   复核断言包括「新演练所选端口实际 `off`、实际剩余负载 75.05W ≤ 80W、旧演练端口仍 `powered`」。
4. **交错压力测试（脚本不在交付物内）**：12 组随机的 reset/execute 混发、每组 20 个请求，
   逐组校验终态自洽（`idle` 全供电 / `ready_remove` 所选端口全 `off` 且负载 ≤ 预算 / `restored` 全供电），
   全部通过、无未预期异常。
5. **前端运行时冒烟（jsdom 24.1.3 真实加载 index.html + app.js）**：**无未捕获异常/console.error**。
   验证 10 行勾选表与 10 张状态卡渲染；`resetting` 阶段徽标显示「重置中」、执行按钮禁用、横幅为警示色且提示重置中；
   `restored` 后可再次校验；服务端返回 `409 RESET_IN_PROGRESS` 时页面显示「重置尚未完成，本次执行未受理 / 请稍后重试」。
6. **服务日志**：整个测试过程 uvicorn 输出无 Traceback、无 500（400/409 为预期业务响应）；
   `/docs`、`/openapi.json` 与新增 `/api/runs/{run_id}` 均正常。

复跑命令：

```bash
# 后端测试（无需先起服务）
/tmp/poe-venv/bin/python -m pytest tests/ -q          # 或 .venv/bin/python -m pytest tests/ -q

# 起服务后跑 live 自测
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 &
.venv/bin/python scripts/selftest.py http://127.0.0.1:8000
```

## 七、未完成项 / 已知限制

1. **未在本沙箱实跑 Docker Compose**：该环境没有 `docker`/`podman` 二进制、没有
   `/var/run/docker.sock`，且当前用户无 sudo/root，因此无法在此执行 `docker compose up --build`。
   已做到：Compose YAML 解析校验通过；Dockerfile 为标准 `python:3.12-slim` 写法；
   镜像内安装的三个依赖已在同版本号下于 Python 3.11 环境安装并完成全部实测；
   容器启动命令与实测命令逐字一致。**建议在具备 Docker 的验收环境执行一次
   `docker compose up --build` 做最终确认**（预期健康检查通过、`http://localhost:8000` 可打开）。
2. 演练状态保存在 **FastAPI 进程内存**中（单实例设计）：容器重启即回到初始样例；
   未做持久化、多副本共享与用户鉴权/操作审计。定位为内网教学/演练工具。
3. 交换机为**仿真模型**：延迟是随机计时、失败由页面显式注入，未对接真实交换机的
   SNMP/SSH/Netconf，也没有随机故障概率与真实 PoE 功率读取；协商功率为内置样例台账。
4. 前端已通过 jsdom 级交互与控制台错误检查，但**未做真实浏览器（Chrome/Firefox）截图与
   跨浏览器/移动端真机验证**；CSS 已做响应式断点（1080px / 560px）。（本次修复仅对新增
   `resetting` 阶段做了 jsdom 级断言，未重跑完整四场景点选脚本。）
5. 已结束的 run 快照只在**进程内内存**保留最近 50 条（`GET /api/runs/{run_id}` 可查），
   容器重启即丢失；真实生产需持久化操作审计。
6. 重置等待中不受理的上限 `RESET_WAIT_TIMEOUT=5s` 为固定值，未做成可配置项；
   重置耗时若因真实设备显著变长，本地演练可调大该常量。
7. 按仓库约定，**未自动创建 git commit**；全部交付文件目前为工作区未跟踪/未提交状态，
   如需提交可告知，我会按规范在分支上提交并附 Co-Authored-By 行。

## 八、验收建议路径（人工）

`docker compose up --build` → 打开页面 → 点「🚫 选中门禁退回」看红色退回且状态不变 →
点「📉 超预算退回」看核算差额 → 点「✅ 成功路径」看逐口断电与绿色「可以拆卸 PSU1」→
重置 → 点「⚠️ 失败回滚重试」观察失败端口、陆续断电、全量恢复与重试解锁 →
把故障注入改「无故障」后再执行一次成功路径。

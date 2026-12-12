# 养老护理排班系统（安护排班）

面向单个养老护理站点的本地应用。老人和家属提交照护需求并查看进度，护工回应排班并记录服务，站点工作人员审核资料、处理排班和协调、核实服务结果。

## 🚀 启动站点

在 Windows PowerShell 中进入项目目录并运行启动脚本。

```powershell
Set-Location 'D:\Scheduling Agent\care-scheduling-system'
.\start.ps1
```

打开 [服务入口](http://127.0.0.1:8030/workflow)。站点只监听本机 `127.0.0.1`。如果端口被其他程序占用，可用 `.\start.ps1 -Port 8031`，并将下表地址中的端口改为 `8031`。停止站点可在启动窗口按 `Ctrl+C`。

启动脚本使用现有站点数据库 `app/data/fit_runs.sqlite3`，保留账号、申请、排班和服务记录。脚本优先使用 `.venv-cpsat`，其次是 `.venv`，最后使用系统 Python。再次运行时，脚本会替换同端口、同数据库的旧站点进程；端口由其他程序占用时会提示。

项目要求 Python 3.11 或以上。首次准备常规站点环境时，在根目录运行 `.\install-env.ps1`，脚本会创建或复用 `.venv` 并安装 `requirements.txt` 中的依赖。排班使用的 OR-Tools 也在该清单中。

### 启动冲突排班演示

双击项目根目录的 [启动冲突排班演示.cmd](启动冲突排班演示.cmd)。演示用当前站点代码及独立数据库，模拟陈阿姨和周伯伯同时需要李护工。排班会自动检测冲突并生成待审方案。打开页面后从候选框选择老人，查看原时段、护工、冲突原因和调整影响。

审核员可确认方案，送入正常的双方确认流程，也可以直接写退回原因（例如“陈阿姨原来的时间不能动”），再点“重新自动排班”。系统会排除已退回的安排，找不到新方案时保留任务供跟进。

启动窗口会显示完整网址和本次演示的数据目录。演示期间保留窗口，结束时按 `Ctrl+C`。每次启动都会创建新的合成个案。首次安装所需的 `.venv-coordination` 环境可参考 [本地合成演示包启动说明](文档/02_使用说明/本地合成演示包启动说明.md)。

## 👥 各角色从哪里进入

| 角色 | 页面 | 常用操作 |
| --- | --- | --- |
| 老人或家属 | [老人和家属入口](http://127.0.0.1:8030/workflow/elder) · [护理需求助手](http://127.0.0.1:8030/workflow/elder/agent) | 登录后选择服务对象，填表或用对话整理需求，提交审核，补充退回资料，查看进度和提交服务反馈。 |
| 护工 | [护工入口](http://127.0.0.1:8030/workflow/caregiver) | 提交个人资料，查看本人待确认排班与正式安排，接受或拒绝邀请，登记开始服务和完工。 |
| 站点工作人员 | [管理工作台](http://127.0.0.1:8030/workflow/admin) · [站点辅助受理](http://127.0.0.1:8030/workflow/admin/agent) · [协调工作台](http://127.0.0.1:8030/workflow/admin/coordination) | 审核申请与护工资格，处理待安排需求和变更，代录老人一方答复，核实服务完成情况及反馈。 |

## 🔄 从提交需求到服务归档

```mermaid
flowchart TD
    accTitle: 护理需求到服务归档
    accDescr: 老人或家属提交需求，站点审核后进入排班。双方同意且通过校验后形成正式安排，服务完成后由站点核实。

    request["提交需求"] --> review["站点审核"]
    review -->|退回补充| request
    review -->|通过| plan["匹配护工并生成排班建议"]
    plan -->|暂未找到安排| follow_up["核对条件或处理需求变更"]
    follow_up -->|资料更新后重新计算| plan
    plan -->|有可用建议| consent["记录老人一方和护工答复"]
    consent -->|双方明确同意且排班校验通过| assignment["锁定正式安排"]
    assignment --> delivery["登记开始和完工"]
    delivery --> closure["核实完成情况、处理反馈并归档"]
```

1. **提交和审核。** 护理需求助手保存对话和草稿，帮助整理服务项目、时间、地点及需要核对的条件。用户补齐资料并明确提交后，申请进入站点审核。站点可退回原申请，补充后重新提交。需求记录和助手可查看进度，助手可核对上次提交的回执。
2. **匹配和排班。** 常用需求审核流程在通过后自动计算匹配和排班建议。系统根据已审核的服务项目、资格、语言及其他必要条件查找人选，再校验可用时间、工时与休息、通勤和已有安排等约束。站点可修正服务地点、补充通勤资料，再重新计算。暂未找到安排的需求可继续人工处理。
3. **确认和重排。** 草案供双方答复。护工用本人账号回应，老人或有效代理的答复由工作人员核实后代录。收到双方明确同意后，系统还会校验当前资源是否冲突，再锁定正式安排。未开始的正式安排可以局部重排，原安排保留至替代方案确认并锁定。
4. **履约和反馈。** 护工登记开始与完工，站点核实老人或有效代理对完成情况的答复。未收到答复、有异议或未完成的记录进入跟进。核查并发布的反馈可用于后续匹配。已完成或已结案的记录可在归档中查阅。

## ⚙️ 模型与需求协调

- **护理需求助手。** 模型配置示例在 [config/agent.example.json](config/agent.example.json)。服务端从 `config/agent.local.json` 和 `CARE_AGENT_*` 环境变量读取配置，支持 DeepSeek 和 OpenAI 兼容接口。密钥只填写在本机配置或环境变量中。未配置模型或模型暂时不可用时，可手动补全草稿。
- **普通站点的协调。** 工作人员可在协调工作台发起个案并转人工处理。家属或工作人员可针对已有需求提交变更，站点审核通过后，系统按新条件重新计算。
- **自动协调演示。** `start.ps1` 启动的常规站点只运行常规业务后台任务。要启用使用真实模型的协调工作器，需在锁定依赖环境中单独运行 `fit_model.server`，传入 `--coordination-demo`、明确的每日调用上限 `--coordination-daily-calls`，以及 `--db` 指定的合成站点数据库。数据库需位于 `audit/` 或 `app/artifacts/`，并已标记为合成站点。使用模拟模型的独立演示可按 [本地合成演示包启动说明](文档/02_使用说明/本地合成演示包启动说明.md) 操作。

## 🗂️ 代码、数据和文档

后端由 Python 本地 HTTP 服务和 SQLite 组成，前端 HTML、JavaScript 和 CSS 随服务直接提供。

| 路径 | 内容 |
| --- | --- |
| [server.py](app/fit_model/server.py) · [workflow.py](app/fit_model/workflow.py) | 服务入口、后台任务和业务流程组装。 |
| [frontend/](app/fit_model/frontend/) · [web/](app/fit_model/web/) | 角色页面、公共表单、静态资源和接口路由。 |
| [admission/](app/fit_model/admission/) · [matching/](app/fit_model/matching/) · [planner/](app/fit_model/planner/) · [travel/](app/fit_model/travel/) | 审核与档案、人选匹配、排班与确认、服务地点与路程。 |
| [agent/](app/fit_model/agent/) · [coordination/](app/fit_model/coordination/) · [delivery/](app/fit_model/delivery/) | 需求助手、协调与需求变更、履约与反馈。 |
| [core/](app/fit_model/core/) · [migrations/](app/fit_model/migrations/) | 账号权限、事务和数据库升级。 |
| `app/data/fit_runs.sqlite3` · `audit/` · `app/artifacts/` | 原站点数据库、测试输出与备份、隔离演示及临时产物。 |

操作和演示见 [使用说明](文档/02_使用说明/)，技术方案见 [架构与方案](文档/01_架构与方案/)，近期核对项见 [前端按钮与后端功能排查清单](文档/03_测试与验收报告/前端按钮与后端功能排查清单_20261125.md)。[文档导航](文档导航.html) 中有部分历史条目，需要相应归档文件才可打开。

## 🧪 运行现有测试

复测前，将本地归档目录 `trash/20261208-test-files/app/tests` 复制回 `app/tests`，再在项目根目录运行测试脚本。

```powershell
.\run-tests.ps1 -NoOpen
```

脚本从 `app/tests/` 收集当前 Python 测试。测试环境需要 pytest、OR-Tools、LangGraph 的 SQLite 检查点依赖及 LangSmith。可在 Windows Python 3.12 环境中安装 [锁定依赖](requirements-p0-win-py312.lock)。

执行后，每次结果写入 `audit/test-runs/`，最新中文网页报告写入 `文档/03_测试与验收报告/最新回归测试报告.html`。脚本的覆盖范围以本次实际收集的测试为准。

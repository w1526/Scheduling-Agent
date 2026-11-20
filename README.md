# Scheduling-Agent

智能照护排班智能体

面向养老护理站点的排班系统，包含护理需求受理、护工匹配、排班协调、服务记录和反馈。

## 在 Windows 上启动

安装 Python 3.11 或以上版本，在仓库根目录使用 PowerShell 执行：

```powershell
.\install-env.ps1
.\start.ps1
```

启动后打开[排班系统服务入口](http://127.0.0.1:8030/workflow)。全新检出首次启动会在 `app/data/` 创建本地 SQLite 数据库，可在登录页初始化站点管理员。

如需接入需求助手的模型，将 `config/agent.example.json` 复制为 `config/agent.local.json`，按实际接入填写模型配置。

## 示例和测试

在仓库根目录运行以下命令，分别使用合成示例检查照护匹配和执行 Python 测试：

```powershell
Push-Location app
..\.venv\Scripts\python.exe -m fit_model examples/t1.json
..\.venv\Scripts\python.exe -m pytest
Pop-Location
```

在 Windows x64 上使用 Python 3.12 时，可在同一虚拟环境中执行 `.\.venv\Scripts\python.exe -m pip install -r requirements-p0-win-py312.lock`，安装完整回归测试所需的依赖。

`app/fit_model/` 存放应用、数据库迁移和前端资源。`app/examples/` 存放合成示例。`app/tests/` 存放自动化测试。

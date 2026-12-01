# AutoArkKnights

面向《明日方舟》（MAA + MuMu 12 ADB + PRTS 作业站）并预留多游戏插件扩展的 **通用游戏自动化 MCP Server**（同时保留独立 OneBot v11 QQ 机器人模式）。

推荐配合 **DSH（DeepSeek Harness）+ `dsh-onebot`** 使用：由 DSH 负责强 Agent 大脑、联网搜索、上下文压缩、记忆与 QQ 对话，由 `AutoArkKnights` 作为本地 **MCP Server** 提供 17 个安全、稳定、带视觉截图和原生 OCR 坐标的游戏操控工具。

## 架构总览（推荐：DSH + MCP Server）

```mermaid
flowchart LR
    QQ["QQ 客户端（手机 / PC）"] <--> OneBot["NapCat / Lagrange / LLOneBot"]
    OneBot <--> DSH["DSH (DeepSeek Harness)\n大脑 Agent + dsh-onebot + 联网/记忆"]
    DSH <== "MCP Protocol\n(stdio / streamable-http)\n文字 + 原生 ImageContent 截图" ==> MCP["AutoArkKnights MCP Server\n(autoarkknights mcp)"]
    MCP --> Registry["ToolRegistry (17 Tools) + TaskManager"]
    Registry --> ADB["ADBController + WinRT OCR\n截屏 / 0~1000 网格 / 文字坐标 / 点击滑动"]
    Registry --> MuMu["MuMuController\nMuMu 12 启停 + MAA.exe 冲突检测"]
    Registry --> MaaCore["MaaCoreEngine\nMaaCore.dll 直连 + task_wait 闭环"]
    Registry --> MaaCfg["MaaConfigManager / MaaLogReader\ngui.new.json 原子改配 + 日志诊断"]
    Registry --> PRTS["PRTSCopilotClient\n作业搜索 / 下载 / stages.json 映射"]
```

> 同时保留独立的一体化运行模式（`python -m autoarkknights serve`），无需外部 Agent 也能直接作为轻量 OneBot v11 QQ 机器人运行。

---

## 内置 17 个 MCP 工具一览

| 分类 | 工具名 | 核心能力 |
|---|---|---|
| **模拟器与视觉** | `emulator_status` / `emulator_start` | 检查与启动 MuMu 12、ADB 状态、前台包名及 `MAA.exe` 占用检测 |
| **屏幕操控与识图** | `screen_capture` / `screen_tap` / `screen_swipe` / `screen_keyevent` | 截屏（返回 MCP 原生图片 + 本地 PNG 路径）、`0~1000` 网格、**Windows 原生 OCR 按钮坐标**、精准点击/滑动/按键 |
| **MAA 配置与日志** | `arknights_get_config` / `arknights_update_tasks` / `arknights_read_logs` | 读取与原子修改 `gui.new.json`（自动 `.bak` 备份）、读取 `gui.log`/`asst.log` 自动诊断报错 |
| **PRTS 作业站** | `arknights_search_copilot` / `arknights_download_copilot` | 本地 `stages.json` 关卡代号自动映射、搜索高评分作业、UTF-8 无 BOM 校验下载 |
| **MAA Core 挂机** | `arknights_run_copilot` / `arknights_run_daily` | `ctypes` 直连 `MaaCore.dll` 后台执行抄作业或日常任务链（带 `MAA.exe` 互斥保护） |
| **长程任务闭环** | `task_status` / `task_wait` / `task_stop` | 分段等待后台任务结束并**自动附带结算截图**供 Agent 判胜负/续下一关，随时可 `AsstStop` 刹停 |
| **时间与计划任务** | `system_time_and_schedule` | 精确本地时间 + 只读查询 Windows 计划任务（如「定时启动MAA」）下次触发倒计时 |

---

## 快速部署（Windows 挂机物理机）

### 1. 安装项目

要求 Python 3.11+：

```powershell
cd C:\WorkSpace\AutoArkKnights
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
```

### 2. 准备 `config.yaml`

```powershell
Copy-Item config.example.yaml config.yaml
```

若仅作为 **MCP Server 挂载到 DSH / AstrBot / Claude Code / Codex**，你**只需配置 `emulator` 和 `arknights` 路径**（无需填写 `llm` 和 `onebot`）：
- `emulator.mumu_manager_path` / `mumu_main_path` / `adb_path` / `adb_address` / `arknights_package`
- `arknights.maa_dir`（如 `D:\MAA`）

运行一键自检确认全部路径正确：

```powershell
python -m autoarkknights check -c config.yaml
```

---

## 接入 DSH（DeepSeek Harness）

完整配置模板见：
- `integrations/dsh/cordis.patch.mcp.example.yml`
- `integrations/dsh/dsh_arknights_prompt.md`（建议加入 DSH 的 System Prompt / AGENTS.md，显著提升连续推图成功率）

### 方式 A：本机同机部署（`stdio`，推荐）

在你的 DSH profile 的 `cordis.patch.yml` 中加入 `@deepseek-ai/dsh-mcp-client`：

```yaml
- insert:
    - id: mcp-autoarkknights
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: autoarkknights
        transport: stdio
        command: 'C:\WorkSpace\AutoArkKnights\.venv\Scripts\python.exe'
        args:
          - '-m'
          - 'autoarkknights'
          - 'mcp'
          - '-c'
          - 'C:\WorkSpace\AutoArkKnights\config.yaml'
        env:
          PYTHONPATH: 'C:\WorkSpace\AutoArkKnights\src'
```

### 方式 B：分离/跨机部署（`streamable-http`）

1. 在 Windows 挂机物理机启动 HTTP MCP Server：
   ```powershell
   python -m autoarkknights mcp -c config.yaml --transport http --host 0.0.0.0 --port 8765 --token YOUR_SECRET_TOKEN
   ```
2. 在 DSH 侧配置 `transport: streamable-http`，URL 指向 `http://<物理机IP>:8765/mcp`，并带上 `Authorization: Bearer YOUR_SECRET_TOKEN`。

> 通用兼容性：同一个 `autoarkknights mcp` 命令同样可直接挂载到 **AstrBot**、**Codex CLI**、**Claude Code**、**Cursor** 等任何标准 MCP 客户端！

---

## 备用模式：独立 OneBot v11 QQ 机器人 / 本地 CLI

如果不想额外部署 DSH，也可以直接用内置轻量多模态 Agent 运行：

```powershell
Copy-Item .env.example .env
# 填入 LLM_API_KEY 与 ONEBOT_ACCESS_TOKEN，并在 config.yaml 设置 onebot.allowed_users

# 本地终端试聊（无模拟器可加 --mock）
python -m autoarkknights cli -c config.yaml --mock

# 启动内置 OneBot v11 反向 WebSocket 服务（ws://127.0.0.1:8080/onebot/v11/ws）
python -m autoarkknights serve -c config.yaml
```

---

## 扩展其他游戏插件

继承 `src/autoarkknights/games/base.py` 中的 `GamePlugin` 并在 `build_application()` 注册，新增的工具会**自动同步出现在 MCP Server、独立 OneBot 机器人与本地 CLI** 中，无需重复适配。

## 运行测试

```powershell
python -c "import sys, unittest; sys.path.insert(0, 'src'); res = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover('tests')); sys.exit(0 if res.wasSuccessful() else 1)"
```

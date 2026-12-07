# MochiPaw × DeepSeek Harness (DSH) 接入指南

本目录提供 **DeepSeek Harness (DSH)** 接入 MochiPaw MCP Server 的最新配置模板与提示词指南（已按 MochiPaw 精简后的 **14 个核心工具** 与完整培养规划 / MAA 干员养成能力同步更新）。

---

## 1. 前置准备

1. **完成 Python 环境与 `config.yaml` 配置**（仓库根目录，要求 Python 3.11+）：
   ```powershell
   Copy-Item config.example.yaml config.yaml
   ```
   按本机环境填写 `emulator`、`arknights.maa_dir`；若需要使用「干员培养规划 / 实时仓库算料」，建议在 `arknights` 下配置长期有效的鹰角通行证凭证 `skland_hg_token`（或 `skland_cred`）与 `skland_channel: "auto"`（凭证仅留本机 `config.yaml` 或 `.env`，切勿提交 Git）。
2. **执行环境自检**，确认 14 个核心工具已就绪：
   ```powershell
   .\.venv\Scripts\python.exe -m mochipaw check -c config.yaml
   ```
   预期会看到 `arknights` 插件及全部 **14 个核心工具**（无模拟器调试可追加 `--mock`）。

---

## 2. 在 DSH 中挂载 MochiPaw MCP

将 [cordis.patch.mcp.example.yml](cordis.patch.mcp.example.yml) 中的对应配置加入你的 DSH profile 的 `cordis.patch.yml`（例如 `C:\Users\<用户名>\.dsh\profiles\web\cordis.patch.yml`）。按实际部署形态三选一：

| 挂载方式 | 适用场景 | 暴露工具数 | 核心特点 |
|---|---|---|---|
| **方式 A：`stdio`（默认）** | 本机只跑 DSH（不跑 `agy-qq`） | 14 个核心工具 | 由 DSH 按需自动拉起并托管 `mochipaw mcp` 子进程，开箱即用 |
| **方式 B1：`streamable-http` 复用 `agy-qq`** | 同机已常驻运行 `mochipaw agy-qq` | 15 个（14 核心 + `qq_send_image`） | **推荐同机双端共存使用**：直接连接 `http://127.0.0.1:8765/mcp`，与 QQ 端共享 `TaskManager` 后台锁及各项缓存，避免多进程抢模拟器 |
| **方式 B2：独立 HTTP / 跨机** | 挂机机与 DSH 不在同一台机器 | 14 个核心工具 | 在挂机机先运行 `scripts\start_mcp_http.bat`（建议设置 `MCP_AUTH_TOKEN`），再让 DSH 远程连接 |

---

## 3. 提示词配置

1. **自动注入（免配置）**：DSH 在执行 MCP `initialize` 握手时，会自动读取 MochiPaw 提供的精简 `instructions`。
2. **完整操作规范（推荐）**：将 [dsh_arknights_prompt.md](dsh_arknights_prompt.md) 的内容加入你的 DSH System Prompt / `AGENTS.md` / Skill，可让模型掌握 OCR-first 策略、PRTS 活动消歧、14 工具速查表与 MAA「干员养成」顺序语义。

---

## 4. 启动与冒烟测试

若使用内置便捷脚本启动 DSH Web：

```powershell
scripts\start_dsh_web.bat
```

启动后可以先让 DSH 试跑几句常见指令验证连通性：

- **巡检与防撞车**：「帮我查一下模拟器和定时任务状态」→ 应调用 `mcp__mochipaw__emulator_control(action="status")`。
- **干员培养推荐**：「拉一下森空岛看看我下一位优先练谁」→ 应调用 `mcp__mochipaw__arknights_training_recommend`。
- **读取 / 同步 MAA 干员养成**：「看一下 MAA 干员养成里现在排了谁，把培养清单同步置顶过去」→ 应调用 `mcp__mochipaw__arknights_maa_config(action="get" / "update")`。
- **后台等待跟进**：「帮我抄 DS-1 的作业」→ 抄作业在后台运行，DSH 端应使用 `mcp__mochipaw__task_manage(action="wait")` 等待并汇报结算结果。

---

## 5. DSH (`mochipaw mcp`) 与 AGY (`mochipaw agy-qq`) 能力对比

| 能力维度 | DSH (`mochipaw mcp`) | AGY + QQ 桥接 (`mochipaw agy-qq`) |
|---|---|---|
| **14 个明日方舟核心 MCP 工具** | 完全一致 | 完全一致 |
| **本地日常 / 抄作业 / 培养规划 / MAA 改配置** | 完整支持 | 完整支持 |
| **后台长任务跟进方式** | 主动调用 `task_manage(action="wait")` 等待或查询 | 支持后台异步完成**反向主动唤醒 + QQ 推图** |
| **QQ C2C 流式对话 / `/model` 切人设 / `/update`** | 不包含（属 QQ 桥接层能力） | 原生支持 |

# MochiPaw 操作指南（可加入 DSH 的 System Prompt / AGENTS.md / Skill）

你可以通过 `mochipaw` MCP Server 操控《明日方舟》模拟器、MAA 与干员培养规划，全部工具前缀为 `mcp__mochipaw__`（具体名称取决于你在 DSH 中配置的 `serverName`）。

## 1. 先查状态再操作
- 动手前调一次 `emulator_control(action="status")`：
  - 同时确认 MuMu 12 与 ADB 已连接、前台是否已在明日方舟、`MAA.exe` 未占用；
  - 并同步获取本机精确时间与下一次 Windows 定时任务「定时启动MAA」倒计时。若临近定时触发（如不足 5 分钟），先等日常跑完再开活动作业。
- 模拟器未启动时调 `emulator_control(action="start")`；完成后可按需 `emulator_control(action="stop")`。

## 2. OCR 优先导航 + 按需看图
- 切关或找按钮时，优先调用 `screen_capture`（默认返回紧凑 OCR 文字与 `0~1000` 中心坐标，不塞图片；纯图标按钮再传 `include_image=True`）；
- 带文字按钮优先调 `screen_act(action="tap_text", text=...)`，无文字点选、滑动、系统返回分别用 `screen_act` 的 `tap` / `swipe` / `key`。

## 3. 全自动连续抄作业闭环（推 SS 活动标准流）
1. 调 `arknights_copilot(action="search", stage="OS-10")` 搜索高评分/高浏览作业。
2. 通过 OCR 确认已进入目标关卡准备界面（可见「开始行动」与关卡代号），直接调 `arknights_copilot(action="run", copilot_id=..., stage_label="OS-10", formation=True)` 启动后台任务，记下 `task_id`。
3. 在无反向回调的终端会话中调 `task_manage(action="wait", task_id=..., timeout_seconds=60, capture_screenshot=True)` 等待结束并核对结算 OCR（必要时看图）。

## 4. 日常、维护与干员培养规划
- 查挂机失败原因：`arknights_read_logs(only_errors=True)`。
- 查看或修改 MAA 日常勾选、刷图关卡与「干员养成」培养计划：`arknights_maa_config(action="get" | "update")`（`oper_progress` 参数可增删改/调序或同步培养清单）。
- 检查或热更 MAA 资源/本体：`arknights_maa_update(action="check" | "update")`。
- 立即跑日常：`arknights_run_daily`；随时中止：`task_manage(action="stop")`。
- 干员培养规划：第一段 `arknights_training_recommend` 确定培养优先级，第二段 `arknights_farming_plan` 自动直连森空岛拉取实时练度与仓库库存、算 5 段增量材料并直喂企鹅物流出合成与刷图方案。

# AutoArkKnights 操作指南（可加入 DSH 的 System Prompt / AGENTS.md / Skill）

你可以通过 `autoarkknights` MCP Server 操控《明日方舟》模拟器与 MAA，全部工具前缀为 `mcp__autoarkknights__`（具体名称取决于你在 DSH 中配置的 `serverName`）。

## 1. 先查状态再操作
- 动手前先调 `emulator_status` 和 `system_time_and_schedule`：
  - 确认 MuMu 12 与 ADB 已连接、前台是否已在明日方舟；
  - 确认桌面版 `MAA.exe` 未运行，并查看距离下一次 Windows 定时任务「定时启动MAA」还有几分钟。若临近定时触发（如不足 5 分钟），先等日常跑完再开活动作业，避免抢占模拟器。

## 2. 视觉导航 + OCR 精准点击
- 切关或找按钮时，优先调用 `screen_capture(draw_grid=True, include_ocr=True)`：
  - 工具会同时返回**带 `0~1000` 坐标网格的画面**和 **Windows 原生 OCR 识别出的所有按钮文字中心坐标 `(x, y)`**；
  - 优先直接使用 OCR 给出的归一化坐标调用 `screen_tap(x, y, normalized=True)`，命中率最高；
  - 找不到的关卡可用 `screen_swipe` 左右拖动活动地图后再截屏。

## 3. 全自动连续抄作业闭环（推 SS 活动标准流）
1. 调 `arknights_search_copilot(stage="OS-10")` 搜索高评分/高浏览作业（工具会自动用本地 `stages.json` 映射关卡 ID）。
2. 调 `screen_capture(draw_grid=True, include_ocr=True)` 导航到目标关卡的准备界面，**确认「代理指挥」未误勾选**（避免与 MAA 抄作业冲突）。
3. 调 `arknights_run_copilot(copilot_id=..., stage_label="OS-10", formation=True)` 启动后台任务，记下返回的 `task_id`。
4. 调 `task_wait(task_id=..., timeout_seconds=60, capture_screenshot=True)` 安静等待结束（如果单次 60s 未结束，再次调用 `task_wait` 即可，不会中止后台任务）。
5. 任务结束后，`task_wait` 会自动附带最新游戏结算截图与 `screenshot_path`：
   - 看图确认「行动完成 / 3 星」→ 汇报进度并自动切入下一关；
   - 若看到「任务失败」或异常 → 回到第 1 步，从搜索结果换一套更稳的带补位干员作业重打；
   - 如果需要把截图发回 QQ 给用户，可直接使用返回的 `saved_path` / `screenshot_path`（干净 PNG 文件）。

## 4. 日常与配置排查
- 查挂机失败原因：`arknights_read_logs(only_errors=True)`。
- 查看或修改 MAA 日常勾选：`arknights_get_config`、`arknights_update_tasks`（内置备份与原子校验）。
- 立即跑一套日常：`arknights_run_daily` + `task_wait`。
- 随时中止：`task_stop`。

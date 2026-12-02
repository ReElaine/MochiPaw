---
name: arknights-automation
description: General-purpose Arknights automation workflow using AutoArkKnights MCP tools for emulator control, visual/OCR stage navigation, PRTS copilot search/execution (normal/EX/S/H/challenge modes), daily routines, and post-task settlement inspection.
---

# Arknights Automation Workflow

Follow this general, activity-agnostic procedure whenever the user asks to clear stages, run PRTS copilots, check game status, or execute daily routines.

## 1. Preflight Check
1. Call `emulator_status` to check MuMu 12 / ADB readiness, foreground app, and whether `MAA.exe` is running.
2. If ADB is not connected or Arknights is not in the foreground, call `emulator_start(launch_game=True)`.
3. Before long multi-stage or daily runs, call `system_time_and_schedule` to ensure no imminent conflict with the scheduled Windows MAA task.

## 2. Visual + OCR Stage Navigation (Activity-Agnostic)
1. Call `screen_capture` (default returns annotated grid image + clustered WinRT OCR items).
2. Read the screenshot visually AND check the `ocr` list to identify the current screen and the exact target button.
3. Prefer `screen_tap_text(text=...)` when the target has a clear label (for example, `终端`, `OS-EX-1`, `开始行动`). When multiple entries exist or OCR doesn't label an icon, use `screen_tap(x, y, normalized=True)` using the grid coordinates.
4. For scrollable maps or horizontally distributed stage nodes, use `screen_swipe` and re-capture until the target stage code is visible.
5. Never assume fixed menu layouts across events — always reason from the live screenshot.

## 3. PRTS Copilot Search & Execution
1. If a brand-new event just launched or MAA fails to recognize a new stage/operator, call `arknights_check_maa_update` and `arknights_update_maa(target="auto")` first (when no MAA task or desktop `MAA.exe` is running).
2. Call `arknights_search_copilot(stage=...)` with the stage code (e.g. `DS-1`, `OS-EX-1`, `OS-EX-8 突袭`, `H12-4`). Pass `activity="..."` if the stage code exists in multiple events and you want a specific one; verify `resolved_activity` matches the active event on screen.
3. Inspect `filter_applied`, `resolved_activity`, `difficulty` (`普通+突袭` / `仅突袭` / `仅普通`), `operators`, `groups`, `rating_level`, and `views`.
   - For challenge mode (突袭), pick a copilot whose `difficulty` is `普通+突袭` or `仅突袭` and verify the game UI is switched to challenge mode before starting.
3. Confirm via screenshot that the game is on the target stage's preparation screen (with `开始行动` visible and proxy battle unchecked).
4. Call `arknights_run_copilot(copilot_id=..., stage_label=...)`.
5. Follow-up after launching background battle:
   - **When interacting via QQ (`qq_send_image` is available)**: do **NOT** block in `task_wait` for long battles — immediately reply to the user that the battle has started (with copilot ID & stage), and end the turn. The resident bridge will automatically reverse-wake this conversation with the settlement screenshot path as soon as MAA finishes.
   - Only use `task_wait` if the user explicitly asks you to wait synchronously in an interactive terminal session without reverse-wakeup.

## 4. Handling `[系统后台任务完成回调]`
1. Use `read_file` on the provided `结算截图路径` to visually verify the outcome (3-star clear, 2-star/failure, connection dialog, or unexpected screen).
2. If it failed or got stuck:
   - Call `arknights_read_logs(only_errors=True)` to diagnose the cause (missing operator, deployment failure, network popup).
   - If the user asked for automatic retry / multi-stage push, pick an alternate copilot or recover the UI and continue.
3. If the user's goal is complete or requires a decision (e.g. sanity depleted, repeated failures), send a concise Chinese summary; call `qq_send_image` if you want to send a specific screenshot (otherwise the bridge attaches the settlement screenshot automatically when no new task is running).

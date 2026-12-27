---
name: arknights-automation
description: General-purpose Arknights automation & operator training planning workflow using MochiPaw MCP tools for emulator control, OCR-first stage navigation, PRTS copilot execution, native MAA daily routines, and deterministic training/farming planning.
---

# Arknights Automation Workflow

Follow this general, activity-agnostic procedure whenever the user asks to clear stages, run PRTS copilots, check game status, execute daily routines, or plan operator upgrades.

## 1. Preflight Check (Single Call)
1. Call `emulator_control(action="status")` — returns MuMu 12 / ADB readiness, foreground app, `MAA.exe` status, active background task, AND exact local time + configured Windows scheduled task countdown (when `arknights.scheduled_task_name` is set) in one call.
2. If ADB is not connected or Arknights is not in the foreground, call `emulator_control(action="start", launch_game=True)`.
3. Before long multi-stage or daily runs, check `system_time.scheduled_task.minutes_until_next_run` to avoid colliding with the scheduled Windows MAA task.

## 2. OCR-First Stage Navigation (On-Demand Vision Only)
1. Call `screen_capture` (by default returns compact WinRT OCR items `{text, x, y}` + `saved_path`, **without** attaching an image to LLM context).
2. Reason from the OCR text list to identify the current screen and target button.
3. Prefer `screen_act(action="tap_text", text=...)` when the target has a clear label (for example, `终端`, `DS-1`, `OS-EX-1`, `开始行动`). Use `screen_act(action="tap", x=..., y=...)` for icon coordinates, `action="swipe"` for scrolling stage maps, and `action="key", key="BACK"` for system back.
4. Only pass `include_image=True` when OCR cannot tell (icon-only buttons like `×`/back arrow, unexpected popup/stuck screen, or explicit visual verification).
5. Never assume fixed menu layouts across events — always reason from live OCR (or on-demand screenshot).

## 3. PRTS Copilot Search & Execution
1. If a brand-new event just launched or MAA fails to recognize a new stage/operator, call `arknights_maa_update(action="check")` and `arknights_maa_update(action="update", target="auto")` first (when no MAA task or desktop `MAA.exe` is running).
2. Call `arknights_copilot(action="search", stage=...)` with the stage code (e.g. `DS-1`, `OS-EX-1`, `OS-EX-8 突袭`, `H12-4`). Pass `activity="..."` if the stage code exists in multiple events and you want a specific one; verify `resolved_activity` matches the active event on screen.
3. Inspect `filter_applied`, `resolved_activity`, `difficulty` (`普通+突袭` / `仅突袭` / `仅普通`), `operators`, `groups`, `rating_level`, and `views`.
   - For challenge mode (突袭), pick a copilot whose `difficulty` is `普通+突袭` or `仅突袭` and verify the game UI is switched to challenge mode before starting.
4. Default to direct PRTS copilot execution (no need to visually check the proxy-battle checkbox). Confirm via OCR that the game is on the target stage's preparation screen (`开始行动` and target stage code visible), then call `arknights_copilot(action="run", copilot_id=..., stage_label=...)`.
5. Follow-up after launching background battle:
   - **When interacting via QQ (`qq_send_image` is available)**: do **NOT** block in `task_manage(action="wait")` for long battles — immediately reply to the user that the battle has started (with copilot ID & stage), and end the turn. The resident bridge will automatically reverse-wake this conversation with the MaaCore status, settlement OCR, and screenshot path as soon as MAA finishes.
   - Only use `task_manage(action="wait")` if the user explicitly asks you to wait synchronously in an interactive terminal session without reverse-wakeup.

## 4. Handling `[系统后台任务完成回调]`
1. Check `MaaCore 判定成功`, `MAA gui.log 摘要` (for native `MAA.exe` daily runs), and `结算画面 OCR` first — avoid calling `read_file` on the screenshot on every normal pass to keep context fast. Only call `read_file` on `结算截图路径` when MAA reported an error/exception, OCR looks abnormal/unclear, or you specifically need to inspect star icons or a popup.
2. If it failed or got stuck:
   - Call `arknights_read_logs(only_errors=True)` to diagnose the cause (missing operator, deployment failure, network popup).
   - If the user asked for automatic retry / multi-stage push, pick an alternate copilot or recover the UI and continue.
3. If the user's goal is complete or requires a decision (e.g. sanity depleted, repeated failures), send a concise Chinese summary; call `qq_send_image` if you want to send a specific screenshot (otherwise the bridge attaches the settlement screenshot automatically when no new task is running).

## 5. Operator Training Planning Workflow (Deterministic End-to-End)
Use the dedicated pure-Python planning tools whenever the user asks "what operator should I raise next?", "how many materials do I need for X?", or "what stages should I farm?":
1. **Stage 1 — Recommend & Decide (`arknights_training_recommend`)**:
   - Pulls live Skland Box + PRTS uploader assignments (default Saratoga `7661`, supports custom `uploader_id`, `recent_months`, `require_module`, `standard_mode`).
   - Present the top owned operators by marginal job-unlock gain (`core_gain`, `group_gain`, `score`), target build, and key material preview; separately list high-frequency unowned operators for gacha/support reference.
   - Use `arknights_get_operator_status` for quick single-operator Box checks, and `arknights_plan_manage` to save/update/reorder the user's persistent queue (`data/services/arknights/arknights_plans.json`).
2. **Stage 2 — Materials, Skland Live Depot & Global Farming Plan (`arknights_farming_plan`)**:
   - Pulls live Skland Box AND live official Skland depot inventory (`/api/v1/game/cultivate/player`, zero emulator launch & zero OCR error), computes 5-stage incremental costs from trimmed CN official `ArknightsGameData`, and submits raw owned + required directly to Penguin Statistics LP (also supports one-off `depot_overrides` or QQ-sent `import_depot_json_path`).
   - Present workshop synthesis steps, priority farming stages (highlighting active event stages), LMD/EXP/chip/module token gaps, and total sanity + natural recovery days (`240 sanity/day`).
   - If the user confirms adopting the farming stages into MAA daily auto-battle, call `arknights_maa_config(action="update", fight_stages=[...])`.
- To push the saved training queue into MAA's ordered "干员养成" (OperProgress) plan, call `arknights_maa_config(action="update", oper_progress={"sync_from_training_plan": true})`; use `oper_progress.upsert / remove / order` for manual edits. MAA executes plans strictly in order and only supports elite / skill level / mastery targets.
3. **GameData Maintenance**:
   - If a brand-new CN operator or module is missing from local tables, call `arknights_update_gamedata`.

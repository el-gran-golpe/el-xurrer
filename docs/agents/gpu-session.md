# GPU sessions (`jobs serve`)

Read before changing `jobs/gpu.py`, how `jobs serve` decides whether to generate images, or the agent script on the GPU machine.

## What it is
- With `GPU_SESSION_ENABLED=true`, `jobs serve` treats the GPU machine (the PC that runs ComfyUI) as borrowed: images are generated only inside a GPU session. Off (the default), images are generated whenever ComfyUI answers, as before.
- One session covers a batch of images. Its state lives in the `gpu_sessions` table of the jobs DB, and at most one is open (state other than `done`): `requested -> approved | postponed(until) -> running <-> paused -> done`.
- `_execute(serve=True)` calls `gpu.start_generating` before the pass: without a `running` session (an `approved` one starts running once ComfyUI answers) it passes no image backend, so image jobs stay `pending`. `register_handlers(may_generate=gpu.may_generate)` checks the session again before each image, so a pause from Telegram stops the next image while the tick goes on. After the pass, `gpu.reconcile` opens a session when images wait and none is open, and moves the open one forward. `jobs run` ignores sessions: running it by hand is the consent.

## How a session moves
- **requested**: inside the GPU window (`GPU_WINDOW`, local time, `[days] HH:MM-HH:MM ...` parts separated by `;`, parsed by `GpuWindow`), or once the deadline has passed, a machine that is **off** is woken with Wake-on-LAN without asking (-> `approved`, `woken_at` recorded), and one that is **on** gets a consent request with "Use the GPU" and "Postpone" buttons, once per request. The machine counts as on while ComfyUI answers or its agent checked in within `GPU_HOST_SEEN_MINUTES` (the `heartbeats` row `gpu_host`).
- Without `GPU_WOL_MAC`, a machine that is off is only notified ("turn it on"). Outside the window a machine that is off is never woken, even past the deadline: the default window, `00:00-02:00 07:00-24:00`, leaves out the hours when the server its disk unlock depends on is off, so an unattended boot would stop at the passphrase prompt.
- **postponed**: the Postpone button delays the session `GPU_POSTPONE_MINUTES`; then it is `requested` again and asked again.
- **approved -> running**: at the start of the first tick in which ComfyUI answers, with a notice carrying a Pause button. A woken machine whose ComfyUI is still down after `GPU_WAKE_TIMEOUT_MINUTES` is notified once and, while its agent has not checked in (the packet is an unacknowledged broadcast and may be lost), sent the packet again every `GPU_WAKE_TIMEOUT_MINUTES` inside the window (`last_wake_at`); `woken_at` keeps the first packet's time.
- A packet that cannot be sent (`OSError`, for example a network that cannot broadcast) leaves the session `requested` and is notified once; the next ticks try again. `serve` refuses to start with a `GPU_WOL_MAC` that is not a MAC address or an invalid `GPU_WINDOW`, and a failing session step is logged without stopping the tick's own notices.
- **paused**: the Pause button or `/pausa`; `/reanudar` resumes (to `running`, or to `approved` if it never started). The image in progress finishes; the rest wait.
- **done**: once no image waits. The notice says how many images were generated and failed, and whether the PC powers itself off (the pipeline woke it) or stays on. A session that never ran ends quietly and drops its unsent consent request.
- **Deadline**: Monday 00:00 (local time) of the earliest week with images waiting, minus `GPU_DEADLINE_MARGIN_HOURS` (12). Past it, an awake machine is asked even outside the window, and a session that is not running with ComfyUI up is notified once: posts without their images are not published.
- **Failing images**: an image that failed within `GPU_FAILED_IMAGE_RETRY_HOURS` (6) is left out when deciding whether images wait (`JobStore.images_waiting_for_gpu(failed_since=...)`), so one image that keeps failing neither keeps a session open nor wakes the PC every tick. After that delay it counts again, so it opens a session on its own instead of waiting for other images.
- All decisions (`gpu.decide`: approve, postpone, pause, resume) are the same function for buttons and commands; an action the state does not allow changes nothing and says so.
- The tick and the Telegram bot thread write the same row through different connections, so every state change is conditional on the state it read (`JobStore.update_gpu_session(expected_state=...)`): a tick never overwrites a Pause that landed meanwhile, and a decision that lost the race reads the row again and retries once.

## The agent on the GPU machine
- The service never reaches into the GPU machine: an agent running there checks in (writes the `gpu_host` heartbeat) and reads the latest session from the jobs DB, starts ComfyUI for `approved`/`running`, stops the ComfyUI it started for `paused`, and at `done` stops it and powers the machine off only when it booted after the session's `woken_at`, so a machine someone had on is never switched off.

## Wake-on-LAN from the container
- `gpu.send_magic_packet` broadcasts the packet to `GPU_WOL_ADDRESS` (default `255.255.255.255`), port 9. From a container on Docker's default bridge network a broadcast does not reach the LAN, so waking the PC from the compose `reconciler` service needs host networking for it, or an address that reaches the PC's LAN. Without that, leave `GPU_WOL_MAC` unset: the session then only notifies that the PC is off.

## Notices
- Dedup keys: `gpu_ask:{id}:{asked_at}` (consent request, with buttons), `gpu_woken:{id}`, `gpu_off:{id}`, `gpu_started:{id}` (Pause button), `gpu_wake_timeout:{id}`, `gpu_wake_failed:{id}`, `gpu_deadline:{id}`, `gpu_done:{id}`. Buttons carry `gpu:{session id}:{action}`.

## Tests
- `tests/jobs/test_gpu.py` covers the window, the magic packet, the deadline, every transition and the decisions with a real `JobStore` and a fake wake (including one that raises, and decisions that land between a tick's read and write); `tests/cli/test_jobs_serve.py` covers how `_execute` gates images, survives a failing session step and wires the bot.

# GPU Overload Fix Plan — EidosBot

Status: P0 + P1 implemented in the same run as this plan (2026-12-17). P2 documented only.
Update: governor thresholds later loosened to hard stops only (VRAM ≥97% used or
<512MB free, temp ≥88°C; util/power no longer admission signals) and the exclusive
cross-process flock replaced with probe-only concurrent admission, so jobs can use
the full GPU without stacking past overload.
Update: the `max_memory_mb` RLIMIT_AS brake was later removed — a VA cap makes
CUDA/torch init fail with a fake OOM (ComfyUI could not launch). The config value
is still parsed; a real RAM brake needs cgroup `MemoryMax` (P2).
Source diagnosis: `~/EidosWorkspace/documents/eidos-gpu-diagnosis/muse-ember-1.1-output.txt`
(re-verified against live code below; line refs are live-tree refs at implementation time).

## Working-tree snapshot at plan time (must not be clobbered)

`git status --short` showed ~40 modified files (README, config.example.yaml, docs,
`eidos/actions/shell.py`, `eidos/core/*`, `eidos/gateway/*`, `eidos/memory/recall_stream.py`,
`eidos/models/ollama_client.py`, `eidos/voice/*`, `web/src/*`, …) plus untracked files
(`deploy/`, `docs/plans/PLAN_MCP_TOOL_RAG.md`, `eidos/preview/`, `scripts/eidos-watchdog.sh`, …).
`git diff --stat`: 40 files, 1986 insertions, 432 deletions.
Rules for this run: no stash/reset/checkout/clean/commit/push; surgical edits only;
preserve every pre-existing change in files touched here.

## Root cause (re-verified)

1. **No global GPU admission control.** The only guard is the in-process
   `threading.Condition` in `eidos/models/inference_slot.py:16`; `acquire()`
   (`inference_slot.py:36`) waits unbounded with no VRAM/temp/power probe.
   Uses: `eidos/models/ollama_client.py:194,320`, `eidos/voice/stt.py:76`.
   Shell-spawned jobs, `--job-run` workers, background jobs, the separate Ollama
   server process, and the gateway proxy (`eidos/gateway/llm_proxy.py`) bypass it.
2. **GPU exposed by default.** `allow_dev_gpu=True` at `eidos/sandbox/bwrap.py:28` and
   `eidos/actions/shell.py:65` (`cfg.get("allow_dev_gpu", True)`); `config.yaml:99` and
   `config.example.yaml:194` set `true`. `build_command` (`bwrap.py:76`) binds
   `/dev/dri`, `/dev/nvidia0`, `nvidiactl`, `nvidia-uvm*`, `nvidia-modeset`.
3. **Dead resource limits.** `max_memory_mb` / `max_execution_time_sec`
   (`config.yaml:97-98`, `config.example.yaml:192-193`) are parsed nowhere.
   Effective timeout is the hardcoded `default_timeout=30.0` (`shell.py:28`);
   `eidos/core/loop.py:287` constructs `ShellExecutor` with no timeout.
   The 30s cap incentivizes `&` backgrounding.
4. **Untracked background escape.** `_is_background_command` (`shell.py:113`) is only
   "string ends with single `&`". Background branches (`shell.py:258`, `shell.py:403`)
   use `start_new_session=True`, DEVNULL, and return the pid immediately — no registry,
   no timeout, no reap. Disguised detach (`bash -c 'cmd &'`, `nohup`, `setsid`,
   `systemd-run`, `disown`) takes the foreground path and orphans grandchildren.
5. **Shallow foreground kill.** Timeout/stop paths (`shell.py:304-340`, `458-496`)
   call `process.kill()` on the direct child only — no `start_new_session`, no `killpg`.
   Killing the host `bash` leaves its Python/torch children alive.
   (Correct pattern exists at `eidos/preview/documents.py:272`.)
6. **Unbounded Ollama residency.** `DEFAULT_NUM_CTX = 65536`
   (`eidos/models/ollama_options.py:7`); chat payload (`ollama_client.py:258`) sends no
   top-level `keep_alive`; vision payload (`ollama_client.py:342`) sends no `options`
   and no `keep_alive`; recall payload (`eidos/memory/recall_stream.py:373`) sends no
   `keep_alive`. Ollama server defaults keep models resident between calls.
   The only unload is `keep_alive: 0` for the extra vision model (`ollama_client.py:503`).
7. **No telemetry anywhere in `eidos/`.** No `nvidia-smi`/`pynvml`/VRAM/temp/power
   checks (only a command-name string in `entity_extractor.py:147`).
   `eidos/models/compute_policy.py` checks only whether the in-process slot is held.
8. **Watchdog crash-loop loophole.** `scripts/eidos-watchdog.sh` (untracked) has
   backoff (`:142`) but resets `failures=0` after >90s uptime (`:176`), on ≥45s
   runtime (`:183`), and whenever an instance is already running at startup (`:113`);
   it never pauses automatically and relaunches 5s after any later exit (`:188`)
   with no GPU preflight. An OOM-after-2-minutes pattern loops forever.

Deviations from the diagnosis found during re-verification:

- `device_resolve.py` cited by the diagnosis lives at
  `OptimalX_Voice/voice/python/device_resolve.py`, not `eidos/voice/python/`
  (no such directory live). Out of this task's P1 scope; noted as a follow-up.
- No live "30B special case" exists in `ollama_client.py` (grep for `30b` empty).
  The `keep_alive: "0"`-for-30B rule from the task brief is therefore implemented
  fresh, as a helper in `ollama_options.py` keyed on the model name.
- `config.yaml` is git-ignored (`.gitignore:39`), untracked. It is edited anyway
  (local safety) and reported as a local-only change.
- Wiring `max_execution_time_sec` does not require a `loop.py` change: `loop.py:287`
  already passes the full `sandbox` config dict, so parsing it in
  `ShellExecutor._init_sandbox` is sufficient.

## P0 — stop the bleeding

### P0-1 Flip `allow_dev_gpu` defaults to False
Files: `eidos/sandbox/bwrap.py:28`, `eidos/actions/shell.py:65`,
`config.yaml:99`, `config.example.yaml:194` → `false`.
Sandboxed shell then gets only `--dev /dev` (no NVIDIA binds). Legitimate GPU work
must use the host path under the P1 governor.
Verify: grep defaults; unit test that `BubblewrapSandbox()` default build contains
no `nvidia` bind (bwrap availability permitting).

### P0-2 Ban GPU-shaped background commands; detect disguised detach
In `ShellExecutor` (both sandboxed and host paths, before the background branch):
reject commands matching `torch|cuda|chatterbox|pasteit|nvidia|ollama|python.*clone`
(case-insensitive) when backgrounded. Extend background detection beyond trailing
`&` to: `nohup`, `setsid`, `disown`, `systemd-run` tokens anywhere, and internal
backgrounding such as `bash -c '… &'` / `(… &)` / `… &` followed by `;`/`)`/quote-end.
GPU-shaped background commands are denied outright with a clear error (run in the
foreground with an explicit timeout under the governor instead); this is the
conservative reading that satisfies both P0-2 (ban) and P1's "any allowed background"
(no GPU background is allowed). Non-GPU detached-looking commands go through the
(registered) background branch as before.
Verify: unit tests with `sleep`, `nohup sleep 1 &`, `bash -c 'sleep 1 &'`, and a fake
`python -c "import torch" &` string — assert deny, no process spawned (sleep/fakes only).

### P0-3 Wire dead config; process-group kill; background registry; memory limit
- Parse `max_execution_time_sec` in `_init_sandbox` (`shell.py:41`) → `default_timeout`
  (config wins when the key is present; explicit `timeout=` argument still wins per-call).
- Parse `max_memory_mb` → `self.max_memory_mb`; enforce via `RLIMIT_AS` in a
  `preexec_fn` on foreground and background `Popen` (host and sandboxed).
  Caveat, documented in code: `RLIMIT_AS` counts mappings, so CUDA/thread-heavy
  processes can inflate address space and hit the cap spuriously; the value is a
  coarse brake, and `systemd-run --scope -p MemoryMax=` remains the P2 upgrade.
- Foreground `Popen` gets `start_new_session=True`; timeout/stop/exception paths
  terminate the whole group: `killpg(SIGTERM)` → 5s grace → `killpg(SIGKILL)`
  (mirrors `eidos/preview/documents.py` `_kill_group`, with a TERM grace phase).
- Register every background pid+pgid+command+start time in a JSON state file at
  `${XDG_STATE_HOME:-~/.local/state}/eidosbot/shell_background.json` (pruned of dead
  pids on each write), exposed via `registered_background()` for stop/reap callers.
Verify: executor with 1s timeout on `sleep 30` (host path) — assert child and
grandchild pids are gone; background `sleep` appears in the state file.

### P0-4 Watchdog crash-loop guard (`scripts/eidos-watchdog.sh`)
- Count every non-zero exit regardless of runtime: capture the exit code with
  `wait` (drop `disown`), append epoch timestamps to `$STATE/crash-times.txt`,
  prune entries older than 10 minutes.
- Delete the 90s/45s uptime resets and the startup `failures=0` reset.
- After 5 crashes within 10 minutes: `touch $PAUSE`, log loudly, stop relaunching.
- Backoff derives from the pruned crash count (unchanged shape: 8·2^(n−1), cap 120s).
- Before any relaunch, probe `nvidia-smi` (when present) with the same thresholds
  as the governor; while breached, log and wait instead of launching.
  Tuning knobs are env-overridable (`EIDOS_WATCHDOG_*` settle/backoff seconds,
  defaulting to current behaviour) so the guard is testable without real waits.
Verify: `bash -n`; integration test with a stub `python3` that sleeps briefly and
exits 1 — assert pause file appears after exactly 5 launches and no 6th occurs.

### P0-5 Cap Ollama residency (code payloads only; no server restart)
- `num_ctx`: `DEFAULT_NUM_CTX` 65536→16384 (`ollama_options.py:7`) and both configs.
- `keep_alive`: new `keep_alive_for_model()` in `ollama_options.py` returning
  `"5m"` normally and `0` for 30B-class models (name contains `30b`); added as a
  top-level payload field to chat (`ollama_client.py` `_chat_unlocked`), vision
  (`_vision_chat_unlocked`, which also gains the missing `options`), and recall
  streaming (`recall_stream.py` payload at `:373`).
- Documented for the user (not applied — requires Ollama restart):
  `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_KEEP_ALIVE=5m`
  in `config.example.yaml` comments and this plan.
Verify: unit tests asserting payload fields via existing fake-HTTP harness patterns.

## P1 — real GPU governor (`eidos/models/gpu_governor.py`, new)

Used by `inference_slot.py`, `ShellExecutor`, and the gateway proxy chat handler.

- **Probe:** `probe()` runs
  `nvidia-smi --query-gpu=memory.used,memory.total,temperature.gpu,power.draw,utilization.gpu,power.limit --format=csv,noheader,nounits`
  via subprocess; command path stub-able (parameter + `EIDOS_NVIDIA_SMI_BIN` env).
  Returns structured `GpuProbe` (used/total MB, temp °C, power W, util %, limit W).
  Missing binary or parse failure ⇒ `ok=False` and admission **fails closed**
  (CPU paths never consult the governor). `EIDOS_GPU_GOVERNOR_DISABLED=1` is an
  explicit operator escape hatch for GPU-less hosts (off by default).
- **Thresholds** (16GB card defaults, configurable via constructor/config dict/env):
  deny new GPU work if VRAM used ≥85% of total **or** free VRAM <2GB **or**
  temp ≥80°C **or** power draw ≥90% of `power.limit` **or** util ≥85%.
  `admit()`/context-manager API returns-or-raises `GpuAdmissionDenied` carrying
  the probe + human-readable reasons. CLI:
  `python -m eidos.models.gpu_governor probe` prints JSON, exit 0 = admit, 1 = deny.
- **Cross-process single flight:** `fcntl.flock` (exclusive, non-blocking poll)
  on a lock file under `$XDG_RUNTIME_DIR/eidos/gpu.lock`, falling back to
  `~/.local/state/eidos/gpu.lock`, then `/tmp/eidos-gpu.lock`
  (`EIDOS_GPU_LOCK_FILE` overrides, for tests). File records owner pid, label,
  start timestamp, and is refreshed while held (heartbeat). Acquire timeout
  default 30s, then deny. Same-thread re-entry is allowed (depth counter);
  the kernel releases the flock if the holder dies, which is the stale-lock recovery.
- **Integrations:**
  - `inference_slot.gpu_inference_slot(label, timeout=30)` keeps the in-process
    `Condition` as the intra-process layer and additionally acquires the governor;
    governor denial releases the in-process slot and raises with the reason.
  - `ShellExecutor` acquires the governor for GPU-shaped **foreground** commands
    (both paths) and fails closed with a structured error dict — never silently
    proceeds. GPU-shaped background commands are denied per P0-2.
  - Gateway: `handle_proxy_openai_chat` acquires a governor lease (via
    `asyncio.to_thread`, released in `finally`) around the proxied forward;
    denial returns HTTP 503 `gpu_governor_denied`. Tags/health routes unaffected.
Verify: fake `nvidia-smi` stub scripts (healthy / 85% VRAM / 90°C / garbage output
⇒ fail closed); two-process flock contention (second times out, does not stack);
CLI probe exit codes against stubs and once against the real read-only probe;
executor deny test with a breached stub probe using `sleep` only.

## P2 — document only (not implemented)

- Governor daemon / systemd user unit template; cgroup `MemoryMax` via
  `systemd-run --user --scope` for shell jobs (replaces the RLIMIT_AS brake).
- Telemetry logging/surfacing (UI pill + watchdog log) and a long soak test.
- Host power cap `sudo -A nvidia-smi -pl 120` (card TDP 180W) persisted via a
  systemd unit — a deliberate human host decision; template/comment only, never
  installed or run by this change. Same for Ollama server env vars (above).
- Follow-up: explicit-`cuda` free-VRAM floor in
  `OptimalX_Voice/voice/python/device_resolve.py` (diagnosis P1 tail item).

## Verification (exact commands)

New tests: `tests/test_gpu_governor.py`, `tests/test_shell_gpu_guard.py`,
`tests/test_watchdog_guard.py` (plus payload assertions added to existing model tests
only if needed). Then:

- `python -m pytest tests/test_gpu_governor.py tests/test_shell_gpu_guard.py tests/test_watchdog_guard.py tests/test_shell_mode.py tests/test_sandbox.py tests/test_compute_policy.py tests/test_models.py -q`
- broader suite: `python -m pytest tests/ -q` (report honestly; distinguish
  pre-existing failures by whether they touch changed files)
- `python -m compileall` on touched files; `bash -n scripts/eidos-watchdog.sh`
- grep that every `allow_dev_gpu` default is now `False`/`false`
- read-only real probe: `python -m eidos.models.gpu_governor probe` (exit code noted)

No test spawns real GPU work: `sleep`, fake `nvidia-smi` scripts, monkeypatched probes.

## Rollback (per-hunk; user's pre-existing edits must survive)

This run makes no commit, so rollback is selective reversal of only the hunks below —
**never** `git checkout -- .` / stash / clean, which would destroy the user's
in-progress work in the same files. For each file, reverse only the described hunk:

- `eidos/sandbox/bwrap.py`: `allow_dev_gpu` default `False`→`True`.
- `eidos/actions/shell.py`: restore `cfg.get("allow_dev_gpu", True)`; remove governor
  wiring, GPU-background ban helpers, `start_new_session`/killpg changes,
  `_init_sandbox` timeout/memory parsing, background state-file registration.
  (Re-applying the user's pre-existing diff on top is their call; keep their hunks.)
- `eidos/models/ollama_options.py`: `DEFAULT_NUM_CTX` back to 65536; drop
  `keep_alive_for_model`.
- `eidos/models/ollama_client.py`: drop `keep_alive`/`options` additions in chat/vision payloads.
- `eidos/memory/recall_stream.py`: drop `keep_alive` from the stream payload.
- `eidos/models/inference_slot.py`: restore the Condition-only implementation
  (remove governor acquire); delete new `eidos/models/gpu_governor.py`.
- `eidos/gateway/llm_proxy.py`: drop the governor lease around the chat forward.
- `scripts/eidos-watchdog.sh`: untracked file — restore the pre-change copy the user
  keeps; the change is additive (crash file/env knobs/GPU probe) and can be reverted
  hunk-by-hunk, but do not delete the file.
- `config.example.yaml`: revert `allow_dev_gpu`/`num_ctx` values and comments.
  `config.yaml` is ignored/untracked: flipping it back is a local edit, listed in the report.
- New tests (`tests/test_gpu_governor.py`, `test_shell_gpu_guard.py`,
  `test_watchdog_guard.py`) and this plan: delete to fully roll back.

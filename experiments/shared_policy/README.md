# Isolated shared Pi05 experiment

`shared_policy_worker.py` loads the pinned benchmark `pi05:create_policy` adapter once and exposes one Unix socket per native simulation episode. Each original `PolicyClient` retains its own sequence counter, prompt, observations, and request seed. GPU inference is serialized. The Pi05 reset implementation only assigns `instruction`; the broker reassigns that instruction under the inference lock before every prediction. The adapter generates action noise directly from each request seed. Other adapters are rejected because their episode state has not been audited for sharing.

This harness does not modify benchmark source or the production evaluation queue. Use a fresh frozen-evaluation overlay and separate output paths. Never reuse an existing socket or output folder. The broker refuses to unlink existing sockets.

Run with the Pi05 Python selected by the pinned native evaluator, its `execution.environment(...)` environment, and the first episode's complete generated `model.json`:

```sh
PI05_PYTHON shared_policy_worker.py --spec RUN_A/model.json --runtime FROZEN_OVERLAY/portable/evaluation --clients clients.json --output TRIAL/service
```

`clients.json` is an array of objects with `id`, `socket` (the generated request's short `policy_socket` path), and `exchange` (the real episode `run/exchange` directory). Optional `instruction` enforces the expected reset prompt. Optional `accept_timeout` defaults to 1200 seconds and request `timeout` to 600 seconds. Start all native renderer/simulation pairs using their original generated requests, skipping only their individual policy subprocesses. Wait for `service/service-ready.json` before assuming all sockets have bound.

Each episode retains native `policy-ready.json`, `policy-complete.json`, and `policy-timings.jsonl`. Timings add client, seed, queue seconds, and inference seconds. `shared-client-reset.json` records the actual prompt. The service writes `service-loaded.json` with PID, model-load count, and load duration, then final `service-complete.json` with client errors. Broker completion requires all clients to close. Socket EOF does not prove a successful rollout; inspect native simulation scoring and process exits separately.

The external dependencies are exactly the pinned native Pi05 environment and frozen evaluator source; the harness itself adds only standard-library code and NumPy already required by the native wire protocol. It uses the archived JAX/Orbax model and SONIC transforms unmodified. The source adapter verifies GPU-only JAX devices, normalization widths, and action shape. No fallback or synthetic observation path is included in the real worker.

Run the mock isolation test with `python3 test_shared_policy_worker.py` (requires local Unix socket permission and NumPy). It checks simultaneous clients with distinct prompts/seeds, one factory load, serialized calls, independent sequence counters, actions, and per-client timings. This verifies broker isolation only; it is not evidence of real simulation success.

`benchmark_ab.py` runs serial and parallel modes with the same checkpoint, model configuration, frozen slots, and duration. Pass `--benchmark`, `--config`, `--model-config`, `--checkpoint`, and `--output`. Select the physical GPU with `--gpu` (default `0`) and two or more distinct official cases in `0..19` with `--slots` (default `0 2`; for example, `--slots 0 2 4` or `--slots 0 2 4 6`). The selected GPU must have no existing compute processes and the output directory must be new or empty. The policy service uses the selected GPU UUID. Check each `renderer/kit.log` to confirm the active renderer uses the same device.

The harness samples GPU memory and compute processes every two seconds by default, saves subprocess logs, and produces `comparison.json` with full-trial wall time, workload wall time, aggregate slot wall time, and peak observed GPU memory. Polling can miss short spikes. Use the process samples with the service and native rollout artifacts to verify concurrent simulation. Parallel mode starts every selected renderer/simulation pair together and shares one policy service; serial mode releases them one at a time. Each mode loads the checkpoint once. Pass `--mode serial` or `--mode parallel` to run a single mode.

For a MuJoCo and policy concurrency diagnostic independent of the GPU renderer, pass `--max-seconds 20 --run-arg=--fixed-rgb --run-arg=/absolute/H01-frame.png` to `benchmark_ab.py` along with the normal configuration. All selected native simulators still run physics and request actions, using the same fixed 640×480 RGB image in every request. The report identifies static observations and excludes this diagnostic from leaderboard comparisons. Keep its output separate from registered benchmark results.

Production integration can reuse a workspace already prepared once by HELPER:

```sh
python3 run.py --prepared --benchmark /repo --config /workspace/evaluation-config.json \
  --checkpoint /weights --output /workspace/.shared-policy --task H01 \
  --mode parallel --workers 3 --slots 0 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 \
  --gpu 0 --policy-python /env/bin/python
```

`--prepared` preserves the configured workspace and skips preparation. Native run artifacts land directly in `workspace/runs/<unique>-Hxx-slot-NN`; launcher registrations, logs and CLI summary receipts stay in the new, isolated output directory. Renderer caches are private to each run. `--task` defaults to H01. `--workers` accepts 2–4 and bounds active preflight/renderer/simulation episodes; queued CLIs wait at a gate. The default is the slot count capped at four; serial mode always activates one episode. All scheduled slots use one broker and one model load. `--model-config` overrides the Pi05 preset; the native factory must remain `pi05:create_policy`.

In prepared mode `local.gpu` remains the configured Kit ordinal. `--gpu` selects the physical nvidia-smi device and resolves its UUID exclusively for policy CUDA visibility. The production backend must verify the active renderer GPU receipt in `renderer/kit.log`. A physical ordinal must not overwrite the configured Kit ordinal. Startup, queued gates/socket accepts, active episodes and cleanup are bounded for all twenty slots. The report records the actual task, concurrency, physical UUID, configured renderer ordinal, source/config hashes and native result paths. Standalone mode retains separate per-slot preparation and workspace behavior.

CPU verification: `python3 -m unittest discover -s experiments/shared_policy -p 'test_run.py' -v` from the Results repository. This exercises twenty queued slots and builds/compiles the pinned overlay without starting GPU workloads.

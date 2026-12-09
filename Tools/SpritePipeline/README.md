# SpritePipeline · Character, prop and interaction animation

[中文说明](README.zh-CN.md) · [Forge](../../README.md) · [Documentation](../../docs/README.md)

SpritePipeline is the local Python animation service for Forge. It manages single-subject motion plans, candidates, review and export. For a **COIP interaction event**, it places two independent references on a shared stage, freezes the starting and ending images, generates the motion in one shot and attempts to separate it into synchronized transparent tracks.

## Choose a workflow

| Goal | Entry point | Output |
| --- | --- | --- |
| Make a character interact with an object | **交互事件** in the Forge header or the [event commands](../../docs/agent-client-tools.md#交互事件) | A playback package, persistent object end state, preview and measurements |
| Animate one character | [Character animation](../../docs/sprite-generator.md) | Staged candidates, review, [selected-frame edits](../../docs/motion-adjustments.md), PNG and Godot SpriteFrames |
| Animate a prop between states | [Prop animation](../../docs/workbench-interface.md#交互物动画) | States and transitions that can be written back to the interactable editor |
| Inspect two existing clips together | [Joint preview](../../docs/sprite-generator.md#联合预览) in character review | Versioned placement, timing and observations without generating new frames |
| Compare methods, backends or measurements | `python -m sprite_pipeline.coip.cli` | An isolated experiment directory, request ledger, scores and offline reports |
| Reopen a legacy job or edit individual pixels | Native Gradio UI or `cli.py` | Existing presets, saved jobs and per-frame review |

## Install and start

Run these commands from the **repository root** with Node.js 22.13+ and Python 3.11+. The separate [SAM 2.1 runtime](../VisualStructure/README.md) needs Python 3.12. For video decoding and the offline exercise, put `ffmpeg` and `ffprobe` on PATH.

```sh
npm ci
npm run sprite-pipeline:setup
npm run dev
```

Setup uses `Tools/SpritePipeline/.venv`, the [dependency lock](requirements.lock) and the local [PixelProp](../PixelProp/README.md) package. To run the Forge web interface with an API-only Python service, replace the last two commands with `npm run sprite-pipeline:setup -- --api-only` and `npm run dev -- --api-only`.

- Use [Forge](http://localhost:3000) for interaction events and single-subject work. The Python service defaults to `127.0.0.1:7860`. Check its connection with `GET /health`.
- To start only Python, choose `npm run sprite-pipeline` for the native UI and API or `npm run sprite-pipeline:api` for the API alone. Both npm commands default to port 7860. Running `python cli.py serve-api` directly defaults to 8765. Keep the service on loopback.
- For a standalone Python install, activate the target environment and run `python -m pip install -c Tools/SpritePipeline/requirements.lock -e Tools/PixelProp -e "Tools/SpritePipeline[api,dev]"` from the repository root. Add the `ui` extra for Gradio.

## Run the offline exercise

From the repository root, enter the tool directory.

```sh
cd Tools/SpritePipeline
```

Activate the environment with `.\.venv\Scripts\Activate.ps1` in Windows PowerShell or `source .venv/bin/activate` on macOS or Linux. You can also invoke the environment's Python executable directly. Choose a fresh output directory.

```sh
python -m sprite_pipeline.coip.cli --root ../../work/readme-demo demo
```

Open the returned `dashboard` path. Expect 16 synthetic cases, 8 matched high/low target pairs, `external_calls=0` and `paid_calls=0`. The exercise uses a mock planner, two offline backends and local FFmpeg. It checks the pipeline only. With SAM installed, run `demo --sam` in a separate new directory to exercise segmentation and tracking. Keep both runs separate from production jobs and previous experiments.

## How a Forge event runs

The web app, MCP and Forge CLI share the [event adapter](../../lib/workbench/adapters/interaction-event.mjs). From the repository root, run `node scripts/workbench.mjs describe interaction-event --json` to inspect its public inputs. The adapter resolves asset IDs and revisions. The Python endpoint `POST /v1/interaction-events` accepts a `reference` as raw PNG Base64 or an already registered SHA-256.

1. **Stage the references.** The [stage code](sprite_pipeline/coip/event_stage.py) validates image hashes, structure versions and masks. It uses the visible silhouette when no matching structure is available. Choose translation, in-plane rotation, hinge swing or in-place change. An in-place change can use a separate end-state image on the same grid.
2. **Freeze the preview.** You can position images before typing. Freezing requires a nonblank intent and valid geometry. Distance between selected regions is advisory. Overlap and out-of-bounds placement block freezing. Editing the frozen inputs invalidates the approval.
3. **Authorize one generation.** The [event video module](sprite_pipeline/coip/event_video.py) prepares a TokenHub Vidu Q3 Turbo request from the two composite anchors and the intent. Defaults are one second, 540p, silent, seed 2101. Check estimated usage before approval and actual usage on the receipt. This path requires no prior planner, Seedream or PixelLab request.
4. **Resume by ID.** The [event service](sprite_pipeline/coip/events.py) binds approval to an event and revision. Read the current record with `get`, use `poll` for an accepted job and `recover` for uncertain submissions. Never repeat a paid submission with an unknown outcome. Read the latest revision after a conflict.
5. **Separate and deliver.** The [dual-track module](sprite_pipeline/coip/dual_track.py) tracks both subjects before reducing the images to the sprite grid. Forge uses `auto-subparts`. [Delivery](sprite_pipeline/coip/event_delivery.py) checks tracks, hashes and the object end state. It samples 8 slots at 8 FPS. Missing SAM runtime or weights, an empty subject, excessive uncertainty or poor endpoint overlap can require merged playback.

For `PASS_DUAL_TRACK` play `F_A` and `F_P` independently on the shared clock. For `FALLBACK_MERGED` use only `merged_comparator` during the interaction. Both [package variants](../../docs/asset-packages.md#交互事件包) use the independent `P_S1` and the actor's `actor_delta` at [handoff](../../docs/godot-delivery.md#交互事件播放包). Measurements before calibration, after timing/position alignment and after repair remain separate. Repairs affect copies only. Unobservable contact stays `unknown`. Inspect motion and seams even when the split passes.

## Command-line entry points

| Command | Scope |
| --- | --- |
| `node scripts/workbench.mjs agent interaction-event --input command.json --json` | Run from the repository root to work on the same events as the UI. See [command objects](../../docs/agent-client-tools.md#交互事件) |
| `python -m sprite_pipeline.coip.cli --root DIR` | Run from this tool directory for a separate experiment. Use `plan`, `run`, `eval`, `report` and `compare` for trials, or `vidu` for a single clip |
| `python cli.py` | Run from this directory for native single-subject jobs. Inspect local state with `list-presets`, `list-jobs` and `storage-status` |

### Single video clip

Keep the original session `--id` under the same `--root`. Supply absolute input paths or paths relative to that experiment directory.

| `vidu` subcommand | When to use it |
| --- | --- |
| `preview` | Inspect a request from `--first`, optional `--last` and `--prompt`, or a frozen `--plan`. This step makes no submission. Use `--mock-video` for a local fixture |
| `submit`, `poll` | After explicit approval, submit once with the matching `--approve` value. Poll separately. If the download host needs verification, confirm it before resuming with `poll --download-host HOST` |
| `recover` | Reconcile an original acknowledgement with `--proof`. Without evidence, preserve the unknown state |
| `export`, `compare` | Re-export completed jobs offline as PNG frames, a horizontal sheet, GIF and manifest. Compare variants using `--adaptive-key`, `--despill`, `--sampling active`, `--palette source` and `--foreground-masks` at export time |

Single-clip export produces video sprites. Use the Forge event workflow for a complete two-subject playback package.

### Legacy native jobs

With the virtual environment active, the bundled [fixture request](examples/create_job.json) and [diagnostic preset](presets/characters/README.md) support a small PowerShell exercise.

```powershell
$created = python cli.py create --request examples/create_job.json | ConvertFrom-Json
$jobId = $created.data.job.job_id
python cli.py generate --job $jobId
python cli.py safety --job $jobId --candidate 1
```

This request explicitly uses `fixture` and yields diagnostic output only. Inspect actual candidates and QA before approval, repair or export. The native UI retains [reference pixel editing and playback](docs/reference-canvas-and-playback.md). For an accepted PixelLab candidate, use `recover`. Use `attach-provider-job` only with a verified provider job ID.

| Native job task | Operation |
| --- | --- |
| Estimate cost and avoid duplicate jobs | Use `estimate` for PixelLab units. Each candidate may incur a separate charge. Reuse `--request-key` for the same creation request |
| Import existing animation | Create a job with `--provider import`. Use `ingest` for a PNG directory, GIF or sheet. For a sheet specify `--kind sheet --columns N` |
| Edit and export | `pixel-edit-frame` and `replace-frame` require the selected frame's `--base-sha256`. Review the current revision and explicitly approve before export |

If Windows blocks PowerShell scripts, use the CMD launcher in this directory, for example `.\harness.cmd list-presets`.

## Data and configuration

- Forge defaults to `work/sprite-pipeline/` for data and `outputs/sprite-pipeline/` for exports. Event sources live under `coip/sources/`. Anchors, ledgers and delivery files are separated by `coip/events/<id>/<revision>/` under the data root.
- Native CLI runs default to [per-user storage](../../docs/desktop-compatibility.md). Match `SPRITE_PIPELINE_DATA_DIR` and `SPRITE_PIPELINE_EXPORTS_DIR` when sharing an installation. The legacy `cli.py --root` option also changes preset lookup. The COIP `--root` option selects an experiment.
- Event videos use the server's `TOKENHUB_API_KEY` or protected TokenHub credentials. PixelLab uses `PIXELLAB_API_KEY` or saved credentials. See [planning and review settings](../../docs/sprite-generator.md). Keep secrets and signed download URLs out of examples and logs.
- On a fresh test server, `FORGE_COIP_OFFLINE=1` simulates events with a local clip switching between endpoints. Registered replays also require `FORGE_COIP_FIXTURES`. The switch applies only to Forge events. Check backend selection separately for other tools and standalone experiments.

Run `python -m pytest -q tests/coip` for COIP or `python -m pytest -q` for the full suite from the activated tool directory. See the [component license](LICENSE) and [third-party notices](../../THIRD_PARTY_NOTICES.md).

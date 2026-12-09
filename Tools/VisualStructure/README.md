# VisualStructure · Local SAM 2.1 segmentation and tracking

[中文说明](README.zh-CN.md) · [Forge](../../README.md) · [SpritePipeline](../SpritePipeline/README.md)

VisualStructure turns boxes and labeled points into visible masks and tracks them across frames. It runs in an isolated Python environment. Model inference is local. The initial installation downloads dependencies, upstream source and a checkpoint.

## When Forge uses it

- **Character animation.** [Visual structure review](../../docs/sprite-generator.md#角色视觉结构) lets you inspect parts, check their visible positions and correct observations.
- **Event setup.** [Stage registration](../SpritePipeline/sprite_pipeline/coip/event_stage.py) reuses compatible structure records by source hash, parser version, revision and mask integrity. Without a matching record Forge starts from the visible silhouette. You can adjust a box for the event without rerunning SAM.
- **Event delivery.** [Track separation](../SpritePipeline/sprite_pipeline/coip/event_delivery.py) uses the registered actor and prop images to prompt SAM on the decoded video before reducing it to the sprite grid. Missing worker Python or weights leads to `FALLBACK_MERGED` for a new clip. The independent final prop image is still available. Inspect the [playback verdict](../../docs/godot-delivery.md#交互事件播放包) before using a track independently.

## Install once, then verify locally

Use Node.js 22.13+, Git and **Python 3.12**. Start in the repository root after [Forge setup](../../README.md#开始使用). The installer defaults to the SpritePipeline virtual environment's Python **only to create a separate environment**. If that interpreter is a different version, point `FORGE_STRUCTURE_BOOTSTRAP_PYTHON` to a Python 3.12 executable first.

```sh
npm run visual-structure:setup
npm run visual-structure:check
```

On Windows and Linux, setup selects the CUDA build by default. For CPU-only installation choose `npm run visual-structure:setup -- --cpu` **instead of** the default setup. macOS uses the platform PyTorch packages. Keep Torch and SAM outside `Tools/SpritePipeline/.venv`.

The [runtime profile](runtime-profile.json) pins the upstream commit, configuration and SHA-256 of `sam2.1_hiera_tiny.pt`. The installer stores `venv/`, `sam2/`, `checkpoints/` and `device.json` under the ignored `work/visual-structure-runtime/`. The `:check` command verifies the local checkout revision, weights and dependencies, then runs a small device operation. It does not download missing files or measure segmentation accuracy.

Device selection follows the job's `device` field, then `FORGE_STRUCTURE_DEVICE`, then `device.json`. The `auto` setting tries available devices in CUDA, MPS, CPU order. A request for an unavailable explicit device fails. Check the receipt for the device actually used. See [device policy](compute.py) for the FP32 and MPS settings.

## Exercise the bridge offline

After setup, ensure FFmpeg and ffprobe are on PATH. From `Tools/SpritePipeline`, activate that tool's virtual environment and choose a fresh output directory.

```sh
python -m sprite_pipeline.coip.cli --root ../../work/readme-sam-demo demo --sam
```

The demo runs synthetic comparisons and adds a local SAM probe on one merged clip. Look for the `sam` section and the referenced `receipt.json` files under `sam-jobs/`. A completed probe includes both `segment` and `track` receipts, `paid_calls=0` and `source_unchanged=true`. An empty first-frame prediction can yield `unknown` before tracking starts. This probe checks the bridge. Inspect real output separately for contact and occlusion.

## Interface and limits

The [worker](worker.py) accepts `doctor`, `segment --job FILE` and `track --job FILE`. These job files are private to the calling service. [SamBridge](../SpritePipeline/sprite_pipeline/coip/sam_bridge.py) binds the source and model hashes, checks the paths, allocates a fresh output directory and validates the receipt and binary masks.

| Tracking mode | Prompt source |
| --- | --- |
| `whole` | One whole-subject prompt per owner. This is the library default |
| `auto-subparts` | Adds prompts for thin protrusions and local color contrast. Forge uses this mode for new event videos |
| `registered-parts` | Uses caller-supplied part masks with explicit `semantics_origin` |

The COIP bridge accepts at most 32 parts and 32 points per part, with 1–128 same-size PNG frames at up to 240 FPS. The worker grid has a maximum edge of 1024 px. [Dual-track processing](../SpritePipeline/sprite_pipeline/coip/dual_track.py) records the mapping for larger videos and maps masks back to native coordinates. It unions parts within each subject and leaves cross-subject intersections unresolved. Masks describe visible pixels. Inspect the sequence to check grip quality and gaps behind occluders.

SAM 2 source and weights are distributed separately under Apache-2.0. Review the [third-party notices](../../THIRD_PARTY_NOTICES.md) before redistribution.

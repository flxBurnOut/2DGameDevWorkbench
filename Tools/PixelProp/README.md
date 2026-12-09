# PixelProp · Transparent pixel-art props

[中文说明](README.zh-CN.md) · [Forge](../../README.md) · [Workbench import](../../docs/prop-art.md#导入与转换为动画原图)

Convert one prop image into a **64×64 or 128×128 transparent PNG**. Conversion runs locally without a model, API key or running Forge service. The input, recipe and algorithm version identify a reproducible pixel result.

| Input | Recommended workflow |
| --- | --- |
| Large prop illustration | Convert in the interactable editor or use the CLI below. The Forge conversion path always produces 128×128 |
| Ready-to-use transparent PNG | Import it directly into an interaction event. The single-prop reference importer separately requires 128×128 |
| Registered start and end states, or frames from a video | Preserve the shared grid. PixelProp crops and fits each image independently, which can shift relative positions. For video processing see [SpritePipeline](../SpritePipeline/README.md) |

## Reproduce the bundled example

From the repository root, run `npm run sprite-pipeline:setup` once. Create an empty `work/pixelprop-demo/` directory before running these commands. Parent directories must exist. Existing output files with the same name will be overwritten.

```sh
npm run pixel-prop -- convert Tools/PixelProp/examples/battery.png -o work/pixelprop-demo/prop.png --recipe Tools/PixelProp/examples/recipe.json --report work/pixelprop-demo/report.json --compare work/pixelprop-demo/compare.png
npm run pixel-prop -- inspect work/pixelprop-demo/prop.png
```

The [512 px source](examples/battery.png) and [default recipe](examples/recipe.json) reproduce the [128 px example](examples/battery-128.png). Check `pixelSha256` against [golden.json](examples/golden.json). Expect 128×128, 14 visible colors and zero semitransparent pixels. Inspect thin lines and small controls in `compare.png`, which shows the source alongside a 4× nearest-neighbor preview.

## Standalone installation and Python API

Requires Python 3.11+ and Pillow 11 or 12. For standalone use, run these commands in your chosen Python environment from the repository root.

```sh
python -m pip install ./Tools/PixelProp
pixel-prop inspect Tools/PixelProp/examples/battery-128.png
```

```python
from pathlib import Path
from pixel_prop import Recipe, convert, inspect

source = Path("Tools/PixelProp/examples/battery.png").read_bytes()
result = convert(source, Recipe(size=128, colors=24))
assert inspect(result.png)["pixelSha256"] == result.report["pixelSha256"]
```

The Python API returns image bytes in `result.png` and `result.compare` and a dictionary in `result.report`. It leaves file output to the caller.

## Inputs and recipe

Supply one PNG, WebP or JPEG frame with a longest edge of at most 4096 px. A fully opaque input requires an exact color key such as `--background "key:#ffffff"`. Every matching pixel becomes transparent, including matches inside the subject. Clean up compression noise separately. Empty inputs, invisible results and fully opaque outputs are rejected.

Command-line flags override recipe fields. See the [complete default recipe](examples/recipe.json).

| Field | Default and options |
| --- | --- |
| `size`, `padding`, `fit`, `anchor` | 128 or 64, default 4 px padding (0–16), proportional `contain` fit and `bottom` or `center` alignment |
| `resample` | `area` uses premultiplied-alpha box averages, `dominant` selects the most frequent visible color in each region, `nearest` uses nearest-neighbor sampling |
| `alphaThreshold` | 128 by default, range 1–254. Use `--alpha-threshold` on the CLI |
| `colors`, `palette` | 24 by default, range 2–64. With no palette, 0 skips quantization. A supplied palette takes precedence. Use a list of `#RRGGBB` values or a JSON list file. Relative paths in a recipe are resolved from its directory. Only the workbench resolves `object:<id>` |
| `dither`, `removeIsolated` | Floyd–Steinberg dithering defaults to off. Cleanup defaults to on. It recolors neighboring specks and clears a pixel only when all eight neighbors are transparent. Use `--no-remove-isolated` for intentional detached dots |
| `outline`, `background` | Outline defaults to `none`. Choose `dark` or `#RRGGBB` for a one-pixel outer contour. Background defaults to `alpha` and also supports exact color keying |

The pipeline crops the visible bounds, fits and positions the image, thresholds alpha, quantizes colors with OKLab palette mapping, cleans up specks and applies the outline. PNG bytes can differ between compression libraries. For comparisons across machines use `pixelSha256` over decoded RGBA. The report also includes source and output file hashes, recipe hash, algorithm version, bounds and warnings.

Normal CLI output is JSON. Exit code 0 indicates success, 2 reports an invalid argument or recipe, and 3 reports an invalid image or file I/O failure. Run `npm run test:pixel-prop` from the repository root to check the pixel baseline and edge cases.

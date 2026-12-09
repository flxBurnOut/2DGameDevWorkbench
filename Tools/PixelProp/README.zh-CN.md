# PixelProp · 像素物品转换器

[English](README.md) · [Forge 首页](../../README.md) · [工作台导入流程](../../docs/prop-art.md#导入与转换为动画原图)

把一张独立的物品图转换为 **64×64 或 128×128 的透明 PNG**。所有处理在本机完成，无需模型、密钥或运行中的 Forge 服务。输入、配方和算法版本相同，即可核对转换后的像素。

| 素材 | 推荐用法 |
| --- | --- |
| 需要缩小的大图 | 在「交互物编辑」的「获取图片」中转换，或使用下面的 CLI。工作台转换固定输出 128×128 |
| 已经合适的透明 PNG | 可直接导入交互事件。单主体物品原图导入另要求 128×128 |
| 已经配准的初态与终态，或一组视频帧 | 保留共同网格。PixelProp 会逐图裁切透明留白并重新摆放，分别转换会改变相对位置。视频帧处理见 [SpritePipeline](../SpritePipeline/README.zh-CN.md) |

## 用仓库样例验证转换

在仓库根目录执行一次 `npm run sprite-pipeline:setup`，创建空目录 `work/pixelprop-demo/`，随后运行以下命令。输出目录须已存在，同名输出会被覆盖。

```sh
npm run pixel-prop -- convert Tools/PixelProp/examples/battery.png -o work/pixelprop-demo/prop.png --recipe Tools/PixelProp/examples/recipe.json --report work/pixelprop-demo/report.json --compare work/pixelprop-demo/compare.png
npm run pixel-prop -- inspect work/pixelprop-demo/prop.png
```

用 [512 px 源图](examples/battery.png)和[默认配方](examples/recipe.json)可复现[128 px 样例](examples/battery-128.png)。对照 [golden.json](examples/golden.json) 的 `pixelSha256`，检查是否得到 128×128、14 种可见颜色、0 个半透明像素。`compare.png` 提供原图与 4 倍最近邻预览，采用前请检查细线、按钮或把手是否仍然清楚。

## 独立安装与 Python 调用

需要 Python 3.11+ 和 Pillow 11 或 12。若不使用 Forge，直接在仓库根目录的目标 Python 环境中安装。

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

`result.png` 和 `result.compare` 是图片字节，`result.report` 是字典。Python 接口不自动写出结果文件。

## 配方与输入限制

输入支持单帧 PNG、WebP 和 JPEG，长边最多 4096 px。全不透明图需提供 `--background "key:#ffffff"` 一类的精确色键。所有同色像素都会透明化，主体内部也受影响。带压缩色差的背景需先单独清理。全透明输入、处理后主体消失或输出全不透明都会报错。

命令行选项覆盖配方中的同名字段。完整默认值见[配方文件](examples/recipe.json)。

| 字段 | 默认值与可选项 |
| --- | --- |
| `size`、`padding`、`fit`、`anchor` | 128 或 64，留白默认 4 px（0–16），等比 `contain`，默认底部 `bottom`，可选居中 `center` |
| `resample` | `area` 按预乘 Alpha 做区域平均，`dominant` 选区域内最常见的可见颜色，`nearest` 最近邻采样 |
| `alphaThreshold` | 默认 128，可设 1–254。CLI 使用 `--alpha-threshold` |
| `colors`、`palette` | 默认 24 色，支持 2–64。未指定调色板时设 0 可跳过量化。指定调色板优先，支持 `#RRGGBB` 数组或 JSON 列表文件。配方内相对路径按配方目录解析。`object:<id>` 由工作台解析 |
| `dither`、`removeIsolated` | Floyd–Steinberg 抖动默认关闭。孤点清理默认开启，会重着色邻近杂点，仅将八邻域无可见邻居的孤点清为透明。可用 `--no-remove-isolated` 保留独立小点 |
| `outline`、`background` | 描边默认 `none`，可用 `dark` 或 `#RRGGBB` 加一像素外轮廓。背景默认 `alpha`，另支持精确色键 |

转换依次完成可见区域裁切、等比缩放和定位、透明度二值化、颜色量化与 OKLab 映射、孤点清理和外描边。文件字节可能随压缩库变化，跨机器核验优先比较解码后 RGBA 的 `pixelSha256`。报告还包含源文件和输出文件哈希、配方哈希、算法版本、可见边界与警告。

CLI 正常输出 JSON。退出码 0 表示成功，2 表示参数或配方错误，3 表示输入图片或文件读写错误。在仓库根目录运行 `npm run test:pixel-prop` 可验证像素基准与边界情况。

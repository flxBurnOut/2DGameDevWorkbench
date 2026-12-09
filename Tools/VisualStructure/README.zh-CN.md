# VisualStructure · 本机 SAM 2.1 分割与跟踪

[English](README.md) · [Forge 首页](../../README.md) · [SpritePipeline](../SpritePipeline/README.zh-CN.md)

VisualStructure 根据框选区域和正负样本点生成可见区域掩码，并在后续帧跟踪这些区域。它使用独立的 Python 环境。首次安装需下载依赖、上游源码和权重，模型推理在本机运行。

## Forge 在哪里使用它

- **角色动画**　在[角色视觉结构](../../docs/sprite-generator.md#角色视觉结构)中核对部件、查看逐帧可见位置和纠正观测。
- **交互事件摆位**　[舞台模块](../SpritePipeline/sprite_pipeline/coip/event_stage.py)按原图哈希、解析器版本、修订号和掩码完整性核对已有结构。没有匹配记录时先用可见轮廓。本次事件的部件框可以手动调整，无需重新运行 SAM。
- **交互事件交付**　[事件拆层](../SpritePipeline/sprite_pipeline/coip/event_delivery.py)根据配准后的角色图与物件图生成提示，在视频缩回精灵网格前跟踪双方。处理新视频时若缺少独立运行环境或权重，工作台会标明 `FALLBACK_MERGED`，保留合体播放和独立物件终态。接入前请核对[播放包判定](../../docs/godot-delivery.md#交互事件播放包)。

## 安装与本机检查

准备 Node.js 22.13+、Git 和 **Python 3.12**。完成 [Forge 安装](../../README.md#开始使用)后，在仓库根目录执行以下命令。安装器默认借用 SpritePipeline 虚拟环境的 Python 创建新环境。若它的版本与 3.12 不符，先把 `FORGE_STRUCTURE_BOOTSTRAP_PYTHON` 指向 Python 3.12 可执行文件。

```sh
npm run visual-structure:setup
npm run visual-structure:check
```

Windows 和 Linux 默认安装 CUDA 版。仅用 CPU 时，将第一条改为 `npm run visual-structure:setup -- --cpu`。macOS 使用平台对应的 PyTorch 包。请将 Torch 和 SAM 保留在独立环境中。

[运行配置](runtime-profile.json)锁定上游提交、模型配置和 `sam2.1_hiera_tiny.pt` 的 SHA-256。独立环境 `venv/`、源码 `sam2/`、权重 `checkpoints/` 和设备配置 `device.json` 位于 Git 忽略的 `work/visual-structure-runtime/`。检查命令会核对本地源码版本、权重和依赖，并在所选设备上执行一次小规模计算。它不会补下载缺失文件，也不评价分割精度。

设备选择依次读取作业的 `device`、环境变量 `FORGE_STRUCTURE_DEVICE` 和 `device.json`。选择 `auto` 时按 CUDA、MPS、CPU 顺序选择可用设备。显式指定的设备不可用时会报错。实际设备以回执为准。FP32 与 MPS 的实现见[设备策略](compute.py)。

## 用离线样例验证分割和跟踪

安装完成后，确保 PATH 中有 FFmpeg 与 ffprobe。进入 `Tools/SpritePipeline` 并激活该工具的虚拟环境，使用新的输出目录运行以下命令。

```sh
python -m sprite_pipeline.coip.cli --root ../../work/readme-sam-demo demo --sam
```

演练完成合成样例对照后，会对其中一个合体片段执行本地 SAM 检查。查看返回值中的 `sam` 和 `sam-jobs/` 下对应的 `receipt.json`。完成时应有 `segment` 与 `track` 两份回执，均为 `paid_calls=0`、`source_unchanged=true`。首帧分割为空时可能在跟踪前返回 `unknown`。这项检查验证服务连接和掩码处理，实际动作还需逐帧观察接触与遮挡。

## 输入、输出与限制

[工作进程](worker.py)支持 `doctor`、`segment --job FILE` 和 `track --job FILE`。作业文件由调用服务创建。[SamBridge](../SpritePipeline/sprite_pipeline/coip/sam_bridge.py)绑定素材与模型哈希，检查路径，分配独立输出目录，并核对回执和二值掩码。

| 跟踪模式 | 提示来源 |
| --- | --- |
| `whole` | 对两个主体分别提供整体提示，作为库函数默认值 |
| `auto-subparts` | 从细长突出部和局部颜色对比补充提示，工作台新事件采用此模式 |
| `registered-parts` | 由调用方提供预先登记的部件掩码，并明确记录来源 `semantics_origin` |

COIP 桥接层最多接收 32 个部件，每个部件最多 32 个点。跟踪输入为 1–128 张同尺寸 PNG，帧率不超过 240 FPS。工作网格长边上限为 1024 px。对于更大的视频，[双轨处理模块](../SpritePipeline/sprite_pipeline/coip/dual_track.py)会记录坐标映射，并将掩码映回原生坐标。同一主体的部件取并集，两主体重叠像素保留为归属未定。掩码只反映可见区域，握持是否正确、遮挡后有无缺口仍需结合画面检查。

SAM 2 源码与权重按 Apache-2.0 单独分发。再分发前请核对[第三方声明](../../THIRD_PARTY_NOTICES.md)。

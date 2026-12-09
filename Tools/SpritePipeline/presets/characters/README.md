# Character presets · 角色预设

[SpritePipeline](../../README.md) · [中文说明](../../README.zh-CN.md) · [角色原图](../../../../docs/reference-art.md)

Use a preset when you want to reuse the same character in single-subject animation jobs. For a [Forge interaction event](../../../../docs/workbench-interface.md#交互事件), you can import a transparent PNG directly.

角色预设用于在多次单主体制作中复用同一角色。只想先试一次交互事件时，可以直接导入透明 PNG。仓库公开的 [diagnostic_dummy](diagnostic_dummy/character.json) 只用于诊断，个人角色素材留在本机。

## Create a local preset

1. Choose a unique ID using lowercase letters, digits and underscores. In the active data directory, create `characters/<id>/`. Forge normally uses `work/sprite-pipeline/characters/`. For standalone paths see [storage settings](../../README.md#data-and-configuration).
2. Copy the [JSON template](_template/character.example.json) into the new folder as `character.json`. Match the ID to the directory name. Replace the example appearance, facing and anchor with values for your own art.
3. Add `idle_reference.png` with visible artwork on a transparent 64×64 or 128×128 canvas. Match `cell_width` and `cell_height` to the PNG. Keep the anchor inside the canvas. Supply `master`, `palette` or `silhouette` only when those files exist.
4. From `Tools/SpritePipeline` in the activated environment, run `python cli.py list-presets` against the same data directory. Check the listed source, path and `valid` flag. A user preset takes priority over a bundled preset with the same ID.

## 本地配置要点

- 使用 Forge 默认路径时，最小目录为 `work/sprite-pipeline/characters/<id>/`，里面放 `character.json` 和 `idle_reference.png`。独立 CLI 的默认目录不同，先用 `python cli.py storage-status` 核对。使用便携模式 `--root DIR` 时，预设目录为 `DIR/presets/characters/`。
- 从[模板](_template/character.example.json)复制后修改角色 ID、显示名、外观、朝向和锚点。目录名与角色 ID 一致，仅用小写字母、数字和下划线。图像宽高都应为 64 或都为 128。锚点须在画布内，缺少的可选文件保留 `null`。
- 在同一数据目录下用 `python cli.py list-presets` 检查来源、路径和有效标记。用户目录下的同名预设优先。参考图和配置检查通过后，再在工作台里查看实际外观。

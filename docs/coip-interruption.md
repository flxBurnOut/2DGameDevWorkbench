# COIP 中断同步诊断（实验）

这项诊断回答一个具体问题。假设游戏在手部与物件共同向右移动到半程时打开一个永久开关，角色在某个播放槽退出后，留下的物件画面能否与开关状态一致？

**结果供作者复核。** 代理实验记录只用于复现和排查差异。是否采用这条游戏规则、如何解释画面、能否形成论文结论，都由作者决定。算法无法判断真实握持或动作因果，也无法评价视觉自然度。

## 在工作台中查看

1. 在「交互事件」中分别框选浅色手套和红色或粉红色工作标记。仅支持工作标记右缘单向向右移动的平移、平面旋转或铰接展开。
2. 展开「交互时序与重建实验」，指定接触时段，勾选「中断时的开关同步诊断（实验）」。冻结前可看到参考图不适用的提示。参考图通过预检后仍需检查原片时钟、可见性和实际候选。
3. 按原流程完成一次事件交付后，在播放区展开「中断同步实验」。点击图下的原帧编号可暂停并定位现有播放包。纵线对应当前原帧，横虚线对应半程。两条曲线分别为截至每个原帧、在所有可行解释中能达到的最小和最大共同位移。
4. 分别查看「单独复核过线时间槽」和「中断后保留物件的模拟方案」。前者只判断过线时间，后者还要求留下的物件画面与开关一致。两个目标可以给出不同的读数问题。每个目标至多询问一次。原图缺失、哈希不符、标记被遮住或读数精度不足时，请保留未决。

每个问题的读数是相对参考图右缘的位移。图中虚线标出起点，实线标出问题阈值。等于阈值算作达到。只有读数误差**严格小于**显示的容差，两种假设下的方案才都有保证。展开一个分支只查看模拟结果，不会保存回答。

诊断默认关闭。启用后参数随事件冻结，诊断本身不发出模型请求，视频生成仍沿用原有授权流程。原始测量、修补、质量门槛、播放包索引、轨道像素和终态规则保持不变。诊断不会补画遮挡、绑定游戏逻辑或批准交付。

## 离线试验

在已安装 [SpritePipeline](../Tools/SpritePipeline/README.zh-CN.md) 及其测试依赖的 Python 环境中，从仓库根目录运行。下列命令只读取[合成数值样例](../Tools/SpritePipeline/examples/interruption.json)和本地测试数据。

```sh
cd Tools/SpritePipeline
python -m sprite_pipeline.coip.interruption examples/interruption.json --summary
python -m sprite_pipeline.coip.interruption examples/interruption.json --physics-hz 120 --summary
python -m pytest -q tests/coip/test_interruption.py tests/coip/test_interruption_observer.py
```

样例有 25 个原帧和 8 个播放槽，编号均从 0 开始。行程为 15 px，允许的物件观测冲突为 0 帧。共同位移最早在原帧 #12、最晚在 #14 达到 7.5 px。这两个时间都落在时间槽 #4，但该槽开始时还无法保证已经过线。

| 物理频率 | 实验结果 | 原因 |
| --- | --- | --- |
| 60 Hz | `review` | 槽 #5 的首个物理步在 633.33 ms，超过最早过线时间 500 ms 加上 125 ms 延迟预算 |
| 120 Hz | `direct` | 槽 #5 恰好在 625 ms 切换。模拟将槽 #4 的原帧由 #14 换成 #11，最大相邻跳幅从 15 px 降为 12 px |

可把输入换成含有 `interaction_quality.interruption.replay` 的 `measurements.json`。按原参数重算或在命令行覆盖参数，均不会变更事件。只提供数值时，调用方负责保证 `retained_mpx` 确实来自已核验的独立物件图层。省略它仍可分析位移与歧义。

如本地有经授权的数值实验目录，可另外使用下列入口。目录内的原始对照表仅供最后一步比对，算法的输入不包含动作标签或人工判断。

```sh
python -m sprite_pipeline.coip.interruption "$STUDY_DIR" --physics-hz 120 --summary
python -m sprite_pipeline.coip.interruption "$STUDY_DIR" --check-study
```

- 首条命令从 `inputs.csv` 读取 `code,t,pos,shared_none,hand,gap`，从 `prop_progress.csv` 读取 `code,dual,verified,edge,indices`。`pos`、`hand`、`gap` 使用千分之一像素，`edge` 使用相对起点的整像素。`shared_none` 是允许的候选编号。
- 第二条命令逐一重算 `check_interval_cases.csv` 和 `check_query_cases.csv` 里每种冲突预算和测量误差组合。比对过线判定、末帧上下界、原帧与时间槽范围、固定槽标志、同轨迹反例存在性和一次二分读数能否确定时间槽。字段不一致返回退出码 1，输入不完整返回 2。数值复现不涉及重新解码、重新分割或独立评审。

## 参数与记录

Web、Forge CLI 和 MCP 共用 `spec.interaction.interruption`。传入空对象采用以下默认值。外层 `interaction` 保留 `version: 1` 和 `contact`，普通响应延迟 `max_delay_ms` 与实验开关延迟分开计算。

| 字段 | 默认值 | 含义 |
| --- | ---: | --- |
| `fault_budget` | 1 | 整段允许违反物件观测的帧数，范围 0 至 2 |
| `hand_error_mpx` | 1000 | 每个可见手部质心的独立误差半径 |
| `gap_error_mpx` | 0 | 最近间距的误差半径 |
| `answer_error_mpx` | 0 | 复核问题所需容纳的人工读数误差 |
| `physics_hz` | 60 | 物理更新频率，范围 8 至 1000 Hz |
| `max_lag_ms` | 125 | 相对最早可能过线时刻的延迟上限，范围 0 至 1000 ms |

`_mpx` 表示千分之一像素。数值字段均为整数，三个误差半径的范围均为 0 至 100000。离线参数把下划线换成短横线，如 `--hand-error-mpx 500`。

结果位于 `measurements.json` 的 `interaction_quality.interruption`。`status=experimental`、`mode=shadow`、`applied_to_playback=false`、`applied_to_measured_tracks=false` 表明记录的用途。`source_indices` 对应实际交付。`synchronization` 下的 `indices` 只对应模拟方案。

| 字段 | 解释 |
| --- | --- |
| `decision` | `yes` 表示所有可行解释都过线，`no` 表示按可见增量均未过线，`maybe` 表示两种结果都可行。`conflict` 表示没有可行轨迹，`unavailable` 表示条件不足或达到计算上限 |
| `native_range`、`slot_range` | 首次过线的两端。`null` 表示存在不过线的解释。`slot_range` 按原片时间分箱，不等于可发出开关的槽 |
| `prefix_mpx`、`feasible_poses` | 每个前缀的最小和最大共同位移、能延伸为完整轨迹的候选编号。不同前缀的极值可能来自不同轨迹 |
| `witnesses` | 完整物件轨迹相同、手部读数或间距判定不同的成对反例。`through` 是比较的前缀末帧。`witness_status=product_limit` 时搜索未完成 |
| `disputed_rgba_pixels` | 可行候选之间的像素分歧数和其中被角色完全遮挡的数量。全透明像素的 RGB 先归零。没有分歧也不能证明隐藏材质正确 |
| `synchronization.action` | `direct` 表示有共同方案，`ask` 表示一次读数的两个分支都有方案，`review` 表示暂不提供方案。`worst_lag_ms` 保存精确有理数字符串 |

## 计算边界

- [观测](../Tools/SpritePipeline/sprite_pipeline/coip/interruption/markers.py)使用按同一 L1 位移配准的原片。手部质心与最近间距分别记录。缺少标记时保留可见手部。跨越手部缺测的边不累计位移，历史峰值仍保留。缺测无法证明分离。
- [候选集合](../Tools/SpritePipeline/sprite_pipeline/coip/interruption/observer.py)比较实际生成的 RGBA 模板与接触保护前的净化观测。排除角色外扩 2 px 后的覆盖区。对归属未知的像素，在每对候选之间共用同一取舍。由此得到保守的候选集合。所有后续界限都以给定模板、观测集合和误差模型为条件。
- [共同位移](../Tools/SpritePipeline/sprite_pipeline/coip/interruption/travel.py)对完整、不倒退的姿态轨迹计算。首尾不强制归位。一条边的任一端点在 4 px 内才有接近证据。手部只计刷新历史最大值的增量，物件只计正向行程。两者允许相隔一个原生采样间隔，每份增量至多使用一次。上下界分别使用最小覆盖和最大匹配计算。
- [同步模拟](../Tools/SpritePipeline/sprite_pipeline/coip/interruption/synchronization.py)限于一秒等间隔原片、8 个播放槽和从零相位开始的物理时钟。第一次显示切换后的画面不得早于最晚可能过线时刻。物理步向上取整，画面和开关须在同一步更新。首尾固定，原帧严格递增，开关前后要同时符合源时间和保留物件的右缘位置。最大相邻跳幅不得增加。
- 模拟换帧排除已识别的风险帧。对原选帧已覆盖的每个采样事件，以及在原片和交付轨上同时可见的接触证据，各保留至少一帧。离线记录中的 `required_groups` 逐组列出可选原帧编号。
- 合体、分割回退、逐帧完整 RGBA 无法核验、原选帧存在缺失或选中风险帧时，不提供独立物件同步方案。原有接触、画面和采样告警仍须单独复核。超出 64 个原帧、64 个姿态或内部计算预算时不会用截断后的候选给出确定判断。

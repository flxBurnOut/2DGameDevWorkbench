# 2D production review

Use this guide when judging artwork or animation visually. For tool routing and execution, see the [production Skill](../../.agents/skills/2d-game-workbench/SKILL.md).

Judge against the user's current request and the selected asset. A stylistic preference is a valid editing goal even when the original is usable; keep the user's goal separate from optional polish.

| Subject | What to check |
| --- | --- |
| Character / prop | Identity, silhouette, proportions, equipment, facing, readable details at game scale, and clean transparent edges on contrasting backgrounds |
| Animation | Required events and ending, coherent force and motion, stable appearance/equipment, intentional holds/transitions; loop seam only for looping clips |
| Actor and prop event | Watch the composite in order. Identify first visible contact, onset of the prop response, sustained contact or release, and the handoff to the persistent object. Look for gaps, early activation, sliding or stretching. Keep occluded observations unknown. |
| Event delivery | Check the verdict before judging layers. For PASS_DUAL_TRACK inspect each track alone for missing details, holes and borrowed pixels, then recombine on the same clock. For FALLBACK_MERGED inspect the composite and independent terminal prop, and report the limitation. |
| Local adjustment | Requested change, preserved context, temporal/spatial seams, and whether the alternative better serves the user's goal |
| Scene | Composition, scale, occlusion, and placement in the saved version; verify collision and behavior via their own data and checks |

For motion, inspect the full ordered sequence at its actual FPS and examine key frames closely (a single GIF first frame is not enough). Compare adjustments side by side with the original and neighboring frames or pixels. Report what is visible, which frames or regions support it, and any uncertainty.

For [interaction events](../guides/interaction-event.md), distinguish native frame indices from sampled playback slots. Inspect the transition into the final static pose, including the penultimate native frame when available. Keep original (`Pre_Calibration`), aligned (`Post_L1`), locally repaired (`after_local_repair`), and kinematic-recovery (`kinematic_reconstruction`, with `delivered_source` and `applied_to_measured_tracks=false`) measurements separate. A passing split or a frozen endpoint alone cannot establish correct motion, contact or game integration.

Keep clear defects separate from stylistic preferences or insufficient evidence, and treat provider review reports as supplementary evidence. Note which technical, visual, or target-engine checks were actually performed, proportional to the task.

For reviewer accuracy or cost experiments, see [review evaluation](../../docs/sprite-review-evaluation.md).

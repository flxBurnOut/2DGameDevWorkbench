import type { Draft } from './client';

export function InteractionTiming({
  draft,
  locked,
  edit,
}: {
  draft: Draft;
  locked: boolean;
  edit: (patch: Partial<Draft>) => void;
}) {
  return (
    <details>
      <summary>交互时序与重建实验</summary>
      <fieldset className="ev-timing" disabled={locked}>
        <label>
          <input
            type="checkbox"
            checked={!!draft.interaction}
            onChange={(e) =>
              edit({
                interaction: e.target.checked
                  ? {
                      version: 1,
                      contact: [0.25, 0.75],
                      contact_first: draft.motion === 'hinge_swing',
                    }
                  : undefined,
              })
            }
          />
          指定需要持续接触的时段
        </label>
        {draft.interaction && (
          <>
            {(['开始', '结束'] as const).map((text, index) => (
              <label key={text}>
                接触{text}（%）
                <input
                  type="number"
                  min={0}
                  max={100}
                  step={1}
                  value={Number(
                    (draft.interaction!.contact[index] * 100).toFixed(3),
                  )}
                  onChange={(e) => {
                    const interaction = draft.interaction!;
                    const contact: [number, number] = [...interaction.contact];
                    contact[index] = Number(e.target.value) / 100;
                    edit({ interaction: { ...interaction, contact } });
                  }}
                />
              </label>
            ))}
            <label>
              <input
                type="checkbox"
                checked={!!draft.interaction.response}
                onChange={(e) =>
                  edit({
                    interaction: {
                      ...draft.interaction!,
                      response: e.target.checked
                        ? [...draft.interaction!.contact]
                        : null,
                    },
                  })
                }
              />
              指定物件开始响应的时段
            </label>
            {draft.interaction.response &&
              (['最早', '最晚'] as const).map((text, index) => (
                <label key={text}>
                  {text}响应（%）
                  <input
                    type="number"
                    min={0}
                    max={100}
                    step={1}
                    value={Number(
                      (draft.interaction!.response![index] * 100).toFixed(3),
                    )}
                    onChange={(e) => {
                      const interaction = draft.interaction!;
                      const response: [number, number] = [
                        ...interaction.response!,
                      ];
                      response[index] = Number(e.target.value) / 100;
                      edit({ interaction: { ...interaction, response } });
                    }}
                  />
                </label>
              ))}
            <label>
              允许延迟（毫秒）
              <input
                type="number"
                min={0}
                max={1000}
                step={1}
                placeholder="未指定"
                value={draft.interaction.max_delay_ms ?? ''}
                onChange={(e) =>
                  edit({
                    interaction: {
                      ...draft.interaction!,
                      max_delay_ms:
                        e.target.value === '' ? null : Number(e.target.value),
                    },
                  })
                }
              />
            </label>
            <label>
              <input
                type="checkbox"
                checked={!!draft.interaction.contact_first}
                onChange={(e) =>
                  edit({
                    interaction: {
                      ...draft.interaction!,
                      contact_first: e.target.checked,
                    },
                  })
                }
              />
              要求接触后物件才响应
            </label>
            <label>
              <input
                type="checkbox"
                checked={!!draft.interaction.send_timing}
                onChange={(e) =>
                  edit({
                    interaction: {
                      ...draft.interaction!,
                      send_timing: e.target.checked,
                    },
                  })
                }
              />
              将时序说明加入模型提示词
            </label>
            <label>
              <input
                type="checkbox"
                checked={!!draft.interaction.reversible}
                onChange={(e) =>
                  edit({
                    interaction: {
                      ...draft.interaction!,
                      reversible: e.target.checked,
                    },
                  })
                }
              />
              允许物件反向运动
            </label>
            <label>
              <input
                type="checkbox"
                checked={draft.interaction.sampling === 'events'}
                onChange={(e) =>
                  edit({
                    interaction: {
                      ...draft.interaction!,
                      sampling: e.target.checked ? 'events' : 'uniform',
                    },
                  })
                }
              />
              按接触与响应选帧
            </label>
            <label>
              <input
                type="checkbox"
                checked={draft.interaction.solver === 'joint'}
                onChange={(e) =>
                  edit({
                    interaction: {
                      ...draft.interaction!,
                      solver: e.target.checked ? 'joint' : 'baseline',
                    },
                  })
                }
              />
              结合接触证据求解物件轨迹
            </label>
            <label>
              <input
                type="checkbox"
                checked={!!draft.interaction.interruption}
                onChange={(e) =>
                  edit({
                    interaction: {
                      ...draft.interaction!,
                      interruption: e.target.checked ? {} : undefined,
                    },
                  })
                }
              />
              中断时的开关同步诊断（实验）
            </label>
            {draft.interaction.interruption && (
              <div className="ev-switch-settings">
                <small>
                  适用于 1 秒单向动作，需分别框选浅色手套和向右移动的红色标记。
                  以共同位移达到一半行程为假设开关点。仅供作者复核，保留原播放和交付。
                </small>
                {(draft.motion === 'in_place' || draft.interaction.reversible) && (
                  <small>当前动作不符合单向移动条件，将跳过诊断。</small>
                )}
                {([
                  ['physics_hz', '物理更新频率（Hz）', 60, 8, 1000, 1],
                  ['max_lag_ms', '开关最晚延迟（毫秒）', 125, 0, 1000, 1],
                  ['fault_budget', '允许冲突的原帧数', 1, 0, 2, 1],
                  ['hand_error_mpx', '手部位置误差（px）', 1000, 0, 100, 1000],
                  ['gap_error_mpx', '间距误差（px）', 0, 0, 100, 1000],
                  ['answer_error_mpx', '人工读数误差（px）', 0, 0, 100, 1000],
                ] as const).map(([key, title, fallback, min, max, unit]) => (
                  <label key={key}>
                    {title}
                    <input
                      type="number"
                      min={min}
                      max={max}
                      step={1 / unit}
                      value={(draft.interaction!.interruption![key] ?? fallback) / unit}
                      onChange={(e) => {
                        const interaction = draft.interaction!;
                        const value = e.target.value === '' ? undefined : Math.round(Number(e.target.value) * unit);
                        edit({ interaction: { ...interaction, interruption: {
                          ...interaction.interruption, [key]: value,
                        } } });
                      }}
                    />
                  </label>
                ))}
              </div>
            )}
            <label>
              <input
                type="checkbox"
                checked={draft.interaction.grip === 'wrapped'}
                onChange={(e) =>
                  edit({
                    interaction: {
                      ...draft.interaction!,
                      grip: e.target.checked ? 'wrapped' : 'actor_front',
                    },
                  })
                }
              />
              绕握物件，保留合体播放与独立终态
            </label>
            {(
              [
                ['temporal', '前后帧辅助归属'],
                ['palette', '稳定局部颜色'],
                ['raster', '细杆连通性保护'],
                ['matte', '背景切换滞回（可能损失边缘）'],
              ] as const
            ).map(([key, label]) => (
              <label key={key}>
                <input
                  type="checkbox"
                  checked={
                    draft.interaction!.enhancements?.includes(key) ?? false
                  }
                  onChange={(e) => {
                    const interaction = draft.interaction!;
                    const current = interaction.enhancements || [];
                    edit({
                      interaction: {
                        ...interaction,
                        enhancements: e.target.checked
                          ? [...current, key]
                          : current.filter((v) => v !== key),
                      },
                    });
                  }}
                />
                {label}
              </label>
            ))}
            <small>
              时段按动画总时长计算。未勾选提示词时，时序仅供本地使用。
            </small>
          </>
        )}
      </fieldset>
    </details>
  );
}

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

'use client';
/* oxlint-disable next/no-img-element -- Anchor images are local PNGs on an integer pixel grid. */
import { useEffect, useRef, useState } from 'react';
import { ArrowRight, Settings2, History } from 'lucide-react';
import { motionRequest } from '../sprite-generator/open-motion-model';
import { InteractionTiming } from './interaction-timing';
import {
  MotionModelSettings,
  type MotionConfiguration,
} from '../sprite-generator/motion-model-settings';
import { Reference } from './reference';
import { Playback } from './playback';
import {
  bridgeIdentity,
  eventCall,
  formatApprovedColors,
  freezeBlocker,
  imageUrl,
  initial,
  normalizeEventSpec,
  parseApprovedColorsInput,
  source,
  type Art,
  type Draft,
  type EventData,
  type EventSpec,
  type Preview,
  type Recent,
  type Role,
} from './client';
import '../sprite-generator/open-motion.css';
import './workspace.css';

const operations = {
  translate: '平移',
  hinge_swing: '铰接展开',
  rotate_2d: '平面旋转',
  in_place: '原位切换',
};
const states: Record<string, string> = {
  draft: '待调整',
  frozen: '待确认',
  submitted: '已提交',
  processing: '拆分图层中',
  completed: '已交付',
  unknown: '回执待核对',
  failed: '生成失败',
  attention_required: '交付待恢复',
  stale: '需要刷新结构',
};

function InitialPair({
  preview,
  draft,
  waitMessage,
}: {
  preview?: Preview;
  draft: Draft;
  waitMessage?: string | null;
}) {
  if (!preview)
    return (
      <div className="ev-placeholder ev-checker">
        <p>
          {waitMessage
            ? waitMessage
            : draft.actor && draft.prop
              ? '正在按像素计算…'
              : '选择角色与交互物后，在这里查看首末帧'}
        </p>
      </div>
    );
  if (!preview.valid)
    return (
      <div className="ev-warning" role="alert">
        {preview.code === 'OVERLAP'
          ? '角色与物件像素重叠，请调整间距或终态站位。'
          : preview.code === 'BOUNDS'
            ? '物件或角色超出舞台，请缩小位移、间距或扩大舞台。'
            : preview.message || '预览失败，请检查素材和站位。'}
      </div>
    );
  const [w, h] = draft.size;
  const distance = preview.contact.distance_px;
  return (
    <>
      <div className="ev-pair">
        {[preview.start, preview.end].map((png, i) => (
          <figure key={i}>
            <div
              className="ev-checker ev-anchor"
              style={{ aspectRatio: w + '/' + h }}
            >
              <img alt={i ? '同框末帧' : '同框首帧'} src={imageUrl(png)} />
              <span
                className="ev-ground"
                style={{ top: (preview.ground / h) * 100 + '%' }}
              />
              {(i
                ? preview.terminal_contact
                : preview.contact
              )?.closest_pair?.map(([x, y], n) => (
                <i
                  key={n}
                  className="ev-dot"
                  title={'(' + x + ', ' + y + ')'}
                  style={{
                    left: ((x + 0.5) / w) * 100 + '%',
                    top: ((y + 0.5) / h) * 100 + '%',
                  }}
                />
              ))}
            </div>
            <figcaption>
              {i ? '末帧' : '首帧'} · {w} × {h} px
            </figcaption>
          </figure>
        ))}
      </div>
      <p className="ev-note">
        {distance == null
          ? '框选区域未覆盖可见像素，接触距离未知，不影响冻结。'
          : '首帧框选区域最近距离 ' +
            distance.toFixed(1) +
            ' px' +
            (distance > 2 ? '，两者尚未接触，不影响冻结。' : '。')}
        {preview.contact.closest_pair
          ?.map((p) => ' (' + p.join(', ') + ')')
          .join(' ↔ ')}
        {preview.terminal_contact?.distance_px != null && (
          <> · 末帧间距 {preview.terminal_contact.distance_px.toFixed(1)} px</>
        )}
        {['hinge_swing', 'rotate_2d'].includes(draft.motion) && (
          <> · 转轴 ({preview.pivot.join(', ')})</>
        )}
        {preview.target_end && <> · 受力点终位 ({preview.target_end.join(', ')})</>}
        {preview.target_fixed && <> · 受力点在固定底座</>}
      </p>
      {preview.constraints?.interruption?.references_ready === false && (
        <p className="ev-warning">
          当前素材或运动不符合中断同步实验条件。请核对浅色手套、红色标记的部件框及向右的单向行程。仍可按原流程制作。
        </p>
      )}
      {preview.orientation && (
        <small>
          {preview.orientation.status === 'checked'
            ? '已核对施力措辞与运动方向。'
            : '方向未判定，请核对受力部件和施力措辞。'}
          模型输入为意图与首末图，中途接触时机未指定。
        </small>
      )}
      <small>
        地面 y={preview.ground} · 角色偏移 ({preview.offsets[0].join(', ')}) ·
        物件偏移 ({preview.offsets[1].join(', ')})
      </small>
    </>
  );
}

export function EventWorkspace() {
  const [draft, setDraft] = useState<Draft>(initial);
  const [editMoving, setEditMoving] = useState(false);
  const [colorInput, setColorInput] = useState(() =>
    formatApprovedColors(initial.approved_new_colors),
  );
  const [art, setArt] = useState<Partial<Record<Role, Art>>>({});
  const [recent, setRecent] = useState<Recent>();
  const [event, setEvent] = useState<EventData>();
  const [preview, setPreview] = useState<Preview>();
  const [config, setConfig] = useState<MotionConfiguration | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(true);
  const [approval, setApproval] = useState('');
  const [workspace, setWorkspace] = useState('');
  const intentInput = useRef<HTMLTextAreaElement>(null);
  const generation = useRef(0);
  const invalidation = useRef<Promise<void>>(Promise.resolve());
  const frozen = event?.state === 'frozen';
  const locked =
    busy ||
    Boolean(event && !['draft', 'frozen', 'stale'].includes(event.state)) ||
    Boolean(draft.sample);
  const complete = !!(draft.actor && draft.prop);
  const parsedColors = parseApprovedColorsInput(colorInput);
  const colorPreviewGate =
    draft.motion !== 'in_place' && draft.terminal
      ? parsedColors.error ||
        (!draft.approved_new_colors?.length
          ? '几何运动绑定终态图时请填写至少一个核准色（#RRGGBB）以生成预览'
          : null)
      : null;
  const blocker = freezeBlocker(draft, preview, parsedColors.error);
  const spec = normalizeEventSpec(draft, '摆位预览');
  const refKey = JSON.stringify(spec);
  function discardConfirmation() {
    generation.current++;
    setPreview(undefined);
    setApproval('');
    setError('');
    if (event && (frozen || event.state === 'stale')) {
      setEvent({ ...event, state: 'draft', approval: undefined });
      invalidation.current = eventCall({
        operation: 'invalidate',
        id: event.id,
        revision: event.revision,
      }).then(() => undefined);
      void invalidation.current.catch((err) => setError(err.message));
    }
  }
  function edit(values: Partial<Draft>) {
    if (
      Object.entries(values).every(
        ([k, value]) =>
          JSON.stringify(draft[k as keyof Draft]) === JSON.stringify(value),
      )
    )
      return;
    discardConfirmation();
    setDraft((prev) => ({
      ...prev,
      ...values,
    }));
  }
  async function run(fn: () => Promise<void>) {
    setBusy(true);
    setError('');
    try {
      await fn();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function references(value: EventSpec) {
    const next: Partial<Record<Role, Art>> = {};
    await Promise.all(
      (['actor', 'prop', 'terminal', 'surface_reference'] as const).map(
        async (role) => {
          const item = value[role];
          if (item)
            next[role] = await eventCall<Art>({
              operation: 'reference',
              role,
              sha256: item.sha256,
            });
        },
      ),
    );
    return next;
  }
  function setLocation(id?: string) {
    history.replaceState(
      history.state,
      '',
      '/tools/interaction-event' + (id ? '?event=' + id : ''),
    );
  }
  function keep(row: EventData) {
    setEditMoving(false);
    setEvent(row);
    setDraft(row.spec);
    setColorInput(formatApprovedColors(row.spec.approved_new_colors));
    setPreview(row.preview);
    setApproval('');
    setLocation(row.id);
  }
  async function open(id: string) {
    const row = await eventCall<EventData>({ operation: 'get', id });
    const data = row.result ? {} : await references(row.spec);
    generation.current++;
    keep(row);
    setArt(data);
    if (row.state === 'frozen') setWorkspace(await bridgeIdentity());
  }
  useEffect(() => {
    let live = true;
    const id = new URLSearchParams(location.search).get('event');
    void eventCall<Recent>({ operation: 'list' })
      .then(async (value) => {
        if (!live) return;
        setRecent(value);
        if (id) await open(id);
      })
      .catch((err) => {
        if (live) setError(err.message);
      })
      .finally(() => {
        if (live) setBusy(false);
      });
    return () => {
      live = false;
    };
  }, []);
  useEffect(() => {
    if (!refKey || (event && event.state !== 'draft')) return;
    if (colorPreviewGate) return;
    const request = new AbortController();
    const current = ++generation.current;
    const update = setTimeout(() => {
      void eventCall<Preview>(
        { operation: 'preview', spec: JSON.parse(refKey) },
        request.signal,
      )
        .then((value) => {
          if (generation.current === current) setPreview(value);
        })
        .catch((err) => {
          if (!request.signal.aborted && generation.current === current)
            setPreview({ valid: false, message: err.message });
        });
    }, 120);
    return () => {
      request.abort();
      clearTimeout(update);
    };
  }, [refKey, event, draft, colorPreviewGate]);
  useEffect(() => {
    if (
      !event ||
      !['submitted', 'processing'].includes(event.state) ||
      busy ||
      error ||
      event.receipt?.interrupted
    )
      return;
    const ctrl = new AbortController();
    const timer = setTimeout(() => {
      void eventCall<EventData>(
        { operation: 'poll', id: event.id, revision: event.revision },
        ctrl.signal,
      )
        .then((row) => {
          if (!ctrl.signal.aborted) {
            setEvent(row);
            if (row.receipt?.hint && row.receipt.interrupted)
              setError(row.receipt.hint);
          }
        })
        .catch((err) => {
          if (!ctrl.signal.aborted) setError(err.message);
        });
    }, 1800);
    return () => {
      clearTimeout(timer);
      ctrl.abort();
    };
  }, [event, busy, error]);
  async function selectSample(sample: string) {
    const data = await eventCall<EventSpec>({ operation: 'sample', sample });
    const images = await references(data);
    generation.current++;
    setDraft(data);
    setColorInput(formatApprovedColors(data.approved_new_colors));
    setArt(images);
    setEvent(undefined);
    setApproval('');
    setPreview(undefined);
    setLocation();
  }
  async function freeze() {
    if (!spec || blocker) return;
    await invalidation.current;
    const pin = await bridgeIdentity();
    const row = await eventCall<EventData>({
      operation: 'freeze',
      id: event?.id || crypto.randomUUID().replaceAll('-', ''),
      revision: event?.revision || 0,
      spec,
    });
    setWorkspace(pin);
    keep(row);
  }
  async function submit() {
    if (
      !event ||
      !frozen ||
      !approval ||
      approval !== event.approval ||
      !workspace
    )
      return;
    setApproval('');
    try {
      const row = await eventCall<EventData>(
        {
          operation: 'submit',
          id: event.id,
          revision: event.revision,
          spec: event.spec,
          approval,
          authorized: true,
        },
        undefined,
        workspace,
      );
      keep(row);
    } catch (err) {
      // The network may have failed after the server committed its reservation.
      setEvent({ ...event, state: 'unknown', approval: undefined });
      // A stale structure or another tab's successful submit can be resolved
      // with a read. Never repeat a submit, even after a missing HTTP response.
      const current = await eventCall<EventData>({
        operation: 'get',
        id: event.id,
      }).catch(() => null);
      if (current && current.state !== 'frozen') await open(event.id);
      throw err;
    }
  }
  function card(role: Role) {
    const moving = role === 'prop' && editMoving ? draft.moving : null;
    return (
      <Reference
        key={role}
        role={role}
        art={art[role]}
        binding={
          moving && draft.prop
            ? { ...draft.prop, box: moving, part: null }
            : draft[role] || undefined
        }
        otherBox={role === 'prop' ? (moving ? draft.prop?.box : draft.moving) : null}
        locked={locked}
        allowBox={role === 'terminal' && draft.motion !== 'in_place'}
        onError={setError}
        onStart={() => setBusy(true)}
        onCancel={() => setBusy(false)}
        onSelect={(next) => {
          setBusy(false);
          if (role === 'prop') {
            setColorInput('');
            setEditMoving(false);
          }
          setArt((prev) => ({
            ...prev,
            [role]: next,
            ...(role === 'prop'
              ? { terminal: undefined, surface_reference: undefined }
              : {}),
          }));
          edit({
            [role]: source(next),
            ...(role === 'prop'
              ? {
                  moving: null,
                  pivot: null,
                  terminal: null,
                  surface_reference: null,
                  attachments: null,
                  approved_new_colors: null,
                }
              : {}),
          });
        }}
        onBox={(value) => edit(moving ? { moving: value.box } : { [role]: value })}
      />
    );
  }
  function slider(
    name: 'gap' | 'amount' | 'amount_y' | 'actor_dx' | 'actor_dy' | 'tip_inset',
    label: string,
    limit: number,
    min = -limit,
  ) {
    const unit =
      name === 'amount' && draft.motion === 'rotate_2d' ? '°' : ' px';
    const current = draft[name] ?? 0;
    return (
      <label className="ev-range">
        <span>{label}</span>
        <input
          type="range"
          min={min}
          max={limit}
          value={current}
          aria-label={label}
          disabled={locked}
          onChange={(e) => edit({ [name]: Number(e.target.value) })}
        />
        <output>
          {current}
          {unit}
        </output>
      </label>
    );
  }
  const nextState = event?.state;
  return (
    <main className="ev-shell">
      <header className="ev-header">
        <h1>交互事件</h1>
        {recent && (
          <small>
            {recent.offline ? '离线验证 · 0 付费' : 'TokenHub · Vidu Q3 Turbo'}
          </small>
        )}
        <span className="ev-spacer" />
        <button
          onClick={() => location.assign('/tools/interaction-event')}
          className="wb-button"
        >
          新事件
        </button>
        <details
          className="ev-pop"
          onToggle={(e) => {
            if (e.currentTarget.open)
              void eventCall<Recent>({ operation: 'list' })
                .then(setRecent)
                .catch((err) => setError(err.message));
          }}
        >
          <summary>
            <History size={15} />
            制作记录
          </summary>
          <div>
            {recent?.items.length ? (
              recent.items.map((item) => (
                <a
                  key={item.id}
                  href={'/tools/interaction-event?event=' + item.id}
                >
                  {item.title} · {states[item.state] || item.state}
                </a>
              ))
            ) : (
              <p>暂无事件</p>
            )}
          </div>
        </details>
        <details
          className="motion-popover"
          onToggle={(e) => {
            if (e.currentTarget.open)
              void motionRequest<MotionConfiguration>('open-motion/settings')
                .then(setConfig)
                .catch((err) => setError(err.message));
          }}
        >
          <summary>
            <Settings2 size={15} />
            模型设置
          </summary>
          <MotionModelSettings configuration={config} onSaved={setConfig} />
        </details>
      </header>
      <div className="ev-scroll">
        {error && (
          <div className="ev-warning" role="alert">
            {error}{' '}
            {event && (
              <button
                className="wb-button"
                onClick={() => void run(() => open(event.id))}
              >
                读取原事件
              </button>
            )}
          </div>
        )}
        {event?.result ? (
          <div className="ev-delivered">
            <h2>{draft.intent}</h2>
            <Playback key={event.id} event={event} onError={setError} />
          </div>
        ) : (
          <div className="ev-layout">
            <section className="ev-input">
              <h2>参考素材</h2>
              <div className="ev-refs">
                {card('actor')}
                {card('prop')}
              </div>
              {complete && !locked && (
                <small>拖动框调整位置，框外拖动或按住 Shift 重画部件框。</small>
              )}
              {draft.moving && draft.prop && (
                <div className="ev-actions">
                  <button className="wb-button" disabled={locked} aria-pressed={!editMoving}
                    onClick={() => setEditMoving(false)}>受力框 ({draft.prop.box.join(', ')})</button>
                  <button className="wb-button" disabled={locked} aria-pressed={editMoving}
                    onClick={() => setEditMoving(true)}>运动体框 ({draft.moving.join(', ')})</button>
                  <small>实线为当前编辑框，虚线框保持不变。</small>
                </div>
              )}
              <label className="ev-intent">
                <span>
                  交互意图
                  <span className="ev-required" aria-hidden="true">
                    必填
                  </span>
                </span>
                <textarea
                  ref={intentInput}
                  required
                  rows={3}
                  maxLength={700}
                  value={draft.intent}
                  disabled={locked}
                  placeholder="例如，守灯人伸手点亮港灯，随后回到原位。"
                  onChange={(e) => edit({ intent: e.target.value })}
                />
              </label>
              {!draft.sample && <InteractionTiming draft={draft} locked={locked} edit={edit} />}
              {recent?.samples.length && !event ? (
                <label>
                  归档样例
                  <select
                    value={draft.sample || ''}
                    disabled={busy}
                    onChange={(e) => {
                      if (e.target.value)
                        void run(() => selectSample(e.target.value));
                    }}
                  >
                    <option value="">选择离线回放</option>
                    {recent.samples.map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.title}
                      </option>
                    ))}
                  </select>
                </label>
              ) : null}
              {draft.sample && (
                <p className="ev-note">当前使用冻结的归档原片与分轨结果。</p>
              )}
            </section>
            <section className="ev-stage">
              <div className="ev-line">
                <h2>同框预览</h2>
                <small>本机计算 · 0 付费</small>
              </div>
              <InitialPair
                preview={preview}
                draft={draft}
                waitMessage={colorPreviewGate}
              />
              {!draft.sample && (
                <fieldset disabled={locked} className="ev-controls">
                  <label className="ev-line">
                    物件运动
                    <select
                      aria-label="物件运动"
                      value={draft.motion}
                      onChange={(e) => {
                        setColorInput('');
                        setArt((prev) => ({
                          ...prev,
                          terminal: undefined,
                          surface_reference: undefined,
                        }));
                        edit({
                          motion: e.target.value as Draft['motion'],
                          terminal: null,
                          moving: null,
                          amount_y: 0,
                          axis: 'vertical',
                          tip_inset: 0,
                          surface_reference: null,
                          attachments: null,
                          approved_new_colors: null,
                        });
                      }}
                    >
                      {Object.entries(operations).map(([key, val]) => (
                        <option key={key} value={key}>
                          {val}
                        </option>
                      ))}
                    </select>
                  </label>
                  {draft.side !== 'stage' && slider('gap', '站位间距', 64, -16)}
                  {draft.motion !== 'in_place' ? (
                    <>
                      {slider(
                        'amount',
                        draft.motion === 'rotate_2d'
                          ? '旋转角度'
                          : draft.motion === 'translate'
                            ? '物件水平位移'
                            : '展开幅度',
                        draft.motion === 'rotate_2d' ? 180 : 96,
                      )}
                      {draft.motion === 'translate' &&
                        slider('amount_y', '物件垂直位移', 96)}
                      {draft.motion === 'hinge_swing' && (
                        <>
                          <label className="ev-line">
                            铰链轴向
                            <select
                              aria-label="铰链轴向"
                              value={draft.axis ?? 'vertical'}
                              onChange={(e) =>
                                edit({
                                  axis: e.target.value as
                                    | 'vertical'
                                    | 'horizontal',
                                })
                              }
                            >
                              <option value="vertical">垂直轴</option>
                              <option value="horizontal">水平轴</option>
                            </select>
                          </label>
                          {slider('tip_inset', '自由边内缩', 32, 0)}
                        </>
                      )}
                    </>
                  ) : (
                    <div className="ev-refs">{card('terminal')}</div>
                  )}
                  <details>
                    <summary>舞台与终态站位</summary>
                    {slider('actor_dx', '角色水平位移', 128)}
                    {slider('actor_dy', '角色垂直位移', 128)}
                    <div className="ev-actions">
                      <label>
                        角色站在
                        <select
                          value={draft.side}
                          onChange={(e) => {
                            const nextSide = e.target.value as Draft['side'];
                            edit({
                              side: nextSide,
                              ...(nextSide === 'stage' ? { gap: 0 } : {}),
                            });
                          }}
                        >
                          <option value="left">左侧</option>
                          <option value="right">右侧</option>
                          <option value="top">上方</option>
                          <option value="stage">原画布配准</option>
                        </select>
                      </label>
                      <label>
                        舞台
                        <select
                          value={draft.size.join('×')}
                          onChange={(e) =>
                            edit({
                              size: e.target.value.split('×').map(Number) as [
                                number,
                                number,
                              ],
                            })
                          }
                        >
                          {[
                            '128×128',
                            '192×128',
                            '256×128',
                            '256×256',
                            '512×512',
                          ].map((v) => (
                            <option key={v}>{v}</option>
                          ))}
                        </select>
                      </label>
                      <label>
                        <input
                          type="checkbox"
                          checked={!!draft.moving}
                          disabled={!draft.prop}
                          onChange={(e) => {
                            setEditMoving(false);
                            edit({ moving: e.target.checked ? draft.prop!.box : null });
                          }}
                        />{' '}
                        单独设置运动体框（初始复制受力框）
                      </label>
                      <label>
                        <input
                          type="checkbox"
                          checked={draft.base_on_top ?? true}
                          onChange={(e) =>
                            edit({ base_on_top: e.target.checked })
                          }
                        />{' '}
                        固定底座置于上层
                      </label>
                    </div>
                    {draft.motion !== 'in_place' &&
                      art.prop &&
                      Object.keys(art.prop.parts).length > 0 && (
                        <div className="ev-actions">
                          {Object.entries(art.prop.parts).map(([id, part]) => {
                            const active = Boolean(draft.attachments?.[id]);
                            return (
                              <label key={id}>
                                <input
                                  type="checkbox"
                                  checked={active}
                                  onChange={(e) => {
                                    const next = {
                                      ...draft.attachments,
                                    };
                                    if (e.target.checked) next[id] = part.box;
                                    else delete next[id];
                                    edit({
                                      attachments: Object.keys(next).length
                                        ? next
                                        : null,
                                    });
                                  }}
                                />{' '}
                                附件：{part.name}
                              </label>
                            );
                          })}
                        </div>
                      )}
                    {draft.motion === 'hinge_swing' && (
                      <div className="ev-refs">{card('surface_reference')}</div>
                    )}
                    {draft.motion !== 'in_place' && (
                      <>
                        <div className="ev-refs">{card('terminal')}</div>
                        {draft.terminal && (
                          <>
                            <label className="ev-line">
                              允许局部改色（#RRGGBB，逗号分隔）
                              <input
                                type="text"
                                placeholder="#b66620, #da8a2a, #f2b844"
                                value={colorInput}
                                aria-invalid={Boolean(parsedColors.error)}
                                onChange={(e) => {
                                  const nextText = e.target.value;
                                  if (nextText === colorInput) return;
                                  setColorInput(nextText);
                                  discardConfirmation();
                                  const nextParsed =
                                    parseApprovedColorsInput(nextText);
                                  setDraft((prev) => ({
                                    ...prev,
                                    approved_new_colors: nextParsed.colors,
                                  }));
                                }}
                              />
                            </label>
                            {parsedColors.error && (
                              <small className="ev-warning" role="alert">
                                {parsedColors.error}
                              </small>
                            )}
                          </>
                        )}
                      </>
                    )}
                    {['rotate_2d', 'hinge_swing'].includes(draft.motion) &&
                      art.prop && (
                        <div className="ev-actions">
                          {['X', 'Y'].map((dim, i) => (
                            <label key={dim}>
                              转轴 {dim}
                              <input
                                type="number"
                                min={0}
                                max={
                                  (i ? art.prop!.height : art.prop!.width) - 1
                                }
                                value={draft.pivot?.[i] ?? ''}
                                placeholder="自动"
                                onChange={(e) => {
                                  const at: [number, number] = [
                                    ...(draft.pivot || [
                                      draft.prop!.box[0],
                                      draft.prop!.box[3] - 1,
                                    ]),
                                  ];
                                  at[i] = Number(e.target.value);
                                  edit({ pivot: e.target.value ? at : null });
                                }}
                              />
                            </label>
                          ))}
                        </div>
                      )}
                  </details>
                </fieldset>
              )}
              {frozen && event && (
                <div className="ev-confirm">
                  <div className="ev-line">
                    <h3>确认第 {event.revision} 版</h3>
                    <strong>
                      {event.request.offline
                        ? '本地模拟 · 0 tokens'
                        : '1 笔 · 预计 21,875 tokens'}
                    </strong>
                  </div>
                  <p>
                    {event.request.generation.model} · 1 秒 · 540p · 8 FPS ·
                    静音
                  </p>
                  <small>请求 {event.request.request_id}</small>
                  <details>
                    <summary>冻结输入与请求条件</summary>
                    <pre>
                      {JSON.stringify(
                        {
                          spec: event.spec,
                          generation: event.request.generation,
                          orientation: event.request.orientation,
                          constraints: event.preview.valid ? event.preview.constraints : undefined,
                          request: event.request.conditions,
                        },
                        null,
                        2,
                      )}
                    </pre>
                  </details>
                  <label>
                    <input
                      type="checkbox"
                      checked={!!approval}
                      disabled={busy}
                      onChange={(e) =>
                        setApproval(e.target.checked ? event.approval! : '')
                      }
                    />{' '}
                    我确认这组首末帧并授权本次
                    {event.request.offline ? '离线模拟' : '付费请求'}
                  </label>
                </div>
              )}
              <div className="ev-foot">
                {busy ? (
                  <output>正在处理…</output>
                ) : frozen ? (
                  <button
                    className="wb-button wb-primary"
                    onClick={() => void run(submit)}
                    disabled={!approval}
                  >
                    确认并生成
                  </button>
                ) : !event || nextState === 'draft' ? (
                  <>
                    <output id="ev-freeze-hint" className="ev-note">
                      {blocker?.focusIntent ? (
                        <button
                          type="button"
                          className="ev-intent-jump"
                          onClick={() => intentInput.current?.focus()}
                        >
                          {blocker.message}
                        </button>
                      ) : (
                        blocker?.message
                      )}
                    </output>
                    <button
                      className="wb-button wb-primary"
                      disabled={!!blocker}
                      aria-describedby={blocker ? 'ev-freeze-hint' : undefined}
                      onClick={() => void run(freeze)}
                    >
                      冻结预览 <ArrowRight size={16} />
                    </button>
                  </>
                ) : (
                  <>
                    <output>
                      {states[event.state] || event.state} ·{' '}
                      {event.message || '本地记录已保留'}
                    </output>
                    {[
                      'unknown',
                      'attention_required',
                      'processing',
                      'submitted',
                    ].includes(event.state) && (
                      <button
                        className="wb-button"
                        onClick={() =>
                          void run(async () =>
                            keep(
                              await eventCall<EventData>({
                                operation: 'recover',
                                id: event.id,
                                revision: event.revision,
                              }),
                            ),
                          )
                        }
                      >
                        恢复原作业
                      </button>
                    )}
                    {event.state === 'stale' && (
                      <button
                        className="wb-button"
                        onClick={() =>
                          edit({
                            actor: source(art.actor!),
                            prop: source(art.prop!),
                            terminal: art.terminal
                              ? source(art.terminal)
                              : null,
                            surface_reference: art.surface_reference
                              ? source(art.surface_reference)
                              : null,
                            moving: null,
                            attachments: null,
                          })
                        }
                      >
                        刷新结构
                      </button>
                    )}
                  </>
                )}
              </div>
            </section>
          </div>
        )}
      </div>
    </main>
  );
}

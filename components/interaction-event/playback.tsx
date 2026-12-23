'use client';
/* oxlint-disable next/no-img-element -- All playback planes use the same native transparent grid. */
import { useEffect, useState, useRef, useMemo } from 'react';
import {
  eventClockTiming,
  interactionClock,
  slotStartSeconds,
  type EventClockTiming,
} from '@/features/interaction-preview/model.mjs';
import { InterruptionReview } from './interruption-review';
import {
  downloadEvent,
  eventCall,
  imageUrl,
  propTrackReview,
  type EventData,
  type Media,
} from './client';

const sourceFindings: Record<string, string> = {
  motion_before_possible_contact: '角色尚未接近，物件已开始变化',
  hinge_envelope: '门扇超出预计范围或同时出现在轴的两侧',
  abrupt_step: '相邻原帧的物件位置或形状突变',
  separated_at_activation: '物件切换状态时角色已分离，请核对允许的延迟',
  lost_required_contact: '要求持续接触的时段出现间隙',
};

function InteractionReview({ measurements }: { measurements: Media['measurements'] }) {
  const warnings = measurements.interaction_quality?.source_review?.warnings ?? [];
  const sampling = measurements.kinematic_reconstruction?.sampling;
  const holds = sampling?.held_slots ?? [];
  const risks = sampling?.selected_risks ?? [];
  const windowWarning: Record<string, string> = {
    unobservable: '要求接触的时间窗内没有原始帧，无法核对接触。',
    no_part_evidence: '接触窗内缺少原片与交付画面共同支持的部件相邻证据，请单独核对。',
    sampling_loss: '接触窗内有部件相邻证据，但相关原帧均未选入播放包。',
  };
  const missing = windowWarning[sampling?.contact_coverage?.status ?? ''];
  if (!warnings.length && !holds.length && !risks.length && !missing) return null;
  return (
    <div className="ev-warning">
      <strong>动作时序待复核</strong>
      {missing && <p>{missing}</p>}
      {warnings.map(({ code, frames, selected }) => (
        <p key={code}>
          {sourceFindings[code] ?? code} · 原帧 #{frames.join('、#')}
          {selected.length ? ' · 已选中 #' + selected.join('、#') : ' · 这些原帧未入包'}
        </p>
      ))}
      {holds.length > 0 && <p>缺少可用过渡，第 {holds.map((i) => i + 1).join('、')} 帧沿用前一帧。</p>}
      {risks.length > 0 && <p>播放包仍含风险原帧 #{risks.join('、#')}。</p>}
    </div>
  );
}

export function Playback({
  event,
  onError,
}: {
  event: EventData;
  onError: (m: string) => void;
}) {
  const result = event.result!;
  const [media, setMedia] = useState<Media>();
  const [frame, setFrame] = useState(0);
  const cursor = useRef(0);
  const [playing, setPlaying] = useState(true);
  const [actor, setActor] = useState(true);
  const [prop, setProp] = useState(true);
  const [compare, setCompare] = useState(false);
  const [rawCompare, setRawCompare] = useState(false);
  const stageWithClock = result.stage as NonNullable<EventData['result']>['stage'] &
    Partial<EventClockTiming>;
  const {
    fps,
    size,
    actor_delta: delta,
    source_indices: order,
    pts_seconds: pts,
    clock_version: clockVersion,
    base_hz: baseHz,
    total_ticks: totalTicks,
    hold_ticks: holdTicks,
    frame_durations: frameDurations,
  } = stageWithClock;
  const [width, height] = size;
  const fallback = result.verdict !== 'PASS_DUAL_TRACK' || result.dual_tracks_playable === false;
  const count = order.length;
  const variableTiming = useMemo<EventClockTiming | null>(() => {
    if (!Array.isArray(holdTicks) || typeof baseHz !== 'number') return null;
    return {
      clock_version: clockVersion,
      base_hz: baseHz,
      total_ticks: totalTicks,
      hold_ticks: holdTicks,
      frame_durations: frameDurations,
    };
  }, [clockVersion, baseHz, totalTicks, holdTicks, frameDurations]);
  const clockSpec = useMemo(
    () => eventClockTiming(count, fps, variableTiming),
    [count, fps, variableTiming],
  );
  useEffect(() => {
    const ctrl = new AbortController();
    void eventCall<Media>({ operation: 'playback', id: event.id }, ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted) {
          cursor.current = 0;
          setFrame(0);
          setActor(true);
          setProp(true);
          setCompare(false);
          setRawCompare(false);
          setMedia(data);
        }
      })
      .catch((err) => {
        if (!ctrl.signal.aborted) onError(err.message);
      });
    return () => ctrl.abort();
  }, [event.id, onError]);
  useEffect(() => {
    if (!playing || !media) return;
    let raf = 0;
    const initialOffsetSeconds = slotStartSeconds(
      cursor.current,
      count,
      fps,
      variableTiming,
    );
    const totalDuration = clockSpec.totalDuration;
    const start = performance.now() - initialOffsetSeconds * 1000;
    const tick = (now: number) => {
      const elapsed = (Math.max(0, now - start) / 1000) % totalDuration;
      cursor.current = interactionClock(count, fps, elapsed, variableTiming).frame;
      setFrame(cursor.current);
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
    // Frame changes belong to this clock. Seeking always pauses it first.
  }, [count, fps, playing, media, variableTiming, clockSpec.totalDuration]);
  const title = fallback ? '合体播放 · 已降级' : '双轨联合预览';
  const messages: Record<string, string> = {
    'endpoint silhouette IoU below 0.88': '首末帧轮廓与原图的重合度低于 88%。',
    'more than 12% unresolved in a frame': '单帧归属未定的像素超过 12%。',
  };
  if (!media) return <p>正在核对交付包与帧序…</p>;
  const tracks = media.tracks;
  const review = propTrackReview(result, media);
  const propOnly = !actor && prop && !compare && !rawCompare;
  function seek(slot: number) {
    setPlaying(false);
    cursor.current = slot;
    setFrame(slot);
  }
  const rawObserved = media.comparators?.raw_observed;
  const hasRawObserved = Boolean(rawObserved && rawObserved.length > 0);
  const showingRaw = Boolean(rawCompare && hasRawObserved && rawObserved?.[frame]);
  const fallbackNote =
    media.merged_source === 'purified_merged_fallback'
      ? '交付时播放净化后的透明合体降级轨，结束后切回独立物件终态。'
      : '交付时播放合体降级轨，结束后切回独立物件终态。';
  return (
    <div className="ev-result">
      <div className="ev-line">
        <h2>{title}</h2>
        <span>
          {clockSpec.variable
            ? `${count} 帧 · ${clockSpec.baseHz} Hz · ${clockSpec.totalTicks} ticks`
            : `${count} 帧 · ${fps} FPS`}
        </span>
      </div>
      {fallback && (
        <p className="ev-warning">
          {result.reasons.map((reason) => messages[reason] || reason).join(' ')}{' '}
          {fallbackNote}
        </p>
      )}
      <InteractionReview measurements={media.measurements} />
      {review && (
        <div className="ev-warning">
          <strong>独立物件待复核</strong>
          <p>物件轨只保留可见部分。请检查角色遮挡处是否有缺口。</p>
          {review.frames.length > 0 && (
            <p>
              重建候选的风险原帧 #{review.frames.join('、#')}
              {review.slot === null && '（均未入包）'}
            </p>
          )}
          <button
            type="button"
            className="wb-button"
            onClick={() => {
              seek(propOnly ? frame : review.slot ?? frame);
              setActor(propOnly);
              setProp(true);
              setCompare(false);
              setRawCompare(false);
            }}
          >
            {propOnly ? '恢复双轨' : review.slot === null ? '暂停单看物件' : `单看第 ${review.slot + 1} 帧物件`}
          </button>
        </div>
      )}
      {showingRaw && (
        <output className="ev-warning">
          当前显示：未净化原始观测（仅供证据对照，非交付成品）
        </output>
      )}
      <div className="ev-player">
        <div
          className="ev-canvas ev-checker"
          style={{ aspectRatio: width + '/' + height }}
        >
          {showingRaw && rawObserved ? (
            <img alt="未净化原始观测（证据对照）" src={imageUrl(rawObserved[frame])} />
          ) : fallback || compare ? (
            <img alt="合体播放" src={imageUrl(tracks.merged[frame])} />
          ) : (
            <>
              {prop && tracks.prop && (
                <img alt="物件轨" src={imageUrl(tracks.prop[frame])} />
              )}
              {actor && tracks.actor && (
                <img alt="角色轨" src={imageUrl(tracks.actor[frame])} />
              )}
            </>
          )}
        </div>
        <div className="ev-terminal">
          <h3>独立物件终态</h3>
          <img
            className="ev-checker"
            src={imageUrl(media.terminal)}
            alt="物件终态"
          />
          <p>
            角色终态偏移 ({delta[0]}, {delta[1]}) px
          </p>
          <small>
            共享舞台 {width} × {height} px
          </small>
        </div>
      </div>
      <div className="ev-line">
        <button className="wb-button" onClick={() => setPlaying(!playing)}>
          {playing ? '暂停' : '播放'}
        </button>
        <input
          type="range"
          aria-label="联合预览帧"
          min={1}
          max={count}
          value={frame + 1}
          onChange={(e) => seek(Number(e.target.value) - 1)}
        />
        <span>
          {frame + 1} / {count} · 原帧 #{order[frame]} · {pts[frame].toFixed(3)}{' '}
          s
        </span>
      </div>
      <InterruptionReview
        report={media.measurements.interaction_quality?.interruption}
        readings={media.reading_frames}
        width={width}
        order={order}
        slot={frame}
        seek={seek}
      />
      {(!fallback || hasRawObserved) && (
        <div className="ev-actions">
          {!fallback && (
            <>
              <label>
                <input
                  type="checkbox"
                  checked={actor}
                  disabled={compare || rawCompare}
                  onChange={(e) => setActor(e.target.checked)}
                />{' '}
                角色轨
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={prop}
                  disabled={compare || rawCompare}
                  onChange={(e) => setProp(e.target.checked)}
                />{' '}
                物件轨
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={compare}
                  disabled={rawCompare}
                  onChange={(e) => setCompare(e.target.checked)}
                />{' '}
                合体预览（与导出预览一致）
              </label>
            </>
          )}
          {hasRawObserved && (
            <label>
              <input
                type="checkbox"
                checked={rawCompare}
                onChange={(e) => setRawCompare(e.target.checked)}
              />{' '}
              查看未净化原始观测（仅供证据对照，非交付成品）
            </label>
          )}
        </div>
      )}
      <div className="ev-actions">
        <button
          className="wb-button wb-primary"
          onClick={() =>
            void downloadEvent(result.assetId).catch((err) =>
              onError(err.message),
            )
          }
        >
          下载交互包
        </button>
        <a
          href={'/assets?asset=' + encodeURIComponent(result.assetId)}
          className="wb-button"
        >
          在资产库查看
        </a>
      </div>
      <details>
        <summary>检查与交付记录</summary>
        <p>局修只写副本。无法从图像判读的接触记为 unknown。</p>
        <small>SHA-256 · {result.sha256}</small>
        {Object.entries(media.measurements.accounts).map(([name, data]) => (
          <div key={name}>
            <h3>{name}</h3>
            <pre>{JSON.stringify(data, null, 2)}</pre>
          </div>
        ))}
        {media.measurements.kinematic_reconstruction && (
          <div>
            <h3>kinematic_reconstruction</h3>
            <pre>
              {JSON.stringify(
                media.measurements.kinematic_reconstruction,
                null,
                2,
              )}
            </pre>
          </div>
        )}
      </details>
    </div>
  );
}

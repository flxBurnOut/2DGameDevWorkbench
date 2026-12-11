'use client';
/* oxlint-disable next/no-img-element -- All playback planes use the same native transparent grid. */
import { useEffect, useState, useRef } from 'react';
import { interactionClock } from '@/features/interaction-preview/model.mjs';
import {
  downloadEvent,
  eventCall,
  imageUrl,
  type EventData,
  type Media,
} from './client';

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
  const {
    fps,
    size,
    actor_delta: delta,
    source_indices: order,
    pts_seconds: pts,
  } = result.stage;
  const [width, height] = size;
  const fallback = result.verdict === 'FALLBACK_MERGED';
  const count = order.length;
  useEffect(() => {
    const ctrl = new AbortController();
    void eventCall<Media>({ operation: 'playback', id: event.id }, ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted) {
          cursor.current = 0;
          setFrame(0);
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
    const start = performance.now() - (cursor.current * 1000) / fps;
    const tick = (now: number) => {
      const elapsed = (Math.max(0, now - start) / 1000) % (count / fps);
      cursor.current = interactionClock(count, fps, elapsed).frame;
      setFrame(cursor.current);
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
    // Frame changes belong to this clock. Seeking always pauses it first.
  }, [count, fps, playing, media]);
  const title = fallback ? '合体播放 · 已降级' : '双轨联合预览';
  const messages: Record<string, string> = {
    'endpoint silhouette IoU below 0.88': '首末帧轮廓与原图的重合度低于 88%。',
    'more than 12% unresolved in a frame': '单帧归属未定的像素超过 12%。',
  };
  if (!media) return <p>正在核对交付包与帧序…</p>;
  const tracks = media.tracks;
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
          {count} 帧 · {fps} FPS
        </span>
      </div>
      {fallback && (
        <p className="ev-warning">
          {result.reasons.map((reason) => messages[reason] || reason).join(' ')}{' '}
          {fallbackNote}
        </p>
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
          onChange={(e) => {
            setPlaying(false);
            cursor.current = Number(e.target.value) - 1;
            setFrame(cursor.current);
          }}
        />
        <span>
          {frame + 1} / {count} · 原帧 #{order[frame]} · {pts[frame].toFixed(3)}{' '}
          s
        </span>
      </div>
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

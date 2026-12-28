/* oxlint-disable next/no-img-element -- Native review images must preserve the registered pixel grid. */
import {
  imageUrl,
  type InterruptionReport,
  type Reading,
  type SwitchPlan,
} from './client';

const decisions = {
  yes: '所有可行轨迹都过线',
  no: '按已观测位移，所有可行轨迹均未过线',
  maybe: '过线与否仍有歧义',
  conflict: '允许的误差内没有完整轨迹',
  unavailable: '缺少适用条件',
};

const reasons: Record<string, string> = {
  missing_parts: '需分别框选手部和物件工作部件。',
  indistinct_parts: '无法从参考图中区分浅色手套和红色标记。',
  missing_marker: '部分姿态的工作标记无法定位。',
  unsupported_motion: '仅支持工作标记右缘单向向右移动。',
  unsupported_clock: '需要恰好覆盖一秒的等间隔原始时间轴。',
  missing_bank: '当前分支没有可核验的物件候选图。',
  insufficient_observation: '手部或间距观测不足。',
  nonbinary_bank: '候选图含半透明材质。',
  merged_only: '合体播放无法验证中断后独立保留的物件。',
  unsupported_branch: '当前物件轨使用了回退方案。',
  unverified_layer: '未能逐帧核验保留物件的完整图像。',
  sampling_review: '现有选帧有缺失或风险，请先复核。',
  repeated_frame: '当前播放含重复原帧。',
  no_safe_schedule:
    '当前时限与画面约束下，未找到可直接采用或经一次读数确定的方案。',
  conflict: '请核对标记、运动方向和观测误差。',
  graph_limit: '轨迹数量超出本次诊断预算。',
  raster_limit: '帧数、画幅或候选数量超出本次诊断预算。',
  schedule_limit: '选帧搜索达到计算上限。',
};

function px(value: number) {
  return value / 1000 + ' px';
}

function range([first, last]: [number | null, number | null]) {
  if (first === null) return '不过线';
  if (last === null) return `最早 #${first}，也可能不过线`;
  return first === last ? `#${first}` : `#${first} 至 #${last}`;
}

function Question({
  reading,
  images,
  origin,
  width,
}: {
  reading: Reading<unknown>;
  images?: Record<string, string>;
  origin?: number;
  width: number;
}) {
  const frame = images?.[reading.frame];
  const line = (mpx: number) => ((mpx / 1000 + 0.5) * 100) / width + '%';
  return (
    <>
      <p>
        原帧 #{reading.frame} 的标记右缘相对起点是否已前进至少{' '}
        {px(reading.cut_mpx)}？读数误差须小于 {px(reading.strict_error_mpx)}。
      </p>
      {frame && origin !== undefined ? (
        <figure>
          <div className="ev-reading-frame">
            <img src={imageUrl(frame)} alt={`配准后的原帧 #${reading.frame}`} />
            <i style={{ left: line(origin) }} />
            <i style={{ left: line(origin + reading.cut_mpx) }} />
          </div>
          <figcaption>
            虚线为起点，实线为读数阈值。若标记被遮挡，请保留未决。
          </figcaption>
        </figure>
      ) : (
        <small>原帧不可用，请勿用重建画面代替读数。</small>
      )}
    </>
  );
}

function completePlan(plan: SwitchPlan | undefined, count: number) {
  return !!plan && Array.isArray(plan.indices) && plan.indices.length === count &&
    plan.indices.every(Number.isSafeInteger) && typeof plan.worst_lag_ms === 'string' &&
    Number.isFinite(plan.peak_jump_mpx) &&
    (plan.issue_slot === null || (Number.isSafeInteger(plan.issue_slot) &&
      plan.issue_slot >= 0 && plan.issue_slot < count && Number.isSafeInteger(plan.physics_tick)));
}

function Plan({ plan, base }: { plan: SwitchPlan; base: number[] }) {
  const [numerator, denominator] = plan.worst_lag_ms.split('/').map(Number);
  const lag = denominator
    ? '约 ' + (numerator / denominator).toFixed(2)
    : plan.worst_lag_ms;
  const changes = plan.indices.flatMap((t, k) =>
    t === base[k] ? [] : [`槽 #${k} 由原帧 #${base[k]} 改为 #${t}`],
  );
  return (
    <p>
      {plan.issue_slot === null
        ? '保持关闭'
        : `槽 #${plan.issue_slot} 切换，物理步 #${plan.physics_tick}，最坏延迟 ${lag} 毫秒`}
      。{changes.length ? changes.join('，') : '沿用当前选帧'}。最大跳幅{' '}
      {px(plan.peak_jump_mpx)}。
    </p>
  );
}

function Bounds({
  prefix,
  threshold,
  indices,
  slot,
  seek,
}: {
  prefix: [number, number][];
  threshold: number;
  indices: number[];
  slot: number;
  seek: (index: number) => void;
}) {
  const top = Math.max(threshold, prefix[prefix.length - 1][1]);
  const x = (i: number) => 4 + (312 * i) / (prefix.length - 1);
  const y = (p: number) => 79 - (70 * p) / top;
  const lines = [0, 1].map((side) =>
    prefix.map((row, i) => x(i) + ',' + y(row[side])),
  );
  const [low, high] = prefix[indices[slot]];
  return (
    <div className="ev-travel">
      <svg viewBox="0 0 320 86">
        <title>各原帧累计共同位移的上下界与半程阈值</title>
        <polygon
          points={[...lines[0], ...lines[1].slice().reverse()].join(' ')}
          fill="currentColor"
          opacity=".16"
        />
        {lines.map((points, i) => (
          <polyline
            key={i}
            points={points.join(' ')}
            fill="none"
            stroke="currentColor"
            strokeWidth="1.5"
          />
        ))}
        <path
          d={`M4 ${y(threshold)} H316`}
          stroke="var(--theme-text)"
          strokeDasharray="5 3"
        />
        <path d={`M${x(indices[slot])} 5 V82`} stroke="var(--theme-text)" />
      </svg>
      <div className="ev-travel-slots">
        {indices.map((t, i) => (
          <button
            type="button"
            key={i}
            className="wb-button"
            aria-pressed={slot === i}
            title={`查看当前播放槽 #${i} 对应的原帧 #${t}`}
            onClick={() => seek(i)}
          >
            #{t}
          </button>
        ))}
      </div>
      <small>
        原帧 #{indices[slot]} 的共同位移 {px(low)} 至 {px(high)} · 虚线为半程{' '}
        {px(threshold)}
      </small>
    </div>
  );
}

export function InterruptionReview({
  report,
  readings,
  width,
  order,
  slot,
  seek,
}: {
  report?: InterruptionReport;
  readings?: Record<string, string>;
  width: number;
  order: number[];
  slot: number;
  seek: (index: number) => void;
}) {
  if (!report) return null;
  if (
    report.status !== 'experimental' ||
    report.mode !== 'shadow' ||
    report.applied_to_measured_tracks !== false ||
    report.applied_to_playback !== false ||
    !Array.isArray(report.source_indices) || report.source_indices.length !== order.length ||
    order.some((x, i) => x !== report.source_indices[i])
  ) {
    return <p className="ev-warning">诊断与当前交付不一致，请重新核对。</p>;
  }
  const sync = report.synchronization;
  const prefix = report.prefix_mpx;
  const question = report.slot_question;
  if (
    !sync ||
    (sync.action === 'direct' && !completePlan(sync.plan, order.length)) ||
    (sync.action === 'ask' && (!completePlan(sync.question?.yes, order.length) ||
      !completePlan(sync.question?.no, order.length))) ||
    (question && (!question.yes || !question.no)) ||
    (prefix && (!Array.isArray(prefix) || prefix.length < 2 || !prefix[order[slot]] ||
      !prefix.every(pair => Array.isArray(pair) && pair.length === 2 && pair.every(Number.isFinite))))
  ) {
    return <p className="ev-warning">中断诊断证据不完整，请复核原片。</p>;
  }
  const policy = report.replay?.policy;
  const guide = {
    images: readings,
    origin: report.replay?.evidence?.position_mpx?.[0],
    width,
  };
  const example = report.witnesses?.event ?? report.witnesses?.slot;
  const missing = report.missing_gap_frames?.length ?? 0;
  const slotAnswer = (value: number | null) =>
    value === null ? '不过线' : `槽 #${value}`;
  return (
    <details className="ev-switch-report">
      <summary>中断同步实验 · {decisions[report.decision] ?? decisions.unavailable}</summary>
      <div>
        <p>
          仅供作者复核。此处按共同位移达到半程模拟开关，无法证明实际握持。原帧和槽均从
          0 计数，播放包保持原样。
        </p>
        {policy && (
          <small>
            {policy.physics_hz} Hz · 延迟上限 {policy.max_lag_ms} 毫秒 · 容许{' '}
            {policy.fault_budget} 帧冲突 · 手部误差 ±{px(policy.hand_error_mpx)}{' '}
            · 间距误差 ±{px(policy.gap_error_mpx)}
          </small>
        )}
        {report.native_range && report.native_range[0] !== null && report.slot_range && (
          <p>
            首次过线的原帧范围为 {range(report.native_range)}，对应时间槽为{' '}
            {range(report.slot_range)}。
          </p>
        )}
        {prefix && report.threshold_mpx && (
          <Bounds
            prefix={prefix}
            threshold={report.threshold_mpx}
            indices={order}
            slot={slot}
            seek={seek}
          />
        )}
        {missing > 0 && (
          <p>
            {missing} 帧缺少间距观测，含{' '}
            {report.missing_hand_frames?.length ?? 0}{' '}
            帧手部缺测。缺测不能证明分离。
          </p>
        )}
        {example && (
          <p>
            同一条物件轨迹在原帧 #{example.through} 可分别得到{' '}
            {px(example.lower_mpx)} 和 {px(example.upper_mpx)}。
            只复核物件位置仍无法确定
            {report.witnesses?.event ? '是否过线' : '过线时间槽'}。
          </p>
        )}
        {report.witness_status === 'product_limit' && (
          <p>同轨迹反例搜索达到计算上限。</p>
        )}
        {question && (
          <details>
            <summary>单独复核过线时间槽</summary>
            <Question reading={question} {...guide} />
            <p>
              达到则为{slotAnswer(question.yes.slot)}，未达到则为
              {slotAnswer(question.no.slot)}。
            </p>
          </details>
        )}
        <strong>中断后保留物件的模拟方案</strong>
        {report.sampling_needs_review && (
          <p>原有选帧仍需复核，模拟结果不会解除交付警告。</p>
        )}
        {sync.action === 'review' && (
          <p>{reasons[sync.reason] ?? '无法完成诊断，请复核原片。'}</p>
        )}
        {sync.action === 'direct' && <Plan plan={sync.plan} base={order} />}
        {sync.action === 'ask' && (
          <>
            <Question reading={sync.question} {...guide} />
            {(['yes', 'no'] as const).map((answer) => (
              <details key={answer}>
                <summary>假设{answer === 'yes' ? '已达到' : '未达到'}</summary>
                <Plan plan={sync.question[answer]} base={order} />
              </details>
            ))}
          </>
        )}
      </div>
    </details>
  );
}

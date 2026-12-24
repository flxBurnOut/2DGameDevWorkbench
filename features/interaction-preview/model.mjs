// Pure native-frame sampling, shared by the player and offline comparisons.
// No image synthesis, pose interpolation, auto-alignment or state adoption.
export function worldPoint(point, placement) {
  return {
    x: placement.position.x + (point.x - placement.origin.x) * placement.scale * (placement.flip_x ? -1 : 1),
    y: placement.position.y + (point.y - placement.origin.y) * placement.scale,
  };
}

export function localPoint(point, placement) {
  return {
    x: placement.origin.x + (point.x - placement.position.x) / (placement.scale * (placement.flip_x ? -1 : 1)),
    y: placement.origin.y + (point.y - placement.position.y) / placement.scale,
  };
}

export function objectWorldPoint(point, context, state) {
  const layout=context.object_rendering;
  const local=layout?{
    x:layout.offset.x+(point.x/state.width-.5)*layout.width*layout.scale*(layout.flip_x?-1:1),
    y:layout.offset.y+(point.y/state.height-.5)*layout.height*layout.scale*(layout.flip_y?-1:1),
  }:point;
  return worldPoint(local,context.object);
}

export function objectLocalPoint(point, context, state) {
  const local=localPoint(point,context.object),layout=context.object_rendering;
  return layout?{
    x:((local.x-layout.offset.x)/(layout.width*layout.scale*(layout.flip_x?-1:1))+.5)*state.width,
    y:((local.y-layout.offset.y)/(layout.height*layout.scale*(layout.flip_y?-1:1))+.5)*state.height,
  }:local;
}

export function objectAnchorAt(context,state,id,frame) {
  if(state.visible===false)return null;
  const sample=state.anchors.find(a=>a.id===id)?.samples.find(s=>s.frame===frame);
  return sample?.state==='visible'&&sample.point?objectWorldPoint(sample.point,context,state):null;
}

export function objectAt(context, seconds) {
  let id = context.initial_state, start = 0;
  for (const event of context.events) {
    if (event.time > seconds) break;
    id = event.to_state;
    start = event.time;
  }
  const state = context.object_states.find(s => s.id === id);
  const duration = state.frames.reduce((sum, f) => sum + f.duration, 0);
  let tick = Math.max(0, seconds - start) * state.fps;
  tick = state.loop ? tick % duration : Math.min(tick, duration - 1e-8);
  let frame = 0;
  while (frame < state.frames.length - 1 && tick >= state.frames[frame].duration) {
    tick -= state.frames[frame++].duration;
  }
  return { state, frame, image: state.frames[frame], state_started: start };
}

const V2_CLOCK_FIELDS = ['clock_version', 'base_hz', 'total_ticks', 'hold_ticks', 'frame_durations'];

export function cumulativeTickBoundaries(holdTicks) {
  if (!Array.isArray(holdTicks) || holdTicks.length === 0) {
    throw new Error('hold_ticks must be a non-empty array of positive integers');
  }
  const boundaries = [0];
  let acc = 0;
  for (const ticks of holdTicks) {
    if (!Number.isInteger(ticks) || ticks <= 0) {
      throw new Error('hold_ticks entries must be positive integers');
    }
    acc += ticks;
    boundaries.push(acc);
  }
  return boundaries;
}

export function eventClockTiming(count, fps, timing = null) {
  if (!Number.isInteger(count) || count <= 0) {
    throw new Error('count must be a positive integer');
  }
  if (!timing) {
    if (!Number.isFinite(fps) || fps <= 0 || fps > 240) {
      throw new Error('fps must be a positive finite number <= 240');
    }
    return {
      kind: 'v1-uniform',
      variable: false,
      clockVersion: 0,
      baseHz: fps,
      totalTicks: count,
      holdTicks: Array.from({ length: count }, () => 1),
      frameDurations: Array.from({ length: count }, () => 1),
      boundaries: Array.from({ length: count + 1 }, (_, i) => i),
      totalDuration: count / fps,
    };
  }
  if (typeof timing !== 'object') {
    throw new Error('timing must be an object');
  }
  const clockVersion = timing.clock_version ?? timing.clockVersion;
  if (clockVersion !== 1) {
    throw new Error(`Unsupported or missing clock_version: ${String(clockVersion)}`);
  }
  const baseHz = timing.base_hz ?? timing.baseHz;
  const holdTicks = timing.hold_ticks ?? timing.holdTicks;
  const frameDurations = timing.frame_durations ?? timing.frameDurations;
  const totalTicksDeclared = timing.total_ticks ?? timing.totalTicks;
  if (baseHz !== 24) {
    throw new Error(`base_hz must be canonical 24 Hz, got ${String(baseHz)}`);
  }
  if (fps !== baseHz) {
    throw new Error(`fps (${String(fps)}) must equal base_hz (${baseHz}) for coip-dual-track-v2`);
  }
  if (!Array.isArray(holdTicks) || holdTicks.length !== count) {
    throw new Error('hold_ticks length must match frame count');
  }
  const boundaries = cumulativeTickBoundaries(holdTicks);
  const totalTicks = boundaries[boundaries.length - 1];
  if (totalTicksDeclared !== 24 && totalTicksDeclared !== 48) {
    throw new Error(`total_ticks must be 24 or 48, got ${String(totalTicksDeclared)}`);
  }
  if (totalTicksDeclared !== totalTicks) {
    throw new Error('total_ticks must equal sum(hold_ticks)');
  }
  if (
    !Array.isArray(frameDurations) ||
    frameDurations.length !== count ||
    frameDurations.some((value, i) => !Number.isInteger(value) || value !== holdTicks[i])
  ) {
    throw new Error('frame_durations must match positive integer hold_ticks');
  }
  return {
    kind: 'v2-variable-hold',
    variable: true,
    clockVersion: 1,
    baseHz,
    totalTicks,
    holdTicks: [...holdTicks],
    frameDurations: [...frameDurations],
    boundaries,
    totalDuration: totalTicks / baseHz,
  };
}

export function resolveEventClock(stage, format = null) {
  if (!stage || typeof stage !== 'object') {
    throw new Error('stage must be an object');
  }
  const count = Array.isArray(stage.source_indices) ? stage.source_indices.length : stage.count;
  const fps = stage.fps;
  const hasAnyV2Field = V2_CLOCK_FIELDS.some((key) => Object.hasOwn(stage, key) && stage[key] !== undefined);
  const isDeclaredV2 = format === 'coip-dual-track-v2';
  const isDeclaredV1 = format === 'coip-dual-track-v1';
  if (format !== null && !isDeclaredV1 && !isDeclaredV2) {
    throw new Error('Unsupported event format');
  }
  if (isDeclaredV1 && hasAnyV2Field) {
    throw new Error('coip-dual-track-v1 stage must not carry v2 clock fields');
  }
  if (isDeclaredV2 || hasAnyV2Field) {
    return eventClockTiming(count, fps, {
      clock_version: stage.clock_version,
      base_hz: stage.base_hz,
      total_ticks: stage.total_ticks,
      hold_ticks: stage.hold_ticks,
      frame_durations: stage.frame_durations,
    });
  }
  return eventClockTiming(count, fps, null);
}

export function slotStartSeconds(slot, count, fps, timing = null) {
  const clock = eventClockTiming(count, fps, timing);
  const clamped = Math.max(0, Math.min(count - 1, Math.trunc(slot)));
  return clock.boundaries[clamped] / clock.baseHz;
}

export function interactionClock(count, fps, seconds, timing = null) {
  if (!timing) {
    const time = Math.max(0, Math.min(seconds, count / fps - 1e-8));
    return { time, frame: Math.floor(time * fps + 1e-9) };
  }
  const clock = eventClockTiming(count, fps, timing);
  const time = Math.max(0, Math.min(seconds, clock.totalDuration - 1e-8));
  const tick = time * clock.baseHz + 1e-9;
  let frame = count - 1;
  for (let i = 0; i < count; i++) {
    if (tick < clock.boundaries[i + 1]) {
      frame = i;
      break;
    }
  }
  return {
    time,
    frame,
    tick: Math.min(clock.totalTicks - 1, Math.floor(tick)),
    totalDuration: clock.totalDuration,
    boundaries: clock.boundaries,
  };
}

export function createPlaybackClockController(clockSpec) {
  const count = clockSpec.holdTicks.length;
  const timing = clockSpec.variable
    ? {
        clock_version: clockSpec.clockVersion,
        base_hz: clockSpec.baseHz,
        total_ticks: clockSpec.totalTicks,
        hold_ticks: clockSpec.holdTicks,
        frame_durations: clockSpec.frameDurations,
      }
    : null;
  let elapsedSeconds = 0;
  let frame = 0;
  let playing = true;
  let resumedAtMs = null;
  let retainedSeconds = 0;

  function sample(nowMs) {
    resumedAtMs ??= nowMs;
    const seconds = retainedSeconds + Math.max(0, nowMs - resumedAtMs) / 1000;
    const duration = clockSpec.totalDuration;
    const wrapped = seconds % duration;
    const tolerance = Math.max(1e-12, Number.EPSILON * seconds * 4);
    elapsedSeconds = wrapped < tolerance || duration - wrapped < tolerance ? 0 : wrapped;
    frame = interactionClock(count, clockSpec.baseHz, elapsedSeconds, timing).frame;
    return { elapsedSeconds, frame, playing };
  }

  return {
    snapshot() {
      return { elapsedSeconds, frame, playing };
    },
    advance(nowMs) {
      if (!playing) return { elapsedSeconds, frame, playing };
      return sample(nowMs);
    },
    pause(nowMs = null) {
      if (playing && nowMs !== null) sample(nowMs);
      playing = false;
      resumedAtMs = null;
      return { elapsedSeconds, frame, playing };
    },
    resume(nowMs = null) {
      playing = true;
      retainedSeconds = elapsedSeconds;
      resumedAtMs = nowMs;
      return { elapsedSeconds, frame, playing };
    },
    seekSlot(slot) {
      playing = false;
      resumedAtMs = null;
      const clamped = Math.max(0, Math.min(count - 1, Math.trunc(slot)));
      elapsedSeconds = clockSpec.boundaries[clamped] / clockSpec.baseHz;
      frame = clamped;
      return { elapsedSeconds, frame, playing };
    },
    reset(autoPlay = true) {
      retainedSeconds = 0;
      elapsedSeconds = 0;
      frame = 0;
      playing = Boolean(autoPlay);
      resumedAtMs = null;
      return { elapsedSeconds, frame, playing };
    },
  };
}

export function sampleAt(source, context, seconds) {
  const {time, frame} = interactionClock(source.frames.length, source.fps, seconds);
  return { time, actor: source.frames[frame], object: objectAt(context, time) };
}

export function anchorAt(anchors, id, frame, placement) {
  const anchor = anchors.find(a => a.id === id);
  const sample = anchor?.samples.find(s => s.frame === frame);
  // Missing observations, occlusion and inferred points never become measured
  // contacts. The user's per-frame visible marking is the only manual truth.
  return sample?.state === 'visible' && sample.point ? worldPoint(sample.point, placement) : null;
}

function boundaries(source, context, window) {
  const duration = source.frames.length / source.fps;
  // A zero-width window at the exclusive clip end has no real frame. Do not
  // clamp it backwards and accidentally report the last frame as a contact.
  if (!Number.isFinite(window.start) || !Number.isFinite(window.end) ||
      window.start < 0 || window.end < window.start || window.start >= duration || window.end > duration) return [];
  const points = new Set([window.start, Math.min(window.end, duration)]);
  for (let i = 0; i <= source.frames.length; i++) points.add(i / source.fps);
  const starts = [{ time: 0, to_state: context.initial_state }, ...context.events];
  for (let index = 0; index < starts.length; index++) {
    const start = starts[index], end = Math.min(starts[index + 1]?.time ?? duration, duration);
    if (start.time >= end) continue;
    const state = context.object_states.find(s => s.id === start.to_state);
    const cycle = state.frames.reduce((sum, f) => sum + f.duration / state.fps, 0);
    points.add(start.time);
    for (let round = start.time; round < end; round += cycle) {
      let t = round;
      for (const frame of state.frames) { t += frame.duration / state.fps; if (t < end) points.add(t); }
      if (!state.loop) break;
    }
  }
  const sorted = [...points].filter(t => t >= window.start && t <= window.end && t <= duration).sort((a,b) => a-b);
  // Half-open intervals cover every distinct actor/object frame combination,
  // including a faster object's frames between two actor samples.
  return window.start === window.end ? [window.start] : sorted.slice(0,-1).map((t,i)=>(t + sorted[i+1])/2);
}

export function evaluateInteraction(source, context) {
  return context.relations.map(relation => {
    const samples = boundaries(source, context, relation.window).map(seconds => {
      const sample = sampleAt(source, context, seconds);
      const a = anchorAt(context.actor_anchors, relation.actor_anchor, sample.actor.index, context.actor);
      const b = objectAnchorAt(context,sample.object.state,relation.object_anchor,sample.object.frame);
      let distance = a && b ? Math.hypot(a.x-b.x,a.y-b.y) : null;
      if(relation.kind==='surface_contact') {
        const surface=sample.object.state.surfaces?.find(s=>s.id===relation.object_anchor);
        if(a&&surface&&sample.object.state.visible!==false) {
          const start=objectWorldPoint(surface.start,context,sample.object.state),end=objectWorldPoint(surface.end,context,sample.object.state);
          const dx=end.x-start.x,dy=end.y-start.y,denominator=dx*dx+dy*dy;
          const t=denominator?Math.max(0,Math.min(1,((a.x-start.x)*dx+(a.y-start.y)*dy)/denominator)):0;
          distance=Math.hypot(a.x-start.x-t*dx,a.y-start.y-t*dy);
        } else distance=null;
      }
      const matches = distance === null ? null : relation.kind === 'separated'
        ? distance >= relation.tolerance_px : distance <= relation.tolerance_px;
      return { seconds, actor_frame: sample.actor.index, object_frame: sample.object.frame, state: sample.object.state.id, distance, matches };
    });
    let timing = null;
    if (relation.response_state && relation.response_window) {
      const events = context.events.filter(e => e.to_state === relation.response_state);
      const matching = events.find(e=>e.time >= relation.response_window.start && e.time <= relation.response_window.end);
      const nearest = events.length ? Math.min(...events.map(e=>Math.max(relation.response_window.start-e.time,e.time-relation.response_window.end,0))) : null;
      timing = { matches: !!matching, error_seconds: nearest };
    }
    const known = samples.filter(s=>s.distance !== null);
    const status = samples.some(s=>s.matches === false) || timing?.matches === false ? 'mismatch'
      : samples.length === 0 || known.length !== samples.length ? 'unknown' : 'matched';
    return { id: relation.id, name: relation.name, kind: relation.kind, status, samples, timing,
      max_distance: known.length ? Math.max(...known.map(s=>s.distance)) : null,
      min_distance: known.length ? Math.min(...known.map(s=>s.distance)) : null,
      missing: samples.length-known.length };
  });
}

export function previewBounds(source, context) {
  const points = [...source.frames.flatMap(f=>[worldPoint({x:0,y:0},context.actor),worldPoint({x:f.width,y:f.height},context.actor)]),
    ...context.object_states.flatMap(s=>[objectWorldPoint({x:0,y:0},context,s),objectWorldPoint({x:s.width,y:s.height},context,s)])];
  const x=Math.min(...points.map(p=>p.x))-12, y=Math.min(...points.map(p=>p.y))-12;
  return {x,y,width:Math.max(...points.map(p=>p.x))-x+12,height:Math.max(...points.map(p=>p.y))-y+12};
}

import assert from 'node:assert/strict';
import {
  evaluateInteraction, interactionClock, objectAt, resolveEventClock, sampleAt,
} from '../../features/interaction-preview/model.mjs';

for (const fps of [0.01, 0.1, 8, 240]) {
  const clock = resolveEventClock({ count: 8, fps }, 'coip-dual-track-v1');
  assert.equal(interactionClock(8, fps, clock.totalDuration).frame, 7);
  assert.equal(interactionClock(8, fps, clock.totalDuration + 1).frame, 7);
}

function clip(fps, objectFps = fps, holds = Array(fps).fill(1)) {
  const placement = { position: { x: 0, y: 0 }, origin: { x: 0, y: 0 }, scale: 1 };
  const anchors = count => [{ id: 'point', samples: Array.from({ length: count }, (_, frame) =>
    ({ frame, state: 'visible', point: { x: frame, y: 0 } })) }];
  const source = { fps, frames: Array.from({ length: fps }, (_, index) => ({ index })) };
  const state = { id: 'moving', fps: objectFps, loop: true, anchors: anchors(holds.length),
    frames: holds.map(duration => ({ duration })) };
  const relation = { kind: 'attached', actor_anchor: 'point', object_anchor: 'point',
    window: { start: 0, end: 1 }, tolerance_px: 0.1 };
  const context = { actor: placement, object: placement, actor_anchors: anchors(fps),
    initial_state: state.id, object_states: [state], events: [], relations: [relation] };
  return { source, context, state, relation };
}

for (const fps of [12, 24, 30, 60, 120]) {
  const { source, context } = clip(fps);
  const [result] = evaluateInteraction(source, context);
  assert.equal(result.samples.length, fps, 'coincident boundaries must produce one interval');
  assert.equal(result.status, 'matched');
  for (let frame = 0; frame < fps; frame++) {
    const sample = sampleAt(source, context, frame / fps);
    assert.equal(sample.actor.index, frame);
    assert.equal(sample.object.frame, frame);
  }
}

for (const fps of [23.976, 29.97, 59.94, 30000 / 1001]) {
  const { source, context, state, relation } = clip(2, fps, [.25, .75, .25, .75]);
  source.fps = fps;
  relation.window.end = 2 / fps;
  state.loop = false;
  for (const point of state.anchors[0].samples) point.point.x = Math.floor(point.frame / 2);
  const [result] = evaluateInteraction(source, context);
  assert.equal(result.samples.length, 4, 'two fractional holds end on the same native tick');
  assert.equal(result.status, 'matched');
}

{
  const { source, context, state } = clip(10, 10, [1, 1, 2]);
  context.events = [{ time: .1, to_state: state.id }];
  assert.equal(objectAt(context, .3).frame, 2);
  assert.equal(objectAt(context, .5).frame, 0);
  assert.equal(objectAt(context, .7).frame, 2);
  assert.equal(evaluateInteraction(source, context)[0].samples.length, 10);
  state.loop = false;
  assert.equal(objectAt(context, .9).frame, 2);
}

{
  const { source, context } = clip(12, 24, [1, 3]);
  const samples = evaluateInteraction(source, context)[0].samples;
  assert.equal(samples.length, 18);
  assert.deepEqual(samples.slice(0, 3).map(s => [s.actor_frame, s.object_frame]), [[0, 0], [0, 1], [1, 1]]);
  const fractional = clip(10, 1, [.3, .3, .3]);
  assert.equal(objectAt(fractional.context, .9).frame, 0);
  assert.equal(evaluateInteraction(fractional.source, fractional.context)[0].samples.length, 10);
}

{
  const { source, context, relation } = clip(12, 10, [1, 1]);
  context.events = [{ time: 5 / 12, to_state: 'moving' }];
  relation.window.start = 5 / 12;
  assert.equal(objectAt(context, 11 / 12).frame, 1);
  assert.equal(evaluateInteraction(source, context)[0].samples.length, 11);
  source.fps = 23.976;
  context.object_states[0].fps = source.fps / 2;
  context.events[0].time = 1 / source.fps;
  relation.window = { start: context.events[0].time, end: source.frames.length / source.fps };
  assert.equal(evaluateInteraction(source, context)[0].samples.length, 11);
}

{
  const { source, context, relation } = clip(2);
  // The two adjacent representable values on either side of the frame change.
  const before = .5 - Number.EPSILON / 4, after = .5 + Number.EPSILON / 2;
  relation.window = { start: before, end: after };
  assert.deepEqual(evaluateInteraction(source, context)[0].samples.map(s => s.actor_frame), [0, 1]);
  context.events = [{ time: after, to_state: 'moving' }];
  relation.window = { start: .5, end: .6 };
  assert.deepEqual(evaluateInteraction(source, context)[0].samples.map(s => s.object_frame), [1, 0]);
  context.events = [{ time: 1 - 1e-12, to_state: 'moving' }];
  assert.equal(sampleAt(source, context, 1 - 5e-13).object.frame, 0);
  const timing = { clock_version: 1, base_hz: 24, total_ticks: 24, hold_ticks: [12, 12], frame_durations: [12, 12] };
  assert.equal(interactionClock(2, 24, before, timing).frame, 0);
  assert.equal(interactionClock(2, 24, .5, timing).frame, 1);
}

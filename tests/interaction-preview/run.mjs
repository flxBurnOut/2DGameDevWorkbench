import assert from 'node:assert/strict';
import './import.mjs';
import {
  worldPoint,
  localPoint,
  sampleAt,
  evaluateInteraction,
  interactionClock,
  cumulativeTickBoundaries,
  eventClockTiming,
  slotStartSeconds,
} from '../../features/interaction-preview/model.mjs';

const p={position:{x:30,y:50},origin:{x:10,y:20},scale:2,flip_x:true,depth:0};
assert.deepEqual(worldPoint({x:13,y:17},p),{x:24,y:44});
assert.deepEqual(localPoint({x:24,y:44},p),{x:13,y:17});
const placement={position:{x:0,y:0},origin:{x:0,y:0},scale:1,flip_x:false,depth:0};
const anchor=(frames)=>[{id:'contact',samples:frames.map((point,frame)=>({frame,state:point?'visible':'unknown',point}))}];
const at={x:10,y:20},far={x:40,y:20};
const frames=[0,1].map(index=>({index,raw_index:index+1,sha256:String(index),width:64,height:64}));
const source={fps:2,frames};
const obj={id:'initial',fps:4,loop:false,width:64,height:64,frames:[0,1,2,3].map(raw_index=>({raw_index,duration:1})),anchors:anchor([at,far,at,at])};
const context={actor:structuredClone(placement),object:structuredClone(placement),actor_anchors:anchor([at,at]),object_states:[obj,{...obj,id:'response',anchors:anchor([at,at,at,at])}],initial_state:'initial',events:[],relations:[{
  id:'r',name:'接触保持',kind:'attached',actor_anchor:'contact',object_anchor:'contact',window:{start:0,end:1},tolerance_px:2,response_state:null,response_window:null}]};
assert.equal(sampleAt(source,context,.3).actor.raw_index,1,'playback mapping preserves excluded reference frame');
assert.equal(sampleAt(source,context,.3).object.frame,1,'object follows its own FPS');
assert.equal(sampleAt(source,context,.999).actor.index,1);
let result=evaluateInteraction(source,context)[0];
assert.equal(result.status,'mismatch','must inspect faster object frames between actor ticks');
assert.equal(result.max_distance,30);
context.object_states[0].anchors=anchor([at,at,at,at]);
assert.equal(evaluateInteraction(source,context)[0].status,'matched');
context.actor_anchors=anchor([at,null]);
assert.equal(evaluateInteraction(source,context)[0].status,'unknown','unknown observation cannot pass');
context.actor_anchors[0].samples[1]={frame:1,state:'inferred',point:at};
assert.equal(evaluateInteraction(source,context)[0].status,'unknown','inference cannot be promoted to contact evidence');
context.actor_anchors=anchor([at,at]);
context.relations[0].response_state='response';context.relations[0].response_window={start:.2,end:.4};
context.events=[{time:.8,from_state:'initial',to_state:'response'}];
result=evaluateInteraction(source,context)[0];assert.equal(result.status,'mismatch');assert.equal(result.timing.error_seconds,.4);
context.events[0].time=.3;
assert.equal(evaluateInteraction(source,context)[0].status,'matched');
assert.equal(sampleAt(source,context,0).object.state.id,'initial','scrubbing/restarting resets response deterministically');
context.events=[];context.relations[0].response_state=null;context.relations[0].response_window=null;
context.relations[0].kind='separated';context.object.position={x:50,y:0};
assert.equal(evaluateInteraction(source,context)[0].status,'matched');
context.object.position={x:0,y:0};assert.equal(evaluateInteraction(source,context)[0].status,'mismatch');
context.relations[0].window={start:0,end:0};context.relations[0].kind='contact';
assert.equal(evaluateInteraction(source,context)[0].status,'matched','an instant still needs two exact visible frame observations');
console.log('Interaction preview: transforms, exact frames, different FPS, timing, reset, missing evidence and two relation semantics passed. No model calls.');
context.relations[0].kind='surface_contact';context.relations[0].object_anchor='ledge';
context.object_states[0].surfaces=[{id:'ledge',start:{x:0,y:20},end:{x:50,y:20}}];
assert.equal(evaluateInteraction(source,context)[0].status,'matched','surface contact follows a declared edge, not a fixed horizontal point');
context.actor.position.y=6;assert.equal(evaluateInteraction(source,context)[0].status,'mismatch');
context.actor.position={x:60,y:0};assert.equal(evaluateInteraction(source,context)[0].status,'mismatch','finite surface endpoints matter');
context.actor.position={x:0,y:0};context.actor.scale=2;context.object.scale=2;
assert.equal(evaluateInteraction(source,context)[0].status,'matched');
context.actor.flip_x=true;context.object.flip_x=true;
assert.equal(evaluateInteraction(source,context)[0].status,'matched','matching explicit flips preserve geometry');
console.log('Finite surface contact, scale and reflection cases passed. These are geometry tests, not proof of physical support.');
const atEnd=structuredClone(context);atEnd.relations[0].window={start:1,end:1};
assert.equal(evaluateInteraction(source,atEnd)[0].status,'unknown','exclusive clip end cannot borrow the last actual frame');
assert.deepEqual(evaluateInteraction(source,atEnd)[0].samples,[]);
atEnd.relations[0].window={start:.9,end:1.1};
assert.equal(evaluateInteraction(source,atEnd)[0].status,'unknown','out-of-range draft must not silently clamp its checking window');
atEnd.relations[0].window={start:.7,end:.6};
assert.equal(evaluateInteraction(source,atEnd)[0].status,'unknown','unfinished UI range must not invent an interval');
console.log('Exclusive-end and invalid draft-window checks passed.');

// coip-dual-track-v2 variable-hold cumulative tick boundaries & seeking tests
const hold2s = [4, 6, 5, 8, 7, 5, 6, 7];
const expectedBounds2s = [0, 4, 10, 15, 23, 30, 35, 41, 48];
assert.deepEqual(cumulativeTickBoundaries(hold2s), expectedBounds2s);
const timing2s = {
  clock_version: 1,
  base_hz: 24,
  total_ticks: 48,
  hold_ticks: hold2s,
  frame_durations: [...hold2s],
};
const resolved2s = eventClockTiming(8, 24, timing2s);
assert.equal(resolved2s.variable, true);
assert.equal(resolved2s.totalDuration, 2.0);
assert.deepEqual(resolved2s.boundaries, expectedBounds2s);
for (let slot = 0; slot < hold2s.length; slot++) {
  const startSec = expectedBounds2s[slot] / 24;
  assert.equal(slotStartSeconds(slot, 8, 24, timing2s), startSec);
  assert.equal(interactionClock(8, 24, startSec, timing2s).frame, slot, `exact boundary start for slot ${slot}`);
  if (slot > 0) {
    assert.equal(
      interactionClock(8, 24, (expectedBounds2s[slot] - 0.01) / 24, timing2s).frame,
      slot - 1,
      `just before boundary belongs to slot ${slot - 1}`,
    );
  }
  const midSec = (expectedBounds2s[slot] + hold2s[slot] * 0.5) / 24;
  assert.equal(interactionClock(8, 24, midSec, timing2s).frame, slot, `midpoint for slot ${slot}`);
}
assert.equal(interactionClock(8, 24, 2.0, timing2s).frame, 7, 'end clamps to last slot');
assert.equal(interactionClock(8, 24, 5.0, timing2s).frame, 7, 'overshoot clamps to last slot');
assert.equal(interactionClock(8, 24, -0.5, timing2s).frame, 0, 'negative time clamps to slot 0');

// 1s fixture [2,4,2,4,4,2,3,3] @ 24 Hz
const hold1s = [2, 4, 2, 4, 4, 2, 3, 3];
assert.deepEqual(cumulativeTickBoundaries(hold1s), [0, 2, 6, 8, 12, 16, 18, 21, 24]);
const timing1s = { clock_version: 1, base_hz: 24, total_ticks: 24, hold_ticks: hold1s, frame_durations: [...hold1s] };
assert.equal(eventClockTiming(8, 24, timing1s).totalDuration, 1.0);
assert.equal(interactionClock(8, 24, 16 / 24, timing1s).frame, 5);
assert.equal(interactionClock(8, 24, 15.99 / 24, timing1s).frame, 4);

// Uniform v1 clock remains 100% identical
assert.equal(interactionClock(8, 8, 0.0).frame, 0);
assert.equal(interactionClock(8, 8, 0.375).frame, 3);
assert.equal(interactionClock(8, 8, 0.999).frame, 7);
assert.equal(slotStartSeconds(3, 8, 8), 0.375);

// Malformed v2 clocks are rejected explicitly
assert.throws(() => eventClockTiming(8, 24, { ...timing2s, clock_version: 2 }), /clock_version/);
assert.throws(() => eventClockTiming(8, 24, { ...timing2s, total_ticks: 47 }), /total_ticks/);
assert.throws(() => eventClockTiming(8, 24, { ...timing2s, frame_durations: [4, 6, 5, 8, 7, 5, 6, 6] }), /frame_durations/);
assert.throws(() => eventClockTiming(8, 24, { ...timing2s, hold_ticks: [0, 6, 5, 8, 7, 5, 6, 11], frame_durations: [0, 6, 5, 8, 7, 5, 6, 11] }), /positive integers/);
assert.throws(() => eventClockTiming(8, 24, { ...timing2s, base_hz: 24.5 }), /base_hz/);
console.log('coip-dual-track-v2 cumulative tick clock and rejection checks passed.');

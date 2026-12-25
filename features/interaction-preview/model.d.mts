export type Point = {x:number;y:number};
export type EventClockTiming = {
  clock_version: 1;
  base_hz: 24;
  total_ticks: 24 | 48;
  hold_ticks: number[];
  frame_durations: number[];
};
export type EventPackageFormat = 'coip-dual-track-v1' | 'coip-dual-track-v2';
export type EventPlayback<T> =
  | { format?: 'coip-dual-track-v1'; stage: T & { fps: number } & Partial<Record<keyof EventClockTiming, never>> }
  | { format: 'coip-dual-track-v2'; stage: T & { fps: 24 } & EventClockTiming };
export type ResolvedEventClock =
  | {
      kind: 'v1-uniform';
      variable: false;
      clockVersion: 0;
      baseHz: number;
      totalTicks: number;
      holdTicks: number[];
      frameDurations: number[];
      boundaries: number[];
      totalDuration: number;
    }
  | {
      kind: 'v2-variable-hold';
      variable: true;
      clockVersion: 1;
      baseHz: 24;
      totalTicks: 24 | 48;
      holdTicks: number[];
      frameDurations: number[];
      boundaries: number[];
      totalDuration: number;
    };
export type PlaybackClockState = {
  elapsedSeconds: number;
  frame: number;
  playing: boolean;
};
export type PlaybackClockController = {
  snapshot(): PlaybackClockState;
  advance(nowMs: number): PlaybackClockState;
  pause(nowMs?: number | null): PlaybackClockState;
  resume(nowMs?: number | null): PlaybackClockState;
  seekSlot(slot: number): PlaybackClockState;
  reset(autoPlay?: boolean): PlaybackClockState;
};
export function cumulativeTickBoundaries(holdTicks: number[]): number[];
export function eventClockTiming(count: number, fps: number, timing?: EventClockTiming | null): ResolvedEventClock;
export function resolveEventClock(
  stage: EventPlayback<{ source_indices?: number[]; count?: number }>['stage'],
  format?: EventPackageFormat | null,
): ResolvedEventClock;
export function slotStartSeconds(slot: number, count: number, fps: number, timing?: EventClockTiming | null): number;
export function interactionClock(count:number,fps:number,seconds:number,timing?:EventClockTiming|null):{time:number;frame:number;tick?:number;totalDuration?:number;boundaries?:number[]};
export function createPlaybackClockController(clockSpec: ResolvedEventClock): PlaybackClockController;
export type Placement = {position:Point;origin:Point;scale:number;flip_x:boolean;facing:'left'|'right'|'unknown';depth:number};
export type Anchor = {id:string;name:string;part:string;provenance:'manual'|'confirmed_structure';evidence:string;samples:{frame:number;state:'visible'|'inferred'|'unknown'|'occluded';point:Point|null}[]};
export type ObjectFrame = {raw_index:number;sha256:string;png_base64:string;duration:number;width:number;height:number;region:{x:number;y:number;width:number;height:number}|null};
export type Surface = {id:string;name:string;start:Point;end:Point;provenance:'manual'|'scene_geometry';evidence:string};
export type ObjectState = {id:string;name:string;fps:number;loop:boolean;width:number;height:number;frames:ObjectFrame[];anchors:Anchor[];surfaces?:Surface[];visible?:boolean;tint?:string};
export type ObjectRendering = {width:number;height:number;offset:Point;scale:number;flip_x:boolean;flip_y:boolean};
export type Window = {start:number;end:number};
export type InteractionContext = {
  version:1;title:string;actor:Placement;actor_anchors:Anchor[];structure_binding?:StructureExchange['binding'];object:Placement;
  object_rendering?:ObjectRendering|null;
  object_source:{asset_id:string;revision:string;sha256:string;label:string;scope:'frozen_import'};
  object_states:ObjectState[];initial_state:string;events:{time:number;from_state:string;to_state:string}[];
  relations:{id:string;name:string;kind:'contact'|'attached'|'separated'|'surface_contact';actor_anchor:string;object_anchor:string;window:Window;tolerance_px:number;tolerance_reason:string;response_state:string|null;response_window:Window|null}[];
  interruption:'reset_on_restart';permissions:'preview_only';
};
export type InteractionSource = {work_id:string;revision:number;job_id:string;candidate:number;stage:number|null;fps:number;reference_sha256:string;token:string;frames:{index:number;raw_index:number;sha256:string;width:number;height:number}[]};
export type StructureExchange = {state:'available'|'absent'|'stale'|'unconfirmed'|'unavailable';binding:{analysis_id:string;revision:number;token:string}|null;anchors:Anchor[];relations:{frame:number;id:string;state:string;evidence:string;source:string;target:string;type?:string}[];
  point_evidence?:{anchor_id:string;frame:number;raw_index:number;sha256:string;seconds:number;origin:string;state:string;evidence:string}[]};
export type InteractionView = {document:{version:number;source:InteractionSource;context:InteractionContext;saved_at:string;token:string}|null;source:InteractionSource|null;source_current:boolean;work_current:boolean;structure:StructureExchange;error:string|null;context_version:number;model_calls:0};
export function worldPoint(point:Point,placement:Placement):Point;
export function localPoint(point:Point,placement:Placement):Point;
export function objectWorldPoint(point:Point,context:InteractionContext,state:ObjectState):Point;
export function objectLocalPoint(point:Point,context:InteractionContext,state:ObjectState):Point;
export function objectAnchorAt(context:InteractionContext,state:ObjectState,id:string,frame:number):Point|null;
export function objectAt(context:InteractionContext,seconds:number):{state:ObjectState;frame:number;image:ObjectFrame;state_started:number};
export function sampleAt(source:InteractionSource,context:InteractionContext,seconds:number):{time:number;actor:InteractionSource['frames'][number];object:ReturnType<typeof objectAt>};
export function anchorAt(anchors:Anchor[],id:string,frame:number,placement:Placement):Point|null;
export function evaluateInteraction(source:InteractionSource,context:InteractionContext):{id:string;name:string;kind:string;status:'matched'|'mismatch'|'unknown';samples:{seconds:number;actor_frame:number;object_frame:number;state:string;distance:number|null;matches:boolean|null}[];timing:{matches:boolean;error_seconds:number|null}|null;max_distance:number|null;min_distance:number|null;missing:number}[];
export function previewBounds(source:InteractionSource,context:InteractionContext):{x:number;y:number;width:number;height:number};

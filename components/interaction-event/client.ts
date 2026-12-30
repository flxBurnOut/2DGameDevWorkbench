import type { EventPlayback } from '@/features/interaction-preview/model.mjs';

export type Role = 'actor' | 'prop' | 'terminal' | 'surface_reference';
export type Point = [number, number];
export type Box = [number, number, number, number];
export type RgbTriple = [number, number, number];
export type Source = {
  sha256: string;
  version: string;
  box: Box;
  part: string | null;
};
export type Art = Source & {
  width: number;
  height: number;
  png: string;
  cache: boolean;
  parts: Record<string, { name: string; kind: string; box: Box }>;
};
export type EventSpec = {
  interaction?: {
    version: 1;
    contact: Point;
    response?: Point | null;
    max_delay_ms?: number | null;
    reversible?: boolean;
    send_timing?: boolean;
    contact_first?: boolean;
    interruption?: {
      fault_budget?: number;
      hand_error_mpx?: number;
      gap_error_mpx?: number;
      answer_error_mpx?: number;
      physics_hz?: number;
      max_lag_ms?: number;
    };
    sampling?: 'uniform' | 'events';
    solver?: 'baseline' | 'joint';
    grip?: 'actor_front' | 'wrapped';
    enhancements?: Array<'temporal' | 'matte' | 'palette' | 'raster'>;
  };
  intent: string;
  actor: Source;
  prop: Source;
  terminal: Source | null;
  surface_reference?: Source | null;
  gap: number;
  amount: number;
  amount_y?: number;
  actor_dx: number;
  actor_dy: number;
  motion: 'translate' | 'rotate_2d' | 'hinge_swing' | 'in_place';
  axis?: 'vertical' | 'horizontal';
  tip_inset?: number;
  base_on_top?: boolean;
  size: Point;
  ground: number | null;
  side: 'left' | 'right' | 'top' | 'stage';
  pivot: Point | null;
  moving: Box | null;
  attachments?: Record<string, Box> | null;
  approved_new_colors?: RgbTriple[] | null;
  sample: string | null;
};
export type Draft = Omit<EventSpec, 'actor' | 'prop'> & {
  actor?: Source;
  prop?: Source;
};
export type Preview =
  | { valid: false; code?: string; message?: string }
  | ReadyPreview;
type ReadyPreview = {
  valid: true;
  start: string;
  end: string;
  pivot: Point;
  ground: number;
  offsets: [Point, Point];
  target_end?: Point | null;
  target_fixed?: boolean;
  orientation?: { status: string; wording?: string };
  constraints?: Record<string, unknown> & {
    interruption?: { references_ready: boolean; reason?: string };
  };
  contact: {
    distance_px: number | null;
    closest_pair: [Point, Point] | null;
    codes: string[];
    evidence: string;
  };
  terminal_contact?: {
    distance_px: number | null;
    closest_pair: [Point, Point] | null;
    codes: string[];
  } | null;
  kinematics?: {
    motion: EventSpec['motion'];
    pivot: Point;
    amount: number;
    amount_y: number;
    axis: 'vertical' | 'horizontal';
    tip_inset: number;
    base_on_top: boolean;
    attachments: string[];
    attachment_boxes?: Record<string, Box>;
    approved_new_colors?: RgbTriple[];
    change_region_box?: Box;
  };
};

export function formatApprovedColors(colors?: RgbTriple[] | null): string {
  return (colors || [])
    .map(
      ([r, g, b]) =>
        '#' + [r, g, b].map((v) => v.toString(16).padStart(2, '0')).join(''),
    )
    .join(', ');
}

export type ParsedApprovedColors = {
  colors: RgbTriple[] | null;
  invalidTokens: string[];
  duplicateTokens: string[];
  error: string | null;
};

export function parseApprovedColorsInput(raw: string): ParsedApprovedColors {
  const tokens = raw.split(/[\s,;，；]+/).filter(Boolean);
  const invalidTokens: string[] = [];
  const duplicateTokens: string[] = [];
  const seen = new Set<string>();
  const triples: RgbTriple[] = [];

  for (const tok of tokens) {
    if (!/^#[0-9a-fA-F]{6}$/.test(tok)) {
      invalidTokens.push(tok);
      continue;
    }
    const lower = tok.toLowerCase();
    if (seen.has(lower)) {
      duplicateTokens.push(tok);
      continue;
    }
    seen.add(lower);
    triples.push([
      parseInt(tok.slice(1, 3), 16),
      parseInt(tok.slice(3, 5), 16),
      parseInt(tok.slice(5, 7), 16),
    ]);
  }

  if (invalidTokens.length > 0) {
    return {
      colors: null,
      invalidTokens,
      duplicateTokens,
      error: '核准色格式无效（需 #RRGGBB）：' + invalidTokens.join(', '),
    };
  }
  if (duplicateTokens.length > 0) {
    return {
      colors: null,
      invalidTokens,
      duplicateTokens,
      error: '核准色不能重复：' + duplicateTokens.join(', '),
    };
  }
  if (triples.length > 64) {
    return {
      colors: null,
      invalidTokens,
      duplicateTokens,
      error: `核准色最多支持 64 种（当前 ${triples.length} 种）`,
    };
  }
  return {
    colors: triples.length > 0 ? triples : null,
    invalidTokens,
    duplicateTokens,
    error: null,
  };
}

// Contact distance is advisory. Only the local geometry check blocks a pose.
export function freezeBlocker(
  draft: Draft,
  preview?: Preview,
  colorInputError?: string | null,
): { message: string; focusIntent?: boolean } | null {
  if (!draft.actor && !draft.prop) return { message: '请先选择角色和交互物' };
  if (!draft.actor) return { message: '请选择角色' };
  if (!draft.prop) return { message: '请选择交互物' };
  if (draft.motion !== 'in_place' && draft.terminal) {
    if (colorInputError) return { message: colorInputError };
    if (!draft.approved_new_colors || draft.approved_new_colors.length === 0) {
      return {
        message: '几何运动绑定终态图时请填写至少一个核准色（#RRGGBB）',
      };
    }
  }
  if (preview && !preview.valid) {
    if (preview.code === 'OVERLAP')
      return { message: '请先消除角色与物件的重叠' };
    if (preview.code === 'BOUNDS')
      return { message: '请先将角色和物件移回舞台内' };
    return { message: '预览未通过，请查看上方提示' };
  }
  if (!draft.intent.trim())
    return { message: '请先填写交互意图', focusIntent: true };
  if (!preview) return { message: '正在计算首末帧…' };
  return null;
}

export type EventData = {
  id: string;
  revision: number;
  state: string;
  spec: EventSpec;
  approval?: string;
  preview: Preview;
  message?: string;
  receipt?: { hint?: string; interrupted?: boolean };
  request: {
    request_id: string;
    estimated_tokens: number;
    offline: boolean;
    max_paid_calls: number;
    generation: {
      model: string;
      seed: number;
      fps: number;
      duration: number;
      resolution: string;
      frames: number;
    };
    conditions: unknown;
    orientation?: unknown;
  };
  result?: EventPlayback<{
    size: Point;
    actor_delta: Point;
    source_indices: number[];
    pts_seconds: number[];
  }> & {
    assetId: string;
    verdict: 'PASS_DUAL_TRACK' | 'FALLBACK_MERGED';
    dual_tracks_playable?: boolean;
    reasons: string[];
    sha256: string;
    source: string;
  };
};
export type Media = {
  reading_frames?: Record<string, string>;
  tracks: { actor?: string[]; prop?: string[]; merged: string[] };
  comparators?: { raw_observed?: string[] };
  merged_source?:
    | 'recomposited_dual_tracks'
    | 'purified_merged_fallback'
    | 'legacy_observed_foreground'
    | null;
  terminal: string;
  measurements: {
    accounts: Record<string, unknown>;
    kinematic_reconstruction?: Record<string, unknown> & {
      delivered_prop_mode?: string;
      fallback_audit?: {
        fallback_reason?: string | null;
        bridged_low_obs_frames?: number[];
        oom_frames?: number[];
        appearance_error_frames?: number[];
      };
      sampling?: {
        held_slots?: number[];
        selected_risks?: number[];
        contact_coverage?: { status: string };
      };
    };
    interaction_quality?: {
      interruption?: InterruptionReport;
      source_review?: {
        warnings?: { code: string; frames: number[]; selected: number[] }[];
      };
    };
  };
};
export type SwitchPlan = {
  issue_slot: number | null;
  indices: number[];
  physics_tick: number | null;
  worst_lag_ms: string;
  peak_jump_mpx: number;
};
export type Reading<T> = {
  frame: number;
  comparator: '>=';
  cut_mpx: number;
  strict_error_mpx: number;
  no: T;
  yes: T;
};
export type InterruptionReport = {
  status: 'experimental';
  mode: 'shadow';
  applied_to_measured_tracks: false;
  applied_to_playback: false;
  source_indices: number[];
  decision: 'yes' | 'no' | 'maybe' | 'conflict' | 'unavailable';
  reason?: string;
  threshold_mpx?: number;
  native_range?: [number | null, number | null];
  slot_range?: [number | null, number | null];
  prefix_mpx?: [number, number][];
  witnesses?: Partial<Record<'slot' | 'event', {
    through: number; lower_mpx: number; upper_mpx: number;
  }>>;
  witness_status?: string;
  missing_hand_frames?: number[];
  missing_gap_frames?: number[];
  sampling_needs_review?: boolean;
  slot_question?: Reading<{ slot: number | null }> | null;
  replay?: { evidence: { position_mpx: number[] }; policy: { physics_hz: number; max_lag_ms: number; hand_error_mpx: number;
    fault_budget: number; gap_error_mpx: number; answer_error_mpx: number } };
  synchronization:
    | { action: 'direct'; plan: SwitchPlan }
    | { action: 'ask'; question: Reading<SwitchPlan> }
    | { action: 'review'; reason: string };
};
// A rejected proposal alone says nothing about the track that was shipped.
export function propTrackReview(result: NonNullable<EventData['result']>, media: Media) {
  const order = result.stage.source_indices;
  const kin = media.measurements.kinematic_reconstruction;
  const audit = kin?.fallback_audit;
  if (
    result.verdict !== 'PASS_DUAL_TRACK' || result.dual_tracks_playable === false ||
    !order.length || media.tracks.prop?.length !== order.length ||
    media.tracks.actor?.length !== order.length ||
    kin?.delivered_prop_mode !== 'sam_fallback' ||
    audit?.fallback_reason === 'in_place_no_kinematics'
  ) return null;

  const frames = new Set([
    ...(audit?.bridged_low_obs_frames ?? []),
    ...(audit?.oom_frames ?? []),
    ...(audit?.appearance_error_frames ?? []),
  ]);
  const slot = order.findIndex((index) => frames.has(index));
  return { frames: [...frames].sort((a, b) => a - b), slot: slot < 0 ? null : slot };
}

export type Recent = {
  items: { id: string; title: string; state: string }[];
  offline: boolean;
  samples: { id: string; title: string }[];
};

export function editableEvent(state: string) {
  return ['draft', 'frozen', 'stale'].includes(state);
}

export async function eventReferences(spec: EventSpec, state = 'draft') {
  const art: Partial<Record<Role, Art>> = {};
  await Promise.all(
    (['actor', 'prop', 'terminal', 'surface_reference'] as const).map(
      async (role) => {
        const item = spec[role];
        if (!item) return;
        try {
          art[role] = await eventCall<Art>({
            operation: 'reference',
            role,
            sha256: item.sha256,
          });
        } catch (error) {
          // An accepted job uses its frozen preview and original receipt.
          if (editableEvent(state)) throw error;
        }
      },
    ),
  );
  return art;
}

export function source(art: Art): Source {
  return {
    sha256: art.sha256,
    version: art.version,
    box: art.box,
    part: art.part,
  };
}
export const imageUrl = (png: string) => 'data:image/png;base64,' + png;
export const initial: Draft = {
  intent: '',
  gap: 4,
  amount: 12,
  actor_dx: 0,
  actor_dy: 0,
  motion: 'translate',
  size: [128, 128],
  ground: null,
  side: 'left',
  pivot: null,
  moving: null,
  sample: null,
  terminal: null,
};

export function normalizeEventSpec(
  draft: Draft,
  fallbackIntent?: string,
): EventSpec | undefined {
  if (!draft.actor || !draft.prop) return undefined;
  const spec: EventSpec = {
    actor: draft.actor,
    prop: draft.prop,
    terminal: draft.terminal ?? null,
    intent: draft.intent.trim() || fallbackIntent || '',
    motion: draft.motion,
    gap: draft.gap,
    amount: draft.amount,
    actor_dx: draft.actor_dx,
    actor_dy: draft.actor_dy,
    moving: draft.moving ?? null,
    pivot: draft.pivot ?? null,
    side: draft.side,
    size: draft.size,
    ground: draft.ground ?? null,
    sample: draft.sample ?? null,
  };
  if (draft.interaction) spec.interaction = draft.interaction;
  if (draft.amount_y && draft.amount_y !== 0) spec.amount_y = draft.amount_y;
  if (draft.axis && draft.axis !== 'vertical') spec.axis = draft.axis;
  if (draft.tip_inset && draft.tip_inset !== 0) spec.tip_inset = draft.tip_inset;
  if (draft.base_on_top === false) spec.base_on_top = false;
  if (draft.attachments && Object.keys(draft.attachments).length > 0)
    spec.attachments = draft.attachments;
  if (draft.approved_new_colors && draft.approved_new_colors.length > 0)
    spec.approved_new_colors = draft.approved_new_colors;
  if (draft.surface_reference) spec.surface_reference = draft.surface_reference;
  return spec;
}
export async function eventCall<T>(
  command: Record<string, unknown>,
  signal?: AbortSignal,
  workspace?: string,
): Promise<T> {
  const res = await fetch('/api/workbench/interaction-event', {
    method: 'POST',
    cache: 'no-store',
    signal,
    headers: {
      'Content-Type': 'application/json',
      ...(workspace ? { 'x-forge-workspace': workspace } : {}),
    },
    body: JSON.stringify(command),
  });
  const answer = await res.json();
  if (!res.ok) {
    const { error } = answer as { error?: string | { message?: string } };
    const message = typeof error === 'string' ? error : error?.message;
    if (res.status === 422 && message?.includes('request validation failed')) {
      throw new Error(
        '工作台未能识别交互事件请求。请重启本机工作台服务后重试。',
      );
    }
    throw new Error(
      message?.replace(/^Adapter returned HTTP \d+: /, '') ||
        '请查看当前作业状态',
    );
  }
  return answer as T;
}
// Catalog summaries may not know the MIME until the original file is read.
// Bind the authoritative revision, never the gallery thumbnail.
export async function selectEventAsset(
  role: Role,
  assetId: string,
  signal: AbortSignal,
): Promise<Art> {
  const res = await fetch(
    '/api/workbench/assets?' + new URLSearchParams({ assetId }),
    { cache: 'no-store', signal },
  );
  const { asset } = (await res.json()) as {
    asset?: { revision?: string; primaryMime?: string | null };
  };
  if (!res.ok || !asset?.revision)
    throw new Error('素材已变化或暂不可读，请刷新列表后重新选择。');
  if (asset.primaryMime && asset.primaryMime !== 'image/png')
    throw new Error('请改选带透明背景的 PNG 原图。');
  signal.throwIfAborted();
  return eventCall<Art>(
    { operation: 'reference', role, assetId, assetRevision: asset.revision },
    signal,
  );
}

export async function bridgeIdentity(): Promise<string> {
  const resp = await fetch('/api/workbench/paid-tasks', { cache: 'no-store' });
  const data = (await resp.json()) as { workspaceId?: string };
  if (!resp.ok || !data.workspaceId)
    throw new Error('无法核对当前工作区，请刷新后重试');
  return data.workspaceId;
}

export async function downloadEvent(assetId: string) {
  const res = await fetch('/api/workbench/assets/download', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ assetIds: [assetId] }),
  });
  if (!res.ok || !res.headers.get('content-type')?.includes('application/zip'))
    throw new Error('交付包无法通过校验，请从资产库重新读取');
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement('a');
  a.href = url;
  a.download = 'forge-event.zip';
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

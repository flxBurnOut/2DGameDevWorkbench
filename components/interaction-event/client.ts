export type Role = 'actor' | 'prop' | 'terminal';
export type Point = [number, number];
export type Box = [number, number, number, number];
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
  intent: string;
  actor: Source;
  prop: Source;
  terminal: Source | null;
  gap: number;
  amount: number;
  actor_dx: number;
  actor_dy: number;
  motion: 'translate' | 'rotate_2d' | 'hinge_swing' | 'in_place';
  size: Point;
  ground: number | null;
  side: 'left' | 'right';
  pivot: Point | null;
  moving: Box | null;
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
};

// Contact distance is advisory. Only the local geometry check blocks a pose.
export function freezeBlocker(
  draft: Draft,
  preview?: Preview,
): { message: string; focusIntent?: boolean } | null {
  if (!draft.actor && !draft.prop) return { message: '请先选择角色和交互物' };
  if (!draft.actor) return { message: '请选择角色' };
  if (!draft.prop) return { message: '请选择交互物' };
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
  result?: {
    assetId: string;
    verdict: 'PASS_DUAL_TRACK' | 'FALLBACK_MERGED';
    reasons: string[];
    sha256: string;
    source: string;
    stage: {
      fps: number;
      size: Point;
      actor_delta: Point;
      source_indices: number[];
      pts_seconds: number[];
    };
  };
};
export type Media = {
  tracks: { actor?: string[]; prop?: string[]; merged: string[] };
  terminal: string;
  measurements: { accounts: Record<string, unknown> };
};
export type Recent = {
  items: { id: string; title: string; state: string }[];
  offline: boolean;
  samples: { id: string; title: string }[];
};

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

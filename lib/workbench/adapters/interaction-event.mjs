import { z } from 'zod/v4';
import { bearerHeaders, endpointUrl, requestJson } from './http.mjs';
import { findCapability } from '../workbench-manifest.mjs';
import { readEventReference } from '../asset-catalog.mjs';

const hash = z.string().regex(/^[a-f0-9]{64}$/);
// Fixed-length homogeneous arrays keep MCP items a schema object on all clients.
const box = z.array(z.int()).length(4);
const pair = z.array(z.int()).length(2);
const binding = z
  .object({
    sha256: hash,
    version: z.string().min(1).max(160),
    box,
    part: z.string().max(64).nullable().optional(),
  })
  .strict();
export const eventInput = z
  .object({
    operation: z.enum([
      'reference',
      'preview',
      'freeze',
      'invalidate',
      'submit',
      'get',
      'list',
      'poll',
      'recover',
      'playback',
      'sample',
    ]),
    id: z
      .string()
      .regex(/^[a-f0-9]{32}$/)
      .optional(),
    revision: z.int().min(0).optional(),
    role: z.enum(['actor', 'prop', 'terminal']).optional(),
    png: z
      .string()
      .max(12 * 1024 * 1024)
      .optional(),
    sha256: hash.optional(),
    assetId: z.string().min(1).max(500).optional(),
    assetRevision: hash.optional(),
    approval: hash.optional(),
    authorized: z.boolean().optional(),
    sample: z.string().max(48).optional(),
    spec: z
      .object({
        actor: binding,
        prop: binding,
        terminal: binding.nullable().optional(),
        intent: z.string().max(700),
        motion: z
          .enum(['translate', 'rotate_2d', 'hinge_swing', 'in_place'])
          .optional(),
        gap: z.int().optional(),
        amount: z.int().optional(),
        actor_dx: z.int().optional(),
        actor_dy: z.int().optional(),
        side: z.enum(['left', 'right']).optional(),
        size: pair.optional(),
        ground: z.int().nullable().optional(),
        moving: box.nullable().optional(),
        pivot: pair.nullable().optional(),
        sample: z.string().nullable().optional(),
      })
      .strict()
      .optional(),
  })
  .strict();

export function validateEvent(input) {
  const parsed = eventInput.safeParse(input);
  if (!parsed.success)
    return parsed.error.issues.map(
      (issue) => issue.path.join('.') + ': ' + issue.message,
    );
  if (
    input.operation === 'submit' &&
    (!input.authorized ||
      !input.approval ||
      !input.spec ||
      !input.id ||
      !input.revision)
  )
    return ['请核对冻结预览并明确授权该笔请求。'];
  return [];
}

export async function eventRequest(manifest, input) {
  const errors = validateEvent(input);
  if (errors.length)
    throw Object.assign(new Error(errors.join(' ')), { status: 400 });
  const { assetId, assetRevision, ...body } = eventInput.parse(input);
  if (assetId) {
    if (
      body.operation !== 'reference' ||
      !assetRevision ||
      body.png ||
      body.sha256
    )
      throw new Error('导入时须提供唯一素材和准确版本。');
    body.png = await readEventReference(
      manifest,
      assetId,
      assetRevision,
      body.role,
    );
  }
  const { connector } = findCapability(manifest, 'interaction-event');
  const base = process.env[connector.urlEnv] || connector.defaultUrl;
  const reply = await requestJson(endpointUrl(base, '/v1/interaction-events'), {
    method: 'POST',
    redirect: 'error',
    timeoutMs: 360000,
    headers: bearerHeaders(process.env[connector.tokenEnv]),
    body: JSON.stringify(body),
  });
  if (!reply?.ok || !reply.data) throw new Error('未收到有效的交互事件回执。');
  return reply.data;
}

function execution(value) {
  const status = ['submitted', 'processing'].includes(value.state)
    ? 'running'
    : ['unknown', 'attention_required'].includes(value.state)
      ? 'attention_required'
      : value.state === 'failed'
        ? 'failed'
        : 'completed';
  return {
    status,
    result: value,
    adapter: {
      id: 'interaction-event',
      eventId: value.id,
      revision: value.revision,
      ...(value.state === 'unknown' ? { nativeLookupPending: true } : {}),
    },
    ...(value.message ? { message: value.message } : {}),
  };
}

export async function executeEvent({ manifest, input, beginSubmission }) {
  if (input.operation === 'submit') {
    await beginSubmission({
      id: 'interaction-event',
      eventId: input.id,
      revision: input.revision,
      nativeSubmissionPending: true,
    });
  }
  return execution(await eventRequest(manifest, input));
}

export async function refreshEvent({ manifest, task }) {
  const { eventId: id, revision } = task.adapter;
  const value = await eventRequest(manifest, { operation: 'get', id });
  if (value.revision !== revision) throw new Error('原始事件版本已失效。');
  if (['submitted', 'processing'].includes(value.state))
    return execution(
      await eventRequest(manifest, { operation: 'poll', id, revision }),
    );
  return execution(value);
}

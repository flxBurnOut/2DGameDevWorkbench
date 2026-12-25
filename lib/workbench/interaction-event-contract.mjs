import { z } from 'zod/v4';

const hash = z.string().regex(/^[a-f0-9]{64}$/);
// Fixed-length homogeneous arrays keep MCP items a single schema object on all hosts.
const box = z.array(z.int()).length(4);
const pair = z.array(z.int()).length(2);
const rgb = z.array(z.int().min(0).max(255)).length(3);
const sampleId = z.string().regex(/^[a-z0-9][a-z0-9_-]{0,47}$/);

export const roleSchema = z.enum([
  'actor',
  'prop',
  'terminal',
  'surface_reference',
]);

export const bindingSchema = z
  .object({
    sha256: hash,
    version: z.string().min(1).max(160),
    box,
    part: z.string().max(64).nullable().optional(),
  })
  .strict();

const windowPair = z.array(z.number().min(0).max(1)).length(2);
export const interactionSchema = z
  .object({
    version: z.literal(1),
    contact: windowPair,
    response: windowPair.nullable().optional(),
    max_delay_ms: z.int().min(0).max(16000).nullable().optional(),
    reversible: z.boolean().optional(),
    send_timing: z.boolean().optional(),
    contact_first: z.boolean().optional(),
    interruption: z.object({
      fault_budget: z.int().min(0).max(2).optional(),
      hand_error_mpx: z.int().min(0).max(100000).optional(),
      gap_error_mpx: z.int().min(0).max(100000).optional(),
      answer_error_mpx: z.int().min(0).max(100000).optional(),
      physics_hz: z.int().min(8).max(1000).optional(),
      max_lag_ms: z.int().min(0).max(1000).optional(),
    }).strict().optional(),
    sampling: z.enum(['uniform', 'events']).optional(),
    solver: z.enum(['baseline', 'joint']).optional(),
    grip: z.enum(['actor_front', 'wrapped']).optional(),
    enhancements: z.array(z.enum(['temporal', 'matte', 'palette', 'raster'])).max(4)
      .refine((values) => new Set(values).size === values.length).optional(),
  })
  .strict()
  .refine((p) => p.contact[0] < p.contact[1] &&
    (!p.response || (p.contact[0] <= p.response[0] && p.response[0] <= p.response[1])),
    'Invalid contact or response window');

export const eventSpecSchema = z
  .object({
    interaction: interactionSchema.optional(),
    actor: bindingSchema,
    prop: bindingSchema,
    terminal: bindingSchema.nullable().optional(),
    surface_reference: bindingSchema.nullable().optional(),
    intent: z.string().min(1).max(700),
    motion: z
      .enum(['translate', 'rotate_2d', 'hinge_swing', 'in_place'])
      .optional(),
    gap: z.int().min(-128).max(512).optional(),
    amount: z.int().min(-512).max(512).optional(),
    amount_y: z.int().min(-512).max(512).optional(),
    actor_dx: z.int().min(-512).max(512).optional(),
    actor_dy: z.int().min(-512).max(512).optional(),
    axis: z.enum(['vertical', 'horizontal']).optional(),
    tip_inset: z.int().min(0).max(128).optional(),
    base_on_top: z.boolean().optional(),
    side: z.enum(['left', 'right', 'top', 'stage']).optional(),
    size: pair.optional(),
    ground: z.int().nullable().optional(),
    moving: box.nullable().optional(),
    attachments: z
      .record(z.string().min(1).max(64).regex(/\S/), box)
      .nullable()
      .optional(),
    approved_new_colors: z
      .array(rgb)
      .min(1)
      .max(64)
      .refine(
        (items) => new Set(items.map((c) => c.join(','))).size === items.length,
        'approved_new_colors must not contain duplicate colors',
      )
      .nullable()
      .optional(),
    pivot: pair.nullable().optional(),
    sample: sampleId.nullable().optional(),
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
    role: roleSchema.optional(),
    png: z
      .string()
      .max(12 * 1024 * 1024)
      .optional(),
    sha256: hash.optional(),
    assetId: z.string().min(1).max(500).optional(),
    assetRevision: hash.optional(),
    approval: hash.optional(),
    authorized: z.boolean().optional(),
    sample: sampleId.optional(),
    spec: eventSpecSchema.optional(),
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

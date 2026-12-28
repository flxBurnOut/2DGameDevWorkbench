import { bearerHeaders, endpointUrl, requestJson } from './http.mjs';
import { findCapability } from '../workbench-manifest.mjs';
import { readEventReference } from '../asset-catalog.mjs';
import {
  bindingSchema,
  eventInput,
  eventSpecSchema,
  roleSchema,
  validateEvent,
} from '../interaction-event-contract.mjs';

export { bindingSchema, eventInput, eventSpecSchema, roleSchema, validateEvent };

const deliveryOperations = new Set(['submit', 'poll', 'recover']);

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
  const row = reply.data;
  if (deliveryOperations.has(body.operation) || ['get', 'freeze', 'invalidate'].includes(body.operation)) {
    // A new freeze may skip an unpublished revision left by a crash.
    const revisionMatches = body.operation === 'freeze'
      ? row.revision > body.revision
      : body.operation === 'get' || row.revision === body.revision;
    if (!/^[a-f0-9]{32}$/.test(row.id) || (body.id && row.id !== body.id) ||
        !Number.isSafeInteger(row.revision) || row.revision < 1 || !revisionMatches)
      throw new Error('回执与原始事件或版本不一致。');
    if (row.state === 'completed' && row.result?.assetId !== 'event:' + row.id)
      return { ...row, state: 'attention_required', result: null, message: '交付结果与原事件不一致，请核对原作业。' };
  }
  return row;
}

function execution(value, waitForDelivery) {
  // A successful read of a frozen event does not complete an earlier submission.
  let status = 'completed';
  if (waitForDelivery) {
    if (['submitted', 'processing'].includes(value.state)) status = 'running';
    else if (value.state === 'failed') status = 'failed';
    else if (value.state !== 'completed') status = 'attention_required';
  }
  return {
    status,
    result: value,
    adapter: {
      id: 'interaction-event',
      eventId: value.id,
      revision: value.revision,
      ...(status === 'attention_required' ? { nativeLookupPending: true } : {}),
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
  return execution(await eventRequest(manifest, input), deliveryOperations.has(input.operation));
}

export async function refreshEvent({ manifest, task }) {
  const { eventId: id, revision } = task.adapter;
  const value = await eventRequest(manifest, { operation: 'get', id });
  if (value.revision !== revision) throw new Error('原始事件版本已失效。');
  const current = ['submitted', 'processing'].includes(value.state)
    ? await eventRequest(manifest, { operation: 'poll', id, revision })
    : value;
  return execution(current, true);
}

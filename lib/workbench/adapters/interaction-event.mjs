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

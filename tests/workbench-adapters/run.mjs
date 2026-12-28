import '../helpers/runtime-workspace.mjs';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import http from 'node:http';
import path from 'node:path';

import sharp from 'sharp';
import { getTaskResult } from '../../lib/workbench/agent-api.mjs';
import { eventRequest } from '../../lib/workbench/adapters/interaction-event.mjs';
import { planImageGenerationSize, imageAspectMatches } from '../../lib/workbench/adapters/image-generation-size.mjs';

import {
  findCapability,
  loadManifest,
  refreshTask,
  repositoryRoot,
  runConnector,
  validateInput,
} from '../../lib/workbench/runtime.mjs';

const requests = [];
let eventReply;
const generatedFrame = await sharp({
  create: {
    width: 2,
    height: 2,
    channels: 4,
    background: { r: 10, g: 20, b: 30, alpha: 1 },
  },
})
  .png()
  .toBuffer();
let baseUrl = '';
const server = http.createServer(async (request, response) => {
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  const rawBody = Buffer.concat(chunks);
  const contentType = request.headers['content-type'] ?? '';
  const body =
    rawBody.length && contentType.includes('application/json')
      ? JSON.parse(rawBody.toString('utf8'))
      : null;
  requests.push({
    method: request.method,
    url: request.url,
    headers: request.headers,
    body,
    rawBody,
  });
  response.setHeader('content-type', 'application/json');

  if (request.method === 'POST' && request.url === '/v1/interaction-events') {
    // FastAPI rejects duplicate or comma-joined content-type values.
    assert.equal(contentType, 'application/json');
    const state = body.operation === 'poll' ? 'completed' : body.id.startsWith('f') ? 'unknown' : 'submitted';
    const result = state === 'completed' ? { assetId: 'event:' + body.id } : null;
    response.end(JSON.stringify({ ok: true, data: { state, id: body.id, revision: 2, result, ...eventReply } }));
    return;
  }
  if (request.method === 'POST' && request.url === '/v1/jobs') {
    response.statusCode = 201;
    response.end(
      JSON.stringify({ ok: true, data: { job: spriteJob('created') } }),
    );
    return;
  }
  if (
    request.method === 'POST' &&
    request.url === '/v1/jobs/mock-job/generate'
  ) {
    response.end(
      JSON.stringify({
        ok: true,
        data: { job: spriteJob('provider_pending'), generation_receipt: {
          request_key: body.request_key, candidate_index: body.candidate_index ?? null, wait: body.wait,
          job_id: 'mock-job', revision: 2, state: 'returned',
        } },
      }),
    );
    return;
  }
  if (request.method === 'GET' && request.url === '/v1/jobs/mock-job') {
    response.end(
      JSON.stringify({ ok: true, data: { job: spriteJob('review_required') } }),
    );
    return;
  }
  if (request.method === 'GET' && ['/v1/jobs/queued', '/v1/jobs/not_submitted'].includes(request.url)) {
    const status = request.url.split('/').at(-1);
    const job = { job_id: status, status, motion_control: { state: 'waiting' }, candidates: [] };
    response.end(JSON.stringify({ ok: true, data: { job } }));
    return;
  }
  if (
    request.method === 'GET' &&
    new URL(request.url, baseUrl).pathname === '/v1/jobs/mock-job/candidates/1/frames/0/image'
  ) {
    response.setHeader('content-type', 'image/png');
    response.end(generatedFrame);
    return;
  }
  if (
    request.method === 'POST' &&
    [
      '/v1/jobs/mock-job/candidates/1/recover',
      '/v1/jobs/mock-job/candidates/1/attach-provider-job',
    ].includes(request.url)
  ) {
    response.end(
      JSON.stringify({ ok: true, data: { job: spriteJob('review_required') } }),
    );
    return;
  }
  response.statusCode = 404;
  response.end(JSON.stringify({ ok: false, error: { message: 'not found' } }));
});

await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
const address = server.address();
assert(address && typeof address === 'object');
baseUrl = `http://127.0.0.1:${address.port}`;
const previousSpriteUrl = process.env.SPRITE_PIPELINE_API_URL;
process.env.SPRITE_PIPELINE_API_URL = baseUrl;

try {
  const manifest = await loadManifest();
  const sprite = findCapability(manifest, 'sprite-generator');

  assert.deepEqual(
    validateInput(sprite, {
      operation: 'create-and-generate',
      characterId: 'diagnostic_dummy',
      actionId: 'idle',
      provider: 'fixture',
    }),
    [],
  );
  assert(validateInput(sprite, { operation: 'create' }).length >= 2);

  const spriteResult = await runConnector(manifest, sprite, {
    operation: 'create-and-generate',
    characterId: 'diagnostic_dummy',
    actionId: 'idle',
    provider: 'fixture',
    candidateCount: 1,
    frameCount: 1,
  });
  assert.equal(spriteResult.task.status, 'running');
  assert.equal(spriteResult.task.adapter.remoteJobId, 'mock-job');
  const createRequest = requests.find((item) => item.url === '/v1/jobs');
  assert.equal(createRequest.body.character_id, 'diagnostic_dummy');
  assert.equal(createRequest.body.action_id, 'idle');
  assert.equal(createRequest.body.candidate_count, 1);
  assert.equal(createRequest.body.frame_count, 1);
  assert.equal('taskId' in createRequest.body, false);
  assert.equal(createRequest.headers['idempotency-key'], spriteResult.task.id);

  const refreshedSprite = await refreshTask(manifest, spriteResult.task.id);
  assert.equal(refreshedSprite.task.id, spriteResult.task.id);
  assert.equal(refreshedSprite.task.status, 'attention_required');
  assert.equal(refreshedSprite.task.adapter.remoteStatus, 'review_required');
  const frameOutput = refreshedSprite.task.outputs.find((output) =>
    output.endsWith('/frames/candidate-01/frame-000.png'),
  );
  assert(frameOutput);
  assert(frameOutput.startsWith(`${manifest.workspace.outputDirectory}/${spriteResult.task.id}/`));
  const frameMetadata = await sharp(
    path.resolve(repositoryRoot, frameOutput),
  ).metadata();
  assert.equal(frameMetadata.width, 2);
  assert.equal(frameMetadata.height, 2);
  for (const [jobId, state, nextActions] of [
    ['queued', 'running', ['workbench_get_task']],
    ['not_submitted', 'not_submitted', []],
  ]) {
    const current = await runConnector(manifest, sprite, { operation: 'get', jobId });
    assert.equal(current.task.status, state);
    const summary = await getTaskResult(manifest, { taskId: current.task.id });
    assert.equal(summary.presentation.state, state);
    assert.deepEqual(summary.result.nextActions, nextActions);
  }

  const submissionCount = requests.filter(
    (r) => r.url === '/v1/jobs' || r.url.endsWith('/generate'),
  ).length;
  for (const operation of ['recover', 'attach-provider-job']) {
    const recovered = await runConnector(manifest, sprite, {
      operation,
      jobId: 'mock-job',
      candidateIndex: 1,
      ...(operation === 'attach-provider-job'
        ? { providerJobId: 'existing-provider-job' }
        : {}),
    });
    assert.equal(recovered.task.adapter.remoteJobId, 'mock-job');
  }
  assert.equal(
    requests.filter((r) => r.url === '/v1/jobs' || r.url.endsWith('/generate'))
      .length,
    submissionCount,
  );
  assert.deepEqual(
    requests.find((r) => r.url.endsWith('/attach-provider-job')).body,
    { provider_job_id: 'existing-provider-job' },
  );
  assert(
    validateInput(sprite, {
      operation: 'approve',
      jobId: 'mock-job',
      candidateIndex: 1,
    }).length > 0,
  );
  assert(
    validateInput(sprite, {
      operation: 'review-frame',
      jobId: 'mock-job',
      candidateIndex: 1,
      frameIndex: 0,
      reviewStatus: 'repair_requested',
      issueType: 'made_up',
    }).length > 0,
  );
  assert.deepEqual(planImageGenerationSize(5504, 3072), { width: 2064, height: 1152, size: '2064x1152' });
  assert.deepEqual(planImageGenerationSize(3072, 5504), { width: 1152, height: 2064, size: '1152x2064' });
  for (const [width, height] of [[128, 128], [1920, 1080], [7225, 4118], [1001, 563], [2400, 800]]) {
    const output = planImageGenerationSize(width, height);
    assert.equal(output.width % 16, 0);
    assert.equal(output.height % 16, 0);
    assert.ok(output.width * output.height >= 655360 && output.width * output.height <= 3686400);
    assert.ok(imageAspectMatches(width, height, output.width, output.height));
  }
  const event = findCapability(manifest, 'interaction-event');
  const actor = { sha256: 'c'.repeat(64), version: 'alpha-v1', box: [0,0,8,8] };
  const propBinding = { ...actor, sha256: 'd'.repeat(64) };
  const submit = {
    operation:'submit', authorized:true, approval:'a'.repeat(64), id:'e'.repeat(32), revision:2,
    spec:{ intent:'Turn the wheel', actor, prop:propBinding },
  };
  assert.deepEqual(validateInput(event, submit), []);
  assert.deepEqual(
    validateInput(event, {
      operation: 'preview',
      spec: {
        intent: 'Open the lid horizontally with handle attachment',
        actor,
        prop: propBinding,
        motion: 'hinge_swing',
        amount: -6,
        amount_y: 3,
        axis: 'horizontal',
        tip_inset: 2,
        base_on_top: false,
        side: 'top',
        attachments: { handle: [1, 2, 3, 4] },
        approved_new_colors: [
          [182, 102, 32],
          [218, 138, 42],
        ],
        surface_reference: propBinding,
      },
    }),
    [],
  );
  assert.deepEqual(
    validateInput(event, {
      operation: 'preview',
      spec: {
        intent: 'Pre-registered stage plate press',
        actor,
        prop: propBinding,
        side: 'stage',
      },
    }),
    [],
  );
  assert.deepEqual(
    validateInput(event, {
      operation: 'reference',
      role: 'surface_reference',
      sha256: 'd'.repeat(64),
    }),
    [],
  );
  for (const invalidSpec of [
    { ...submit.spec, amount_y: 600 },
    { ...submit.spec, axis: 'diagonal' },
    { ...submit.spec, tip_inset: -1 },
    { ...submit.spec, base_on_top: 'yes' },
    { ...submit.spec, side: 'bottom' },
    { ...submit.spec, approved_new_colors: [] },
    { ...submit.spec, approved_new_colors: [[1, 2, 3], [1, 2, 3]] },
    { ...submit.spec, approved_new_colors: [[300, 0, 0]] },
    { ...submit.spec, approved_new_colors: [[1, 2]] },
    { ...submit.spec, attachments: { '  ': [0, 0, 1, 1] } },
    { ...submit.spec, surface_reference: { sha256: 'bad', version: 'v1', box: [0, 0, 1, 1] } },
    { ...submit.spec, unknownKey: 1 },
  ]) {
    assert.ok(validateInput(event, { operation: 'preview', spec: invalidSpec }).length, JSON.stringify(invalidSpec));
  }
  assert.ok(validateInput(event, {...submit,authorized:false}).length);
  assert.ok(validateInput(event, {...submit,model:'other'}).length);
  const active = await runConnector(manifest,event,submit);
  assert.equal(active.task.status, 'running');
  const done = await refreshTask(manifest,active.task.id);
  assert.equal(done.task.status, 'completed');
  assert.equal(done.task.adapter.eventId, submit.id);
  const uncertain = await runConnector(manifest,event,{...submit,id:'f'.repeat(32)});
  assert.equal(uncertain.task.status, 'attention_required');
  assert.equal((await refreshTask(manifest,uncertain.task.id)).task.status,'attention_required');
  assert.deepEqual(requests.filter(r=>r.url==='/v1/interaction-events').map(r=>r.body.operation),
    ['submit','get','poll','submit','get']);
  const interrupted = await runConnector(manifest, event, { ...submit, id: 'b'.repeat(32) });
  const beforeRefresh = requests.length;
  for (const state of ['frozen', 'authorization_required', 'attention_required', 'completed']) {
    eventReply = { state, result: null };
    const check = await refreshTask(manifest, interrupted.task.id);
    assert.equal(check.task.status, 'attention_required', state);
    assert.equal(check.task.adapter.eventId, interrupted.task.adapter.eventId);
  }
  eventReply = { state: 'completed', result: { assetId: 'event:' + interrupted.task.adapter.eventId } };
  assert.equal((await refreshTask(manifest, interrupted.task.id)).task.status, 'completed');
  assert.deepEqual(requests.slice(beforeRefresh).map(r => r.body.operation), Array(5).fill('get'));
  const get = { operation: 'get', id: submit.id };
  const beforeReads = requests.length;
  for (const state of ['frozen', 'submitted', 'processing', 'unknown', 'failed', 'attention_required']) {
    eventReply = { state, result: null };
    const read = await runConnector(manifest, event, get);
    assert.equal(read.task.status, 'completed');
    await refreshTask(manifest, read.task.id);
  }
  assert.deepEqual(requests.slice(beforeReads).map(r => r.body.operation), Array(6).fill('get'));
  eventReply = { state: 'completed', result: { assetId: 'event:' + 'd'.repeat(32) } };
  const mismatch = await eventRequest(manifest, get);
  assert.equal(mismatch.state, 'attention_required');
  assert.equal(mismatch.result, null);
  const freeze = { operation: 'freeze', id: submit.id, revision: 2, spec: submit.spec };
  eventReply = { id: 'a'.repeat(32), revision: 3 };
  await assert.rejects(eventRequest(manifest, freeze), /原始事件或版本/);
  eventReply = { revision: 2 };
  await assert.rejects(eventRequest(manifest, freeze), /原始事件或版本/);
  eventReply = { state: 'frozen', revision: 4 };
  assert.equal((await eventRequest(manifest, freeze)).revision, 4);
  for (const operation of ['invalidate', 'poll', 'recover'])
    await assert.rejects(eventRequest(manifest, { operation, id: submit.id, revision: 2 }), /原始事件或版本/);
  eventReply = undefined;

  assert.throws(() => planImageGenerationSize(0, 100), /无效/);
  assert.throws(() => planImageGenerationSize(400, 100), /3:1/);
  assert.equal(imageAspectMatches(1024, 1024, 2048, 1024), false);
  console.log(JSON.stringify({
    spriteAdapter: 'ok', imageGenerationSizing: 'ok',
    spriteTaskId: refreshedSprite.task.id, outputs: refreshedSprite.task.outputs,
    realProviderRequests: 0,
  }, null, 2));
} finally {
  if (previousSpriteUrl === undefined)
    delete process.env.SPRITE_PIPELINE_API_URL;
  else process.env.SPRITE_PIPELINE_API_URL = previousSpriteUrl;
  await new Promise((resolve, reject) =>
    server.close((error) => (error ? reject(error) : resolve())),
  );
}

function spriteJob(status) {
  return {
    job_id: 'mock-job',
    status,
    revision: 2,
    candidates: [
      {
        candidate_index: 1,
        frames: [
          {
            index: 0,
            active_path: 'candidates/candidate_01/frames/frame_000.png',
            sha256: createHash('sha256').update(generatedFrame).digest('hex'),
          },
        ],
      },
    ],
    export: null,
  };
}

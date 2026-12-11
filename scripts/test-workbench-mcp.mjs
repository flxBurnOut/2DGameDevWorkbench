#!/usr/bin/env node
import '../tests/helpers/runtime-workspace.mjs';

import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';
import assert from 'node:assert/strict';
import { access, readFile, readdir } from 'node:fs/promises';
import { loadManifest } from '../lib/workbench/workbench-manifest.mjs';
import { agentRequest } from '../lib/workbench/agent-api.mjs';
import { imageEditOperationSchema } from '../lib/workbench/image-edit-contract.mjs';
import { clientProfile, clientEnvironment, eventMedia } from '../lib/workbench/mcp-client.mjs';

const scriptDirectory = path.dirname(fileURLToPath(import.meta.url));
const repositoryRoot = path.resolve(scriptDirectory, '..');
const expectedTools = [
  'workbench_list_capabilities',
  'workbench_interaction_event',
  'workbench_get_guidance',
  'workbench_describe_capability',
  'workbench_prepare_task',
  'workbench_run_task',
  'workbench_get_task',
  'workbench_get_environment',
  'workbench_start_services',
  'workbench_start_frontend',
  'workbench_present',
  'workbench_get_frontend_context',
  'workbench_list_presets',
  'workbench_interactable_template',
  'workbench_list_tasks',
  'workbench_get_result',
  'workbench_read_artifact',
];

const client = new Client(
  { name: 'workbench-self-test', version: '0.2.0' },
  { capabilities: {} },
);
const transport = new StdioClientTransport({
  command: process.execPath,
  args: ['scripts/workbench-mcp.mjs'],
  cwd: repositoryRoot,
  stderr: 'pipe',
  env: {
    ...Object.fromEntries(
      Object.entries(process.env).filter((entry) => entry[1] !== undefined),
    ),
    GEMINI_API_KEY: '',
    OPENAI_API_KEY: '',
    MAP_STITCHER_IMAGE_PROVIDER: '',
  },
});

try {
  await client.connect(transport);
  assert.ok(client.getInstructions()?.trim());
  const environment = await client.callTool({
    name: 'workbench_get_environment',
    arguments: {},
  });
  assert.equal(environment.isError, undefined);
  assert.equal(
    environment.structuredContent.frontend.hostAction.tool,
    'present_files',
  );
  assert.ok(environment.structuredContent.frontend.hostAction.arguments.cwd);
  assert.equal(typeof environment.structuredContent.frontend.ready, 'boolean');

  const listed = await client.listTools();
  const names = listed.tools.map((tool) => tool.name);
  const byName = (a, b) => a.localeCompare(b);
  assert.deepEqual([...names].sort(byName), [...(await loadManifest()).agentAssets.mcpServer.tools].sort(byName));
  for (const [clientName, expected] of [['codex-mcp-client', 'codex'], ['Antigravity IDE', 'antigravity'],
    ['agy', 'antigravity'], ['opencode', 'opencode'], ['OpenCode Desktop', 'opencode'], ['CodeBuddy', 'workbuddy'], ['other', 'generic']]) {
    assert.equal(clientProfile(clientName, ''), expected);
  }
  const starting = {status:'starting', frontend:{ready:false, hostAction:{tool:'present_files'}}, message:'WorkBuddy'};
  for (const host of ['codex', 'antigravity', 'opencode']) {
    const named = clientEnvironment({environment:starting}, host, 'test');
    assert.equal(named.mcp.host, host);
    assert.equal(named.environment.frontend.ready, false);
    assert.doesNotMatch(JSON.stringify(named), /WorkBuddy|present_files/);
  }
  assert.equal(clientEnvironment(starting, 'workbuddy', 'test'), starting);
  const rawSecret = Buffer.from('RAW_OBSERVED_PIXELS').toString('base64');
  const pbPayload = {
    verdict: 'FALLBACK_MERGED',
    merged_source: 'purified_merged_fallback',
    tracks: { merged: [rawSecret] },
    comparators: { raw_observed: [rawSecret, rawSecret] },
    terminal: rawSecret,
    measurements: { accounts: {} },
  };
  for (const mode of ['images', 'metadata']) {
    const stripped = eventMedia(pbPayload, { operation: 'playback', media: mode, track: 'merged' }, 'opencode');
    assert.equal(stripped.comparators, undefined, `eventMedia(${mode}) must strip raw comparator pixels`);
    assert.deepEqual(stripped.availableComparators, ['raw_observed']);
    if (mode === 'metadata') {
      assert.equal(stripped.images, undefined);
      assert.doesNotMatch(JSON.stringify(stripped), new RegExp(rawSecret));
    }
  }
  const fill = rgba => imageEditOperationSchema.safeParse({type:'fill', x:1, y:1, rgba}).success;
  assert(fill([0, 1, 2, 255]));
  for (const invalid of [[0,1,2], [0,1,2,3,4], [0,1,2,256], [-1,1,2,3], [0,1.5,2,3]]) assert(!fill(invalid));
  for (const {name, inputSchema} of listed.tools) {
    // Some hosts filter the entire tool when items is positional.
    const inspect = schema => {
      if (!schema || typeof schema !== 'object') return;
      assert(!Array.isArray(schema.items), name + ' requires one items schema');
      for (const child of Object.values(schema)) inspect(child);
    };
    inspect(inputSchema);
  }
  const spec = listed.tools.find(t => t.name === 'workbench_interaction_event').inputSchema.properties.spec.properties;
  for (const [schema, count] of [[spec.actor.properties.box, 4], [spec.size, 2]]) {
    assert.equal(schema.minItems, count);
    assert.equal(schema.maxItems, count);
    assert.equal(schema.items.type, 'integer');
  }
  for (const field of ['amount_y', 'axis', 'tip_inset', 'base_on_top', 'attachments', 'surface_reference', 'approved_new_colors']) {
    assert.ok(Object.hasOwn(spec, field), `workbench_interaction_event spec missing ${field}`);
  }
  assert.deepEqual(spec.side.enum, ['left', 'right', 'top', 'stage']);
  const roleEnum = listed.tools.find(t => t.name === 'workbench_interaction_event').inputSchema.properties.role.enum;
  assert.ok(roleEnum.includes('surface_reference'));
  assert.equal(
    listed.tools.find((tool) => tool.name === 'workbench_start_frontend')
      .annotations.readOnlyHint,
    false,
  );
  for (const expected of expectedTools) {
    if (!names.includes(expected)) {
      throw new Error(`Missing MCP tool: ${expected}`);
    }
  }

  const capabilities = await client.callTool({
    name: 'workbench_list_capabilities',
    arguments: {},
  });
  if (capabilities.isError || !capabilities.structuredContent) {
    throw new Error('Capability listing failed.');
  }

  const guide = await agentRequest(await loadManifest(), 'guidance');
  assert.deepEqual(capabilities.structuredContent.conversationGuidance, guide);
  assert.equal(guide.createsTask, false);
  assert.equal(guide.providerCalled, false);
  assert.equal(guide.topic, 'overview');
  const manifest = await loadManifest();
  assert.deepEqual(guide.topics, manifest.agentAssets.guidanceTopics);
  const eventGuide = guide.topics.find(t => t.id === 'interaction-event');
  assert.equal(eventGuide.capabilityId, 'interaction-event');
  const eventDescription = await client.callTool({ name: 'workbench_describe_capability', arguments: {capabilityId: 'interaction-event'} });
  assert.deepEqual(eventDescription.structuredContent.guidanceTopics, [eventGuide]);
  assert.equal(guide.text, await readFile(path.join(repositoryRoot, guide.source), 'utf8'));
  const taskDirectory = path.join(repositoryRoot, manifest.workspace.taskDirectory);
  const tasksBeforeGuidance = await readdir(taskDirectory).catch(() => []);
  assert.equal(listed.tools.find(tool => tool.name === 'workbench_get_guidance').annotations.readOnlyHint, true);
  const overview = await client.callTool({ name: 'workbench_get_guidance', arguments: {} });
  assert.deepEqual(overview.structuredContent, guide);
  for (const topic of guide.topics) {
    const response = await client.callTool({ name: 'workbench_get_guidance', arguments: { topic: topic.id } });
    assert.ok(!response.isError, JSON.stringify(response));
    const value = response.structuredContent;
    assert.equal(value.source, topic.source);
    assert.equal(value.text, await readFile(path.join(repositoryRoot, topic.source), 'utf8'));
    if (topic.id === 'agent-tools') {
      const documented = new Set(value.text.match(/\bworkbench_[a-z0-9_]+\b/g));
      assert.deepEqual(documented, new Set(names), 'Keep the public MCP tool index in sync with discovery.');
    }
    assert.equal(value.topics, undefined, 'a requested topic does not reload all guidance');
    assert.equal(value.createsTask, false);
    assert.equal(value.providerCalled, false);
    assert.deepEqual(JSON.parse(response.content[0].text), value, 'text-only clients receive the same topic');
  }
  for (const topic of ['unknown-topic', '../SECURITY.md', '']) {
    const response = await client.callTool({ name: 'workbench_get_guidance', arguments: { topic } });
    assert.ok(response.isError, 'unregistered topics and paths must be rejected');
  }
  assert.deepEqual(await readdir(taskDirectory).catch(() => []), tasksBeforeGuidance);
  await assert.rejects(
    agentRequest(await loadManifest(), 'guidance', { prompt: 'make a chest' }),
    /Invalid/,
  );

  const prepared = await client.callTool({
    name: 'workbench_prepare_task',
    arguments: {
      capabilityId: 'sprite-generator',
      input: {
        operation: 'create',
        characterId: 'diagnostic_dummy',
        actionId: 'idle',
        provider: 'fixture',
      },
    },
  });
  if (
    prepared.isError ||
    prepared.structuredContent?.status !== 'prepared' ||
    typeof prepared.structuredContent?.taskId !== 'string'
  ) {
    throw new Error('Task preparation failed.');
  }

  const task = await client.callTool({
    name: 'workbench_get_task',
    arguments: { taskId: prepared.structuredContent.taskId },
  });
  if (
    task.isError ||
    task.structuredContent?.task?.id !== prepared.structuredContent.taskId
  ) {
    throw new Error('Prepared task could not be read back.');
  }

  const detailedTask = await client.callTool({ name: 'workbench_get_task', arguments: { taskId: prepared.structuredContent.taskId, detail: true } });
  assert.equal(JSON.parse(detailedTask.content[0].text).task.input.characterId, 'diagnostic_dummy');

  const beforeUnknown = await client.callTool({ name: 'workbench_list_tasks', arguments: {} });
  assert.equal(JSON.parse(beforeUnknown.content[0].text).snapshot, beforeUnknown.structuredContent.snapshot);
  assert.equal(JSON.parse(beforeUnknown.content[0].text).nextOffset, beforeUnknown.structuredContent.nextOffset);
  assert(!capabilities.structuredContent.capabilities.some((c) => c.id === 'map-stitcher'));
  for (const name of ['workbench_prepare_task', 'workbench_run_task', 'workbench_describe_capability']) {
    const blocked = await client.callTool({ name, arguments: { capabilityId: 'map-stitcher', ...(name === 'workbench_describe_capability' ? {} : { input: { operation: 'compose' } }) } });
    assert(blocked.isError);
    assert.match(blocked.content[0].text, /Unknown capability/);
  }
  const afterUnknown = await client.callTool({ name: 'workbench_list_tasks', arguments: {} });
  assert.deepEqual(afterUnknown.structuredContent, beforeUnknown.structuredContent);
  for (const kind of ['inspect', 'toggle', 'pickup', 'sequence']) {
    const candidate = await client.callTool({ name: 'workbench_interactable_template', arguments: { kind } });
    assert(!candidate.isError);
    assert.equal(candidate.structuredContent.project.objects[0].behavior.kind, kind);
  }
  const template = await client.callTool({ name: 'workbench_interactable_template', arguments: { kind: 'toggle', name: '可开关的门' } });
  assert(!template.isError);
  assert.equal(template.structuredContent.createsTask, false);
  assert.equal(template.structuredContent.project.objects[0].behavior.kind, 'toggle');
  assert.deepEqual((await client.callTool({ name: 'workbench_list_tasks', arguments: {} })).structuredContent, beforeUnknown.structuredContent);
  const project = template.structuredContent.project;
  project.objects[0].content.prompt = '按 E 开门';
  const saved = await client.callTool({ name: 'workbench_run_task', arguments: { capabilityId: 'interactable-editor', input: { operation: 'save-project', project } } });
  assert(!saved.isError);
  assert.equal(saved.structuredContent.status, 'completed');
  assert(!saved.structuredContent.outputs.some((p) => p.endsWith('.zip')));
  const savedResult = await client.callTool({ name: 'workbench_get_result', arguments: { taskId: saved.structuredContent.taskId } });
  assert.equal(savedResult.structuredContent.result.exported, false);
  assert.match(savedResult.structuredContent.viewPath, /interactable-editor\?task=/);
  const savedSource = saved.structuredContent.outputs.find((p) => p.endsWith('/interactable-project.json'));
  const sourceResult = await client.callTool({ name: 'workbench_read_artifact', arguments: { taskId: saved.structuredContent.taskId, artifactPath: savedSource } });
  assert.equal(sourceResult.structuredContent.value.objects[0].content.prompt, '按 E 开门');
  project.objects[0].activation.key = 'F';
  project.objects[0].content.prompt = '按 F 开门';
  const command = { capabilityId: 'interactable-editor', input: { operation: 'save-project', project }, commandId: 'mcp:revision' };
  const staged = await client.callTool({ name: 'workbench_prepare_task', arguments: command });
  assert.equal(staged.structuredContent.status, 'prepared');
  const revised = await client.callTool({ name: 'workbench_run_task', arguments: command });
  assert(!revised.isError);
  assert.equal(revised.structuredContent.taskId, staged.structuredContent.taskId);
  const repeated = await client.callTool({ name: 'workbench_run_task', arguments: command });
  assert.equal(repeated.structuredContent.taskId, staged.structuredContent.taskId);
  assert.equal(repeated.structuredContent.replayed, true);
  const compactRevision = await client.callTool({ name: 'workbench_get_task', arguments: { commandId: command.commandId } });
  assert.equal(compactRevision.structuredContent.task.input.project.objects, undefined);
  const revision = await client.callTool({ name: 'workbench_get_task', arguments: { taskId: revised.structuredContent.taskId, detail: true } });
  assert.equal(revision.structuredContent.task.input.project.projectId, project.projectId);
  assert.equal(revision.structuredContent.task.input.project.objects[0].definitionId, project.objects[0].definitionId);
  assert.equal(revision.structuredContent.task.input.project.objects[0].activation.key, 'F');
  const previousSource = await client.callTool({ name: 'workbench_read_artifact', arguments: { taskId: saved.structuredContent.taskId, artifactPath: savedSource } });
  assert.equal(previousSource.structuredContent.value.objects[0].activation.key, 'E');


  const invalid = await client.callTool({
    name: 'workbench_prepare_task',
    arguments: {
      capabilityId: 'sprite-generator',
      input: {},
    },
  });
  if (!invalid.isError) {
    throw new Error('Invalid task input was accepted.');
  }

  const interactionDescription = await client.callTool({
    name: 'workbench_describe_capability',
    arguments: { capabilityId: 'interactable-editor' },
  });
  assert(!interactionDescription.isError);
  const interaction = await client.callTool({
    name: 'workbench_run_task',
    arguments: {
      capabilityId: 'interactable-editor',
      input: {
        operation: 'export-godot',
        targetProfile: 'generic',
        project,
      },
    },
  });
  assert(!interaction.isError, JSON.stringify(interaction));
  assert.equal(interaction.structuredContent?.status, 'completed');
  assert(
    interaction.structuredContent.outputs.some((output) =>
      output.endsWith('/interactables.zip'),
    ),
  );
  const interactionTask = await client.callTool({
    name: 'workbench_get_task',
    arguments: { taskId: interaction.structuredContent.taskId },
  });
  assert.equal(interactionTask.structuredContent?.task?.status, 'completed');
  for (const output of interaction.structuredContent.outputs)
    await access(path.join(repositoryRoot, output));

  process.stdout.write(
    `${JSON.stringify(
      {
        server: 'ok',
        tools: names,
        capabilities:
          capabilities.structuredContent.capabilities?.map(
            (capability) => capability.id,
          ) ?? [],
        preparedTask: prepared.structuredContent.taskId,
        manualMapExecution: 'blocked without creating tasks',
        invalidInputRejected: true,
        interactionExport: {
          taskId: interaction.structuredContent.taskId,
          status: interaction.structuredContent.status,
          outputs: interaction.structuredContent.outputs,
        },
      },
      null,
      2,
    )}\n`,
  );
} finally {
  await client.close();
}

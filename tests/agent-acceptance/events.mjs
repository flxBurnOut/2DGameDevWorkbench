import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';
import {
  installConfig,
  projectConfig,
} from '../../scripts/agent-mcp-config.mjs';
import { eventMedia } from '../../lib/workbench/mcp-client.mjs';

const tool = 'workbench_interaction_event';
const read = (response) => response.structuredContent;
async function call(client, name, input = {}, error = false, imageCount = 0) {
  const result = await client.callTool({ name, arguments: input });
  assert.equal(
    Boolean(result.isError),
    error,
    name +
      ' ' +
      (input.operation || '') +
      (result.isError ? ' ' + result.content[0].text.slice(0, 200) : ''),
  );
  const images = result.content.filter((block) => block.type === 'image');
  assert.equal(images.length, imageCount);
  for (const image of images) {
    assert.equal(image.mimeType, 'image/png');
    assert.equal(
      Buffer.from(image.data, 'base64').subarray(1, 4).toString(),
      'PNG',
    );
    assert(!JSON.stringify(read(result)).includes(image.data));
  }
  return read(result);
}

// Run both generated stdio profiles against the same temporary, offline-only service.
export async function verifyEventClients({
  root,
  directory,
  env,
  python,
  report,
}) {
  assert.match(env.SPRITE_PIPELINE_API_URL, /^http:\/\/127\.0\.0\.1:\d+$/);
  assert.throws(() => projectConfig('other'));
  const clients = [];
  try {
    for (const host of ['codex', 'antigravity', 'opencode']) {
      const file = await installConfig(host, directory);
      await assert.rejects(installConfig(host, directory), /已存在/);
      assert.equal(
        await readFile(path.join(directory, file), 'utf8'),
        projectConfig(host, directory).text,
      );
      const { text } = projectConfig(host, root);
      const config =
        host === 'codex'
          ? JSON.parse(
              execFileSync(
                python,
                [
                  '-B',
                  '-c',
                  'import json,sys,tomllib; print(json.dumps(tomllib.loads(sys.stdin.buffer.read().decode())))',
                ],
                { input: text, encoding: 'utf8', windowsHide: true },
              ),
            ).mcp_servers
          : host === 'opencode'
            ? JSON.parse(text).mcp.servers
            : JSON.parse(text).mcpServers;
      const rawServer = config['2d-game-workbench'];
      const server =
        host === 'opencode'
          ? (() => {
              assert.equal(rawServer.type, 'local');
              assert.equal(rawServer.protocol, 'legacy');
              assert(rawServer.timeout.execution > 360_000);
              return {
                cwd: rawServer.cwd,
                command: rawServer.command[0],
                args: rawServer.command.slice(1),
                env: rawServer.environment,
                timeoutSeconds: rawServer.timeout.execution / 1000,
              };
            })()
          : rawServer;
      assert.equal(server.cwd, root);
      assert.equal(server.command, process.execPath);
      assert.deepEqual(server.args, [
        path.join(root, 'scripts/workbench-mcp.mjs'),
      ]);
      assert((server.tool_timeout_sec ?? server.timeoutSeconds) > 360);
      assert.deepEqual(server.env, { FORGE_MCP_HOST: host });
      const client = new Client({ name: 'fixture-client', version: '1' });
      clients.push(client);
      await client.connect(
        new StdioClientTransport({
          ...server,
          env: { ...env, ...server.env },
          stderr: 'pipe',
        }),
      );
      const environment = await call(client, 'workbench_get_environment');
      assert.equal(environment.mcp.host, host);
      assert.equal(environment.mcp.eventTool, tool);
      assert.equal(environment.frontend.hostAction, undefined);
      assert.equal(
        environment.pipeline.capabilities.interactionEvent.compatible,
        true,
      );
      assert((await client.listTools()).tools.some((t) => t.name === tool));
      assert.match(
        (
          await call(client, 'workbench_get_guidance', {
            topic: 'interaction-event',
          })
        ).text,
        /FALLBACK_MERGED/,
      );
      assert.equal(
        (await call(client, tool, { operation: 'list' })).offline,
        true,
      );
    }
    const [codex, agy, opencode] = clients;
    const bind = async (role, file) => {
      const png = (await readFile(path.join(root, file))).toString('base64');
      const { sha256, version, box, part } = await call(
        codex,
        tool,
        { operation: 'reference', role, png },
        false,
        1,
      );
      return { sha256, version, box, part };
    };
    const spec = {
      actor: await bind(
        'actor',
        'Tools/SpritePipeline/presets/characters/diagnostic_dummy/idle_reference.png',
      ),
      prop: await bind('prop', 'Tools/PixelProp/examples/battery-128.png'),
      intent: 'Push the battery to the right.',
      size: [192, 128],
      gap: 4,
      amount: 12,
    };
    const preview = { operation: 'preview', spec };
    const pair = await call(agy, tool, preview, false, 2);
    assert.equal(pair.valid, true);
    assert.deepEqual(
      pair.images.map((i) => i.role),
      ['start', 'end'],
    );
    const opencodePair = await call(opencode, tool, preview, false, 2);
    assert.equal(opencodePair.valid, true);
    assert.deepEqual(
      opencodePair.images.map((i) => i.role),
      ['start', 'end'],
    );
    assert.equal(
      (await call(codex, tool, { ...preview, media: 'metadata' })).images,
      undefined,
    );
    assert((await call(codex, tool, { ...preview, media: 'raw' })).start);
    await call(agy, tool, { ...preview, track: 'actor' }, true);
    await call(agy, tool, { ...preview, spec: { ...spec, size: [128] } }, true);
    const verticalPreview = await call(
      agy,
      tool,
      {
        operation: 'preview',
        spec: {
          ...spec,
          motion: 'translate',
          amount: 0,
          amount_y: -4,
          actor_dy: -4,
          base_on_top: false,
        },
      },
      false,
      2,
    );
    assert.equal(verticalPreview.valid, true);
    assert.equal(verticalPreview.kinematics.amount_y, -4);
    assert.equal(verticalPreview.kinematics.base_on_top, false);
    const hingePreview = await call(
      codex,
      tool,
      {
        operation: 'preview',
        spec: {
          ...spec,
          motion: 'hinge_swing',
          amount: -6,
          axis: 'horizontal',
          tip_inset: 1,
        },
      },
      false,
      2,
    );
    assert.equal(hingePreview.valid, true);
    assert.equal(hingePreview.kinematics.axis, 'horizontal');
    assert.equal(hingePreview.kinematics.tip_inset, 1);
    await call(agy, tool, { operation: 'preview', spec: { ...spec, tip_inset: -1 } }, true);
    const example = {
      tracks: { actor: ['a'], prop: ['p'], merged: ['m'] },
      terminal: 'end',
    };
    assert.deepEqual(
      eventMedia(
        example,
        { operation: 'playback', track: 'prop' },
        'codex',
      ).images.map((i) => i.data),
      ['p', 'end'],
    );
    assert.equal(
      eventMedia(example, { operation: 'playback' }, 'generic'),
      example,
    );
    report.checks.push(
      'Codex TOML, Antigravity JSON and OpenCode JSON launch, event references and cross-client preview',
    );
    if (
      !['ffmpeg', 'ffprobe'].every(
        (binary) =>
          spawnSync(binary, ['-version'], { windowsHide: true }).status === 0,
      )
    ) {
      report.checks.push('SKIPPED event fixture delivery: FFmpeg required');
      return;
    }
    const initial = await call(
      codex,
      tool,
      { operation: 'freeze', revision: 0, spec },
      false,
      2,
    );
    assert.equal(initial.request.offline, true);
    const previous = { id: initial.id, revision: initial.revision };
    await call(agy, tool, { operation: 'invalidate', ...previous });
    const frozen = await call(
      codex,
      tool,
      { operation: 'freeze', ...previous, spec: { ...spec, gap: 5 } },
      false,
      2,
    );
    const { id, revision, approval } = frozen;
    assert.equal(frozen.request.offline, true);
    assert.equal(frozen.request.max_paid_calls, 0);
    assert.equal(revision, initial.revision + 1);
    await call(
      agy,
      tool,
      {
        operation: 'submit',
        ...previous,
        authorized: true,
        spec: initial.spec,
        approval: initial.approval,
      },
      true,
    );
    const resumed = await call(agy, tool, { operation: 'get', id });
    assert.deepEqual(resumed.spec, frozen.spec);
    assert.equal(resumed.preview.start, undefined);
    const shown = await call(agy, 'workbench_present', { eventId: id });
    assert.equal(new URL(shown.viewUrl).searchParams.get('event'), id);
    assert.equal(shown.createsTask, false);
    const submit = {
      operation: 'submit',
      id,
      revision,
      spec: resumed.spec,
      approval,
    };
    await call(agy, tool, submit, true);
    await call(
      agy,
      tool,
      { ...submit, authorized: true, approval: '0'.repeat(64) },
      true,
    );
    assert.equal(
      (await call(agy, tool, { ...submit, authorized: true })).state,
      'submitted',
    );
    await call(codex, tool, { ...submit, authorized: true }, true);
    const completed = await call(codex, tool, {
      operation: 'poll',
      id,
      revision,
    });
    assert.equal(completed.state, 'completed', completed.message);
    assert.equal(completed.result.verdict, 'FALLBACK_MERGED');
    const fromLibrary = await call(agy, 'workbench_present', {
      assetId: completed.result.assetId,
    });
    assert.equal(fromLibrary.viewUrl, shown.viewUrl);
    const playback = { operation: 'playback', id };
    const frames = await call(agy, tool, playback, false, 9);
    assert.deepEqual(frames.availableTracks, ['merged']);
    assert.equal(frames.images.at(-1).role, 'terminal');
    assert.equal(frames.measurements.applied_to_measured_tracks, false);
    await call(codex, tool, { ...playback, track: 'actor' }, true);
    report.checks.push(
      'Cross-client authorization, exact event page, no duplicate submit, merged playback and independent terminal',
    );
  } finally {
    await Promise.all(clients.map((client) => client.close()));
  }
}

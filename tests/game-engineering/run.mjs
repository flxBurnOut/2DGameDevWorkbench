import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { constants as fsConstants } from 'node:fs';
import { mkdtemp, mkdir, readFile, writeFile, cp, access } from 'node:fs/promises';
import path from 'node:path';
import { createHash } from 'node:crypto';
import JSZip from 'jszip';
import { packAssetArchive } from '../../lib/workbench/asset-catalog.mjs';
import { fixtureReconstruction } from './measurement-fixture.mjs';
import { resolveEventClock } from '../../features/interaction-preview/model.mjs';
import sharp from 'sharp';
import { getConversationGuidance } from '../../lib/workbench/agent-api.mjs';
import { inspectAssetPackage } from '../../lib/workbench/asset-packages.mjs';

const root = process.cwd();
const python = process.env.WORKBENCH_TEST_PYTHON || path.join(root, 'Tools/SpritePipeline/.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
if (process.argv[2] !== '--isolated-engineering') {
  const child = spawnSync(python, ['-E', '-s', '-B', 'tests/offline/launch.py', process.execPath, process.argv[1],
    '--isolated-engineering', ...process.argv.slice(2)], { stdio: 'inherit' });
  if (child.error) throw child.error;
  process.exit(child.status ?? 1);
}
// A review copy must be selected explicitly. Ambient skill paths are ignored.
const skill = process.argv[3] === '--skill' ? path.resolve(process.argv[4]) : '.agents/skills/forge-game-engineering';
assert(!path.relative(root, skill).startsWith('..'), 'skill must be inside this worktree');
assert.equal(process.env.FORGE_TEST_ISOLATED, '1');
assert.equal(process.env.FORGE_COIP_OFFLINE, '1');
for (const key of ['SPRITE_PIPELINE_HOME', 'SPRITE_PIPELINE_INSTALL_ROOT', 'HTTP_PROXY', 'HTTPS_PROXY', 'TOKENHUB_API_KEY']) {
  assert.equal(process.env[key], undefined, 'unexpected inherited environment variable ' + key);
}
await mkdir('work', { recursive: true });
const dir = await mkdtemp(path.join(root, 'work/engineering-test-'));
const fixtures = path.join(dir, 'fixtures');
await mkdir(fixtures);
const transportLog = path.join(dir, 'transport.log');
process.env.FORGE_TRANSPORT_LOG = transportLog;
function transportAccounting(log, { requireWorkerGuard = true } = {}) {
  const ops = log.trim().split('\n');
  const count = (op) => ops.filter((value) => value === op).length;
  const operations = { submit: count('submit'), poll: count('poll'), download: count('download') };
  const measured = (!requireWorkerGuard || count('worker_guard') > 0) && Object.values(operations).every((n) => n > 0);
  assert(measured, 'unmeasured provider operations');
  assert.equal(count('live'), 0, 'live backend selected');
  assert.equal(count('egress'), 0, 'external network attempted');
  return { operations, paidCallsMeasured: measured, measuredPaidCalls: count('live'), measuredNetworkEgressAttempts: count('egress') };
}
for (const bad of ['', 'submit\npoll', 'submit\npoll\ndownload', 'worker_guard\nsubmit\npoll\ndownload\nlive', 'worker_guard\nsubmit\npoll\ndownload\negress']) {
  assert.throws(() => transportAccounting(bad));
}
function checkGodotVersion(version, required) {
  const match = /^(\d+)\.(\d+)\.(\d+)(?:\..+)?$/.exec(version);
  assert(match, version);
  const triple = match.slice(1).map(Number);
  assert.deepEqual(required ? triple : triple.slice(0, 2), required ? [4, 7, 2] : [4, 7], version);
}
assert.throws(() => checkGodotVersion('4.7.20.stable', true));
checkGodotVersion('4.7.2.stable', true);
const hash = (data) => createHash('sha256').update(data).digest('hex');
async function run(command, args, env = {}) {
  return await new Promise((resolve, reject) => {
    const child = spawn(command, args, { cwd: root, windowsHide: true, env: { ...process.env, ...env }, stdio: ['ignore', 'pipe', 'pipe'] });
    let output = '';
    child.stdout.on('data', (c) => { output += c; });
    child.stderr.on('data', (c) => { output += c; });
    const timeout = setTimeout(() => { child.kill(); reject(new Error(`Timed out: ${command}\n${output}`)); }, 480_000);
    child.once('error', (error) => { clearTimeout(timeout); reject(error); });
    child.once('close', (code, signal) => {
      clearTimeout(timeout);
      if (code !== 0) reject(new Error(`${command} ${args[0]} exited ${signal ?? code}\n${output}`));
      else resolve(output);
    });
  });
}
const manifest = JSON.parse(await readFile('workbench/manifest.json', 'utf8'));
const guide = await getConversationGuidance(manifest);
assert.deepEqual(guide.engineering, manifest.agentAssets.engineering);
assert.equal(guide.engineering.createsTask, false);
assert.equal(guide.engineering.mode, 'external-agent');
await access(guide.engineering.skill);
await access(guide.engineering.guide);
assert(!manifest.capabilities.some((c) => c.id === 'forge-game-engineering'));
console.log('PASS manifest-driven engineering discovery without a production capability');

const colors = ['#ff0000', '#00ff00', '#0000ff'];
const images = await Promise.all(colors.map((background) => sharp({ create: { width: 32, height: 32, channels: 4, background } }).png().toBuffer()));
const atlas = await sharp({ create: { width: 64, height: 64, channels: 4, background: '#00000000' } }).composite([
  { input: images[0], left: 0, top: 0 },
  { input: images[1], left: 32, top: 0 },
  { input: images[2], left: 0, top: 32 },
]).png().toBuffer();
await writeFile(path.join(fixtures, 'atlas.png'), atlas);
await writeFile(path.join(fixtures, 'red.png'), images[0]);
await writeFile(path.join(fixtures, 'blue.png'), images[2]);
const input = {
  version: 1, sourceFacing: 'right', offset: [0, -10], initialAnimation: 'idle',
  animations: [
    { name: 'attack', fps: 20, loop: false, source: { assetId: 'fixture:attack:2', candidateIndex: 2, diagnosticOnly: true },
      frames: [[32, 0, 32, 32], [0, 32, 32, 32], [0, 0, 32, 32]].map((region) => ({ path: path.join(fixtures, 'atlas.png'), sha256: hash(atlas), region })),
      frameEvents: { '1': 'swing_sound' } },
    { name: 'idle', fps: 10, loop: true, source: { assetId: 'fixture:idle:1', candidateIndex: 1, diagnosticOnly: true },
      frames: [
        { path: path.join(fixtures, 'blue.png'), sha256: hash(images[2]) },
        { path: path.join(fixtures, 'red.png'), sha256: hash(images[0]), duration: 2 },
      ] },
  ],
};
await writeFile(path.join(fixtures, 'sprite.json'), JSON.stringify(input, null, 2));
console.log(await run(python, ['-X', 'utf8', 'tests/game-engineering/test_staging.py', '-v'], { WORKBENCH_ENGINEERING_FIXTURES: fixtures, WORKBENCH_ENGINEERING_SKILL: skill }));
const stage = `${skill}/scripts/stage_assets.py`;
const spriteOut = path.join(dir, 'sprite');
await run(python, ['-X', 'utf8', stage, 'sprite', path.join(fixtures, 'sprite.json'), '--output', spriteOut, '--resource-root', 'Assets/Hero']);

// Build fresh private replay=None outer 7-file Forge event archive fixtures (shared across JS, Python staging, and Godot 4.7.2)
async function makeRectRgbaPng(width, height, rect, rgba, marker = null) {
  const buf = Buffer.alloc(width * height * 4, 0);
  const [x0, y0, x1, y1] = rect;
  for (let y = y0; y < y1; y++) {
    for (let x = x0; x < x1; x++) {
      const idx = (y * width + x) * 4;
      buf[idx] = rgba[0];
      buf[idx + 1] = rgba[1];
      buf[idx + 2] = rgba[2];
      buf[idx + 3] = rgba[3];
    }
  }
  if (marker) {
    const [mx, my, mrgba] = marker;
    const idx = (my * width + mx) * 4;
    buf[idx] = mrgba[0];
    buf[idx + 1] = mrgba[1];
    buf[idx + 2] = mrgba[2];
    buf[idx + 3] = mrgba[3];
  }
  return await sharp(buf, { raw: { width, height, channels: 4 } }).png().toBuffer();
}

async function encodeRealGifAndSheet(stream, width, height, fps, holdTicks = null, baseHz = null) {
  const sheet = await sharp({
    create: { width: width * stream.length, height, channels: 4, background: '#00000000' },
  })
    .composite(stream.map((inputBuf, i) => ({ input: inputBuf, left: i * width, top: 0 })))
    .png()
    .toBuffer();
  const gifWork = await mkdtemp(path.join(dir, 'gif-build-'));
  const framePaths = [];
  for (let i = 0; i < stream.length; i++) {
    const fp = path.join(gifWork, `f_${String(i + 1).padStart(4, '0')}.png`);
    await writeFile(fp, stream[i]);
    framePaths.push(fp);
  }
  const gifOut = path.join(gifWork, 'preview.gif');
  const script = `
import json, sys
from pathlib import Path
from sprite_pipeline.processing.preview import build_gif
cfg = json.loads(sys.argv[1])
paths = [Path(p) for p in cfg["frames"]]
build_gif(paths, Path(cfg["out"]), fps=cfg["fps"], hold_ticks=cfg["hold_ticks"], base_hz=cfg["base_hz"])
`;
  await run(python, [
    '-X', 'utf8', '-c', script,
    JSON.stringify({ frames: framePaths, out: gifOut, fps, hold_ticks: holdTicks, base_hz: baseHz }),
  ]);
  const gifBytes = await readFile(gifOut);
  return { sheet, gifBytes };
}

async function buildEventOuterArchive({
  filename,
  entryKey,
  format = 'coip-dual-track-v2',
  verdict = 'PASS_DUAL_TRACK',
  baseHz = 24,
  v1Fps = 8,
  holdTicks = [4, 6, 5, 8, 7, 5, 6, 7],
  actorDelta = [8, -4],
}) {
  const isV2 = format === 'coip-dual-track-v2';
  const count = holdTicks.length;
  const totalTicks = holdTicks.reduce((a, b) => a + b, 0);
  const stageFps = isV2 ? baseHz : v1Fps;
  const width = 32;
  const height = 32;
  const actorIdlePng = await makeRectRgbaPng(width, height, [10, 10, 22, 22], [255, 255, 0, 255]);
  const propStartPng = await makeRectRgbaPng(width, height, [2, 2, 30, 30], [0, 255, 255, 255]);
  const propEndPng = await makeRectRgbaPng(width, height, [2, 2, 30, 30], [255, 0, 255, 255]);
  const sweepPng = await makeRectRgbaPng(width, height, [2, 2, 30, 30], [255, 255, 255, 255]);

  const actorFrames = [];
  const propFrames = [];
  const mergedFrames = [];
  for (let i = 0; i < count; i++) {
    // Prop z=0 BLUE (2..30), Actor z=2 RED (10..22), unique pixel marker at (i, 0)
    propFrames.push(await makeRectRgbaPng(width, height, [2, 2, 30, 30], [0, 0, 255, 255], [i, 0, [0, 200, 255, 255]]));
    actorFrames.push(await makeRectRgbaPng(width, height, [10, 10, 22, 22], [255, 0, 0, 255], [i, 1, [255, 200, 0, 255]]));
    mergedFrames.push(verdict === 'PASS_DUAL_TRACK'
      ? await sharp(propFrames[i]).composite([{ input: actorFrames[i] }]).png().toBuffer()
      : await makeRectRgbaPng(width, height, [2, 2, 30, 30], [255, 136, 0, 255], [i, 0, [255, 255, 255, 255]]));
  }

  const inner = new JSZip();
  const roleRefs = {};
  let mergedGifBytes = null;
  for (const { role, stream } of [
    { role: 'actor', stream: actorFrames },
    { role: 'prop', stream: propFrames },
    { role: 'merged', stream: mergedFrames },
  ]) {
    const { sheet, gifBytes } = await encodeRealGifAndSheet(
      stream,
      width,
      height,
      stageFps,
      isV2 ? holdTicks : null,
      isV2 ? baseHz : null,
    );
    if (role === 'merged') mergedGifBytes = gifBytes;
    const frames = [];
    for (let i = 0; i < count; i++) {
      const rel = `frames/${String(i + 1).padStart(4, '0')}.png`;
      inner.file(`${role}/${rel}`, stream[i], { createFolders: false });
      frames.push({ path: rel, sha256: hash(stream[i]) });
    }
    inner.file(`${role}/spritesheet.png`, sheet, { createFolders: false });
    inner.file(`${role}/preview.gif`, gifBytes, { createFolders: false });
    const roleManifest = Buffer.from(JSON.stringify({
      format: isV2 ? 'coip-role-playback-v2' : 'coip-role-playback-v1',
      role,
      width,
      height,
      fps: stageFps,
      ...(isV2 ? {
        clock_version: 1,
        base_hz: baseHz,
        total_ticks: totalTicks,
        hold_ticks: holdTicks,
        frame_durations: [...holdTicks],
      } : {}),
      frames,
      spritesheet: { path: 'spritesheet.png', sha256: hash(sheet) },
      preview: { path: 'preview.gif', sha256: hash(gifBytes) },
    }));
    inner.file(`${role}/manifest.json`, roleManifest, { createFolders: false });
    roleRefs[role] = { path: `${role}/manifest.json`, sha256: hash(roleManifest) };
  }

  const uncertainty = [];
  for (let i = 0; i < count; i++) {
    const rel = `uncertainty/${String(i + 1).padStart(4, '0')}.png`;
    inner.file(rel, sweepPng, { createFolders: false });
    uncertainty.push({ path: rel, sha256: hash(sweepPng) });
  }
  inner.file('prop-terminal.png', propEndPng, { createFolders: false });
  inner.file('sweep.png', sweepPng, { createFolders: false });
  const stageJson = Buffer.from(JSON.stringify({
    size: [width, height],
    fps: stageFps,
    native_size: [width, height],
    native_pixels_per_stage_pixel: [1, 1],
    ground_y_exclusive: 30,
    source_indices: Array.from({ length: count }, (_, i) => i),
    pts_seconds: Array.from({ length: count }, (_, i) => (i * 6) / 24),
    actor_origin_start: [0, 0],
    actor_origin_end: actorDelta,
    actor_delta: actorDelta,
    sweep: { path: 'sweep.png', sha256: hash(sweepPng) },
    ...(isV2 ? {
      clock_version: 1,
      base_hz: baseHz,
      total_ticks: totalTicks,
      hold_ticks: holdTicks,
      frame_durations: [...holdTicks],
    } : {}),
  }));
  inner.file('stage.json', stageJson, { createFolders: false });
  const isPass = verdict === 'PASS_DUAL_TRACK';
  inner.file('manifest.json', Buffer.from(JSON.stringify({
    format,
    verdict,
    applied_to_measured_tracks: false,
    merged_source: isPass ? 'recomposited_dual_tracks' : 'purified_merged_fallback',
    dual_tracks_playable: isPass,
    actor_track_status: isPass ? 'playable' : 'diagnostic_only',
    prop_track_status: isPass ? 'playable' : 'diagnostic_only',
    uncertainty_semantics: 'ownership_audit_only',
    terminal_requires_actor_restore: true,
    ...(isV2 ? {
      clock_version: 1,
      base_hz: baseHz,
      total_ticks: totalTicks,
      hold_ticks: holdTicks,
      frame_durations: [...holdTicks],
    } : {}),
    F_A: roleRefs.actor,
    F_P: roleRefs.prop,
    merged_comparator: roleRefs.merged,
    uncertainty,
    P_S1: { path: 'prop-terminal.png', sha256: hash(propEndPng) },
    S: { path: 'stage.json', sha256: hash(stageJson) },
  })), { createFolders: false });

  const dualZipBytes = await inner.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
  const stageData = JSON.parse(stageJson);
  const measurements = stageData.source_indices.map((index, slot) => ({
    index, pts: stageData.pts_seconds[slot], actor_pixels: 12 * 12 + 1, prop_pixels: 28 * 28 + 1,
    contact: 'unknown', endpoint_iou: null, unresolved: 0, unresolved_ratio: 0,
  }));
  const measBytes = Buffer.from(JSON.stringify({
    applied_to_measured_tracks: false,
    replay: null,
    source: 'synthetic-layer-fixture',
    registration: [0, 0],
    ...(isV2 ? {
      kinematic_reconstruction: fixtureReconstruction(stageData, verdict),
      interaction_quality: { applied_to_measured_tracks: false, source_indices: stageData.source_indices },
    } : {}),
    accounts: { Pre_Calibration: measurements, Post_L1: measurements, after_local_repair: measurements },
    reasons: isPass ? [] : ['synthetic merged-only fixture'],
  }));

  const prefix = `${entryKey}/`;
  const outerFiles = [
    { name: 'dual-track.zip', data: dualZipBytes, role: 'package', mime: 'application/zip' },
    { name: 'preview.gif', data: mergedGifBytes, role: 'preview', mime: 'image/gif' },
    { name: 'measurements.json', data: measBytes, role: 'measurements', mime: 'application/json' },
    { name: 'actor-start.png', data: actorIdlePng, role: 'anchor', mime: 'image/png' },
    { name: 'actor-end.png', data: actorIdlePng, role: 'anchor', mime: 'image/png' },
    { name: 'prop-start.png', data: propStartPng, role: 'anchor', mime: 'image/png' },
    { name: 'prop-end.png', data: propEndPng, role: 'anchor', mime: 'image/png' },
  ];
  const outer = new JSZip();
  for (const file of outerFiles) outer.file(prefix + file.name, file.data, { createFolders: false });
  outer.file('forge-assets.json', Buffer.from(JSON.stringify({
    format: 'forge-asset-archive',
    version: 1,
    packageId: `pkg-${entryKey.replaceAll('/', '-')}`,
    exportedAt: '2026-12-22T00:00:00Z',
    entries: [{
      key: entryKey,
      kind: 'event',
      title: entryKey,
      files: outerFiles.map((file) => ({
        path: prefix + file.name,
        role: file.role,
        bytes: file.data.length,
        mime: file.mime,
        sha256: hash(file.data),
      })),
    }],
  })), { createFolders: false });
  const outerBytes = await outer.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
  const archivePath = path.join(fixtures, filename);
  await writeFile(archivePath, outerBytes);
  return { archivePath, outerBytes };
}

const passV2 = await buildEventOuterArchive({
  filename: 'pass-event-v2.zip',
  entryKey: 'event/pass-v2-12345678',
  format: 'coip-dual-track-v2',
  verdict: 'PASS_DUAL_TRACK',
  baseHz: 24,
  holdTicks: [4, 6, 5, 8, 7, 5, 6, 7],
  actorDelta: [8, -4],
});
const fallbackV2 = await buildEventOuterArchive({
  filename: 'fallback-event-v2.zip',
  entryKey: 'event/fallback-v2-12345678',
  format: 'coip-dual-track-v2',
  verdict: 'FALLBACK_MERGED',
  baseHz: 24,
  holdTicks: [4, 6, 5, 8, 7, 5, 6, 7],
  actorDelta: [6, 0],
});
const passV1 = await buildEventOuterArchive({
  filename: 'pass-event-v1.zip',
  entryKey: 'event/pass-v1-12345678',
  format: 'coip-dual-track-v1',
  verdict: 'PASS_DUAL_TRACK',
  v1Fps: 8,
  holdTicks: [1, 1, 1, 1, 1, 1, 1, 1],
  actorDelta: [4, 0],
});
const passV1_7_5 = await buildEventOuterArchive({
  filename: 'pass-event-v1-7_5fps.zip',
  entryKey: 'event/pass-v1-75-12345678',
  format: 'coip-dual-track-v1',
  verdict: 'PASS_DUAL_TRACK',
  v1Fps: 7.5,
  holdTicks: [1, 1, 1, 1, 1, 1, 1, 1],
  actorDelta: [4, 0],
});
const passV1_0_5 = await buildEventOuterArchive({
  filename: 'pass-event-v1-0_5fps.zip',
  entryKey: 'event/pass-v1-05-12345678',
  format: 'coip-dual-track-v1',
  verdict: 'PASS_DUAL_TRACK',
  v1Fps: 0.5,
  holdTicks: [1, 1, 1, 1, 1, 1, 1, 1],
  actorDelta: [4, 0],
});

// CR-M8 + CR-H1: Fresh replay=None real-SAM shared-archive end-to-end generation with measured offline accounting
const requireGodot = process.env.REQUIRE_GODOT_47 === '1' || process.env.REQUIRE_GODOT_47 === 'true';
const requireSam = process.env.REQUIRE_LOCAL_SAM === '1' || process.env.REQUIRE_LOCAL_SAM === 'true' || requireGodot || Boolean(process.env.GODOT_47_BIN);
const samRuntime = path.join(root, 'work/visual-structure-runtime');
const samPython = path.join(samRuntime, 'venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const samWeights = path.join(samRuntime, 'checkpoints/sam2.1_hiera_tiny.pt');
const hasLocalSam = await Promise.all([access(samPython), access(samWeights)]).then(() => true, () => false);
if (!hasLocalSam && requireSam) {
  throw new Error('Local VisualStructure SAM runtime/checkpoint is required but unavailable. Refusing to silently skip real-SAM validation.');
}
const samE2eDir = path.join(dir, 'sam-e2e');
await mkdir(samE2eDir, { recursive: true });
const samE2eArchivePath = path.join(fixtures, 'sam-e2e-event.zip');
let samE2eReceipt = null;
let samE2eBytes = null;
if (hasLocalSam) {
  const output = await run(python, ['-X', 'utf8', 'tests/game-engineering/fresh_event.py', samE2eDir]);
  samE2eReceipt = JSON.parse(output.trim().split('\n').at(-1));
  assert.equal(samE2eReceipt.sam_receipt_verified, true);
  const { result } = samE2eReceipt;
  const packed = await packAssetArchive([result.assetId], async (id) => ({
    asset: { ...result, id, title: 'SAM event', kind: 'event', revision: result.sha256, origin: 'sprite-pipeline' },
    source: { origin: 'sprite-pipeline' },
    readBytes: (file) => readFile(path.join(samE2eDir, file.name)),
  }));
  samE2eBytes = packed.bytes;
  assert.equal(packed.fileCount, 7);
  await writeFile(samE2eArchivePath, samE2eBytes);
  assert.deepEqual(resolveEventClock(result.stage, result.format).holdTicks, samE2eReceipt.hold_ticks);
  console.log('PASS fresh publish(replay=None), verified SAM measurements and production Forge export');
} else {
  const output = await run(python, ['-X', 'utf8', 'tests/game-engineering/fresh_event.py', '--video-only', samE2eDir]);
  samE2eReceipt = JSON.parse(output.trim().split('\n').at(-1));
  assert.equal(samE2eReceipt.video_only, true);
  console.log('SKIP fresh publish(replay=None) real-SAM e2e: local VisualStructure runtime/checkpoint unavailable (set REQUIRE_LOCAL_SAM=1 to require it).');
}

// Cross-consumer check: same outer 7-file archives validate in JS inspectAssetPackage (incl. real-SAM archive & fractional v1)
const jsInspectRoot = path.join(dir, 'js-inspect');
await mkdir(jsInspectRoot, { recursive: true });
const jsManifest = { workspace: { importedAssetDirectory: 'work/imported-assets', packageImportDirectory: 'work/asset-package-imports' } };
const jsPassV2 = await inspectAssetPackage(jsInspectRoot, jsManifest, { bytes: passV2.outerBytes, filename: 'pass-event-v2.zip' });
assert.equal(jsPassV2.candidates[0]?.status, 'material');
assert.equal(jsPassV2.candidates[0]?.metadata.format, 'coip-dual-track-v2');
assert.deepEqual(jsPassV2.candidates[0]?.metadata.hold_ticks, [4, 6, 5, 8, 7, 5, 6, 7]);
const jsFallbackV2 = await inspectAssetPackage(jsInspectRoot, jsManifest, { bytes: fallbackV2.outerBytes, filename: 'fallback-event-v2.zip' });
assert.equal(jsFallbackV2.candidates[0]?.status, 'material');
assert.equal(jsFallbackV2.candidates[0]?.metadata.verdict, 'FALLBACK_MERGED');
const jsPassV1 = await inspectAssetPackage(jsInspectRoot, jsManifest, { bytes: passV1.outerBytes, filename: 'pass-event-v1.zip' });
assert.equal(jsPassV1.candidates[0]?.status, 'material');
const jsPassV1_7_5 = await inspectAssetPackage(jsInspectRoot, jsManifest, { bytes: passV1_7_5.outerBytes, filename: 'pass-event-v1-7_5fps.zip' });
assert.equal(jsPassV1_7_5.candidates[0]?.status, 'material');
const jsPassV1_0_5 = await inspectAssetPackage(jsInspectRoot, jsManifest, { bytes: passV1_0_5.outerBytes, filename: 'pass-event-v1-0_5fps.zip' });
assert.equal(jsPassV1_0_5.candidates[0]?.status, 'material');
if (hasLocalSam) {
  const jsSamE2e = await inspectAssetPackage(jsInspectRoot, jsManifest, { bytes: samE2eBytes, filename: 'sam-e2e-event.zip' });
  assert.equal(jsSamE2e.candidates[0]?.status, 'material');
  assert.equal(jsSamE2e.candidates[0]?.metadata.format, 'coip-dual-track-v2');
  assert.deepEqual(jsSamE2e.candidates[0]?.metadata.hold_ticks, samE2eReceipt.hold_ticks);
}

// Re-open the exact bytes passed to JS and staging, including each measurement record.
await run(python, ['-X', 'utf8', 'tests/game-engineering/fresh_event.py', '--verify',
  passV2.archivePath, fallbackV2.archivePath, ...(hasLocalSam ? [samE2eArchivePath] : [])]);

// Stage the exact same outer 7-file archives via stage_assets.py event
const passEventOut = path.join(dir, 'event-pass-v2');
const fallbackEventOut = path.join(dir, 'event-fallback-v2');
const passV1EventOut = path.join(dir, 'event-pass-v1');
const passV1_7_5EventOut = path.join(dir, 'event-pass-v1-75');
const passV1_0_5EventOut = path.join(dir, 'event-pass-v1-05');
const samE2eEventOut = path.join(dir, 'event-sam-e2e');
await run(python, ['-X', 'utf8', stage, 'event', passV2.archivePath, '--output', passEventOut, '--resource-root', 'Assets/PassEvent']);
await run(python, ['-X', 'utf8', stage, 'event', fallbackV2.archivePath, '--output', fallbackEventOut, '--resource-root', 'Assets/FallbackEvent']);
await run(python, ['-X', 'utf8', stage, 'event', passV1.archivePath, '--output', passV1EventOut, '--resource-root', 'Assets/PassEventV1']);
await run(python, ['-X', 'utf8', stage, 'event', passV1_7_5.archivePath, '--output', passV1_7_5EventOut, '--resource-root', 'Assets/PassEventV1_7_5']);
await run(python, ['-X', 'utf8', stage, 'event', passV1_0_5.archivePath, '--output', passV1_0_5EventOut, '--resource-root', 'Assets/PassEventV1_0_5']);
if (hasLocalSam) {
  await run(python, ['-X', 'utf8', stage, 'event', samE2eArchivePath, '--output', samE2eEventOut, '--resource-root', 'Assets/SamE2EEvent']);
}
console.log('PASS outer 7-file event archives validated across Python inspect_delivery, JS inspectAssetPackage, and Python stage_assets.py event');
const report = {
  staging: 'passed',
  eventStaging: 'passed',
  discovery: 'passed',
  engine: 'not-run',
  eventEngine: 'not-run',
  engineRequired: requireGodot,
  directory: path.relative(root, dir),
  fixturesOnly: !hasLocalSam,
  realSamSharedArchiveVerified: hasLocalSam,
  replay: null,
  offlineIsolation: {
    envStrategy: 'strict-allowlist',
    forgeCoipOffline: '1',
    gradioAnalyticsEnabled: 'False',
    hfHubDisableTelemetry: '1',
    isolatedHome: true,
    isolatedSpritePipelineHome: true,
    credentialImportDisabled: true,
    ...transportAccounting(await readFile(transportLog, 'utf8'), { requireWorkerGuard: hasLocalSam }),
    measuredSamTrackingCalls: samE2eReceipt.sam_tracking_calls,
    samReceiptVerified: samE2eReceipt.sam_receipt_verified,
  },
};
const godot = process.env.GODOT_47_BIN;
if (godot) {
  const godotEnv = {};
  if (process.platform === 'darwin') {
    // Keep editor state in the fixture and use the system PEM without login Keychain access.
    await access('/etc/ssl/cert.pem', fsConstants.R_OK);
    godotEnv.HOME = path.join(dir, 'godot-home');
    const settings = path.join(godotEnv.HOME, 'Library', 'Application Support', 'Godot');
    await mkdir(settings, { recursive: true });
    await writeFile(path.join(settings, 'editor_settings-4.7.tres'), '[gd_resource type="EditorSettings" format=3]\n\n[resource]\nnetwork/tls/editor_tls_certificates = "/etc/ssl/cert.pem"\n');
  }
  const version = (await run(godot, ['--version'], godotEnv)).trim();
  checkGodotVersion(version, requireGodot);
  const project = path.join(dir, 'project');
  await mkdir(project);
  await cp(path.join(spriteOut, 'Assets'), path.join(project, 'Assets'), { recursive: true });
  await cp(path.join(passEventOut, 'Assets'), path.join(project, 'Assets'), { recursive: true });
  await cp(path.join(fallbackEventOut, 'Assets'), path.join(project, 'Assets'), { recursive: true });
  await cp(path.join(passV1EventOut, 'Assets'), path.join(project, 'Assets'), { recursive: true });
  await cp(path.join(passV1_7_5EventOut, 'Assets'), path.join(project, 'Assets'), { recursive: true });
  await cp(path.join(passV1_0_5EventOut, 'Assets'), path.join(project, 'Assets'), { recursive: true });
  await cp(path.join(samE2eEventOut, 'Assets'), path.join(project, 'Assets'), { recursive: true });
  await cp(`${skill}/assets/sprite_frames_merge.gd`, path.join(project, 'sprite_frames_merge.gd'));
  await cp('tests/game-engineering/probe.gd', path.join(project, 'probe.gd'));
  await cp('tests/game-engineering/probe_coip_event.gd', path.join(project, 'probe_coip_event.gd'));
  await writeFile(path.join(project, 'project.godot'), '[application]\nconfig/name="Forge engineering acceptance fixture"\nconfig/features=PackedStringArray("4.7", "GL Compatibility")\n[rendering]\nrenderer/rendering_method="gl_compatibility"\n');
  if (process.platform === 'darwin') {
    await writeFile(path.join(project, 'override.cfg'), '[network]\ntls/certificate_bundle_override="/etc/ssl/cert.pem"\n');
  }
  const imported = await run(godot, ['--headless', '--path', project, '--editor', '--import'], godotEnv);
  await writeFile(path.join(dir, 'godot-import.log'), imported);
  assert.doesNotMatch(imported, /SCRIPT ERROR|Parse Error|ERROR:/);
  const played = await run(godot, ['--headless', '--path', project, '--script', 'res://probe.gd'], godotEnv);
  await writeFile(path.join(dir, 'godot-runtime.log'), played);
  assert.doesNotMatch(played, /SCRIPT ERROR|Parse Error|ERROR:/);
  assert.match(played, /ENGINEERING_ENGINE_OK/);
  const clockProbe = await run(godot, ['--headless', '--path', project, '--script', 'res://probe_coip_event.gd', '--', '--clock-only'], godotEnv);
  assert.doesNotMatch(clockProbe, /SCRIPT ERROR|Parse Error|ERROR:/);
  assert.match(clockProbe, /COIP_EVENT_CLOCK_OK/);
  console.log(clockProbe, report.offlineIsolation);
  // Run COIP event probe with real OpenGL3 rendering driver for actual SubViewport framebuffer 3-layer pixel overlap readback.
  const eventPlayed = await run(
    godot,
    ['--path', project, '--script', 'res://probe_coip_event.gd', '--audio-driver', 'Dummy', '--rendering-driver', 'opengl3', '--windowed', '--resolution', '64x64', '--position', '-2000,-2000'],
    godotEnv,
  );
  await writeFile(path.join(dir, 'godot-event-runtime.log'), eventPlayed);
  assert.doesNotMatch(eventPlayed, /SCRIPT ERROR|Parse Error|ERROR:/);
  assert.match(eventPlayed, /COIP_EVENT_ENGINE_OK/);
  report.engine = 'passed';
  report.eventEngine = 'passed';
  report.spriteProbeMarker = 'ENGINEERING_ENGINE_OK';
  report.eventProbeMarker = 'COIP_EVENT_ENGINE_OK';
  report.godotVersion = version;
  console.log(played);
  console.log(eventPlayed);
} else if (requireGodot) {
  throw new Error('REQUIRE_GODOT_47 is set, but GODOT_47_BIN is unset. Refusing to silently skip Godot 4.7 validation.');
} else {
  console.log('SKIP Godot runtime: set GODOT_47_BIN to a Godot 4.7.x executable. Staging success is not engine validation.');
}
Object.assign(report.offlineIsolation, transportAccounting(await readFile(transportLog, 'utf8'), { requireWorkerGuard: hasLocalSam }));
console.log(report.offlineIsolation);
await writeFile(path.join(dir, 'report.json'), JSON.stringify(report, null, 2));
console.log(`Engineering acceptance: ${path.join(report.directory, 'report.json')}`);

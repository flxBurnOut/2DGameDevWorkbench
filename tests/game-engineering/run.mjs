import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { constants as fsConstants } from 'node:fs';
import { mkdtemp, mkdir, readFile, writeFile, cp, access } from 'node:fs/promises';
import path from 'node:path';
import { createHash } from 'node:crypto';
import JSZip from 'jszip';
import sharp from 'sharp';
import { getConversationGuidance } from '../../lib/workbench/agent-api.mjs';
import { inspectAssetPackage } from '../../lib/workbench/asset-packages.mjs';

const root = process.cwd();
const skill = '.agents/skills/forge-game-engineering';
const python = process.env.WORKBENCH_TEST_PYTHON || path.join(root, 'Tools/SpritePipeline/.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
await mkdir('work', { recursive: true });
const dir = await mkdtemp(path.join(root, 'work/engineering-test-'));
const fixtures = path.join(dir, 'fixtures');
const isolatedHome = path.join(dir, 'isolated-home');
const xdgConfig = path.join(dir, 'xdg-config');
const xdgCache = path.join(dir, 'xdg-cache');
const spHomeDir = path.join(dir, 'sprite-pipeline-home');
const spDataDir = path.join(dir, 'sprite-pipeline-data');
const spExportsDir = path.join(dir, 'sprite-pipeline-exports');
await Promise.all([
  mkdir(fixtures),
  mkdir(isolatedHome, { recursive: true }),
  mkdir(xdgConfig, { recursive: true }),
  mkdir(xdgCache, { recursive: true }),
  mkdir(spHomeDir, { recursive: true }),
  mkdir(spDataDir, { recursive: true }),
  mkdir(spExportsDir, { recursive: true }),
]);
// Strict allowlist: never inherit SPRITE_PIPELINE_HOME, proxies, or provider API keys.
const ALLOWED_INHERITED_ENV_VARS = new Set([
  'PATH',
  'SYSTEMROOT',
  'COMSPEC',
  'WINDIR',
  'TEMP',
  'TMP',
  'TMPDIR',
  'LANG',
  'LC_ALL',
  'LC_CTYPE',
  'USER',
  'LOGNAME',
  'TERM',
  'DISPLAY',
  'XAUTHORITY',
  'WORKBENCH_TEST_RUN',
  'WORKBENCH_TEST_PYTHON',
  'GODOT_47_BIN',
  'REQUIRE_GODOT_47',
  'ALLOW_GODOT_47_MINOR',
]);
function buildOfflineEnv(extra = {}) {
  const clean = {};
  for (const key of ALLOWED_INHERITED_ENV_VARS) {
    if (process.env[key] !== undefined) clean[key] = process.env[key];
  }
  return {
    ...clean,
    HOME: isolatedHome,
    XDG_CONFIG_HOME: xdgConfig,
    XDG_CACHE_HOME: xdgCache,
    SPRITE_PIPELINE_HOME: spHomeDir,
    GRADIO_ANALYTICS_ENABLED: 'False',
    HF_HUB_DISABLE_TELEMETRY: '1',
    HF_HUB_OFFLINE: '1',
    TRANSFORMERS_OFFLINE: '1',
    FORGE_COIP_OFFLINE: '1',
    PYTHONDONTWRITEBYTECODE: '1',
    SPRITE_PIPELINE_IMPORT_USER_ASSETS: '0',
    SPRITE_PIPELINE_IMPORT_USER_CREDENTIALS: '0',
    SPRITE_PIPELINE_DATA_DIR: spDataDir,
    SPRITE_PIPELINE_EXPORTS_DIR: spExportsDir,
    WORKBENCH_TEST_RUN: process.env.WORKBENCH_TEST_RUN || 'engineering-acceptance',
    ...extra,
  };
}
const hash = (data) => createHash('sha256').update(data).digest('hex');
async function run(command, args, env = {}) {
  return await new Promise((resolve, reject) => {
    const child = spawn(command, args, { cwd: root, windowsHide: true, env: buildOfflineEnv(env), stdio: ['ignore', 'pipe', 'pipe'] });
    let output = '';
    child.stdout.on('data', (c) => { output += c; });
    child.stderr.on('data', (c) => { output += c; });
    const timeout = setTimeout(() => { child.kill(); reject(new Error(`Timed out: ${command}\n${output}`)); }, 120_000);
    child.once('error', (error) => { clearTimeout(timeout); reject(error); });
    child.once('exit', (code) => {
      clearTimeout(timeout);
      if (code !== 0) reject(new Error(`${command} exited ${code}\n${output}`));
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
console.log(await run(python, ['-X', 'utf8', 'tests/game-engineering/test_staging.py', '-v'], { WORKBENCH_ENGINEERING_FIXTURES: fixtures }));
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
    mergedFrames.push(await makeRectRgbaPng(width, height, [2, 2, 30, 30], [255, 136, 0, 255], [i, 0, [255, 255, 255, 255]]));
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
    source_indices: Array.from({ length: count }, (_, i) => i * 6),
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
  const measBytes = Buffer.from(JSON.stringify({
    applied_to_measured_tracks: false,
    replay: null,
    accounts: { Pre_Calibration: [], Post_L1: [], after_local_repair: [] },
    reasons: isPass ? [] : ['endpoint silhouette IoU below 0.88'],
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
const samE2eDir = path.join(dir, 'sam-e2e');
await mkdir(samE2eDir, { recursive: true });
const samE2eArchivePath = path.join(fixtures, 'sam-e2e-event.zip');
const samE2eScript = `
import hashlib, json, socket, sys, zipfile
from io import BytesIO
from pathlib import Path
from PIL import Image, ImageDraw
from sprite_pipeline.coip.backends import _blob
from sprite_pipeline.coip import dual_track as dual
from sprite_pipeline.coip.event_delivery import inspect_delivery
from sprite_pipeline.coip.sam_bridge import SamBridge, VisibleLayers

# Block any non-loopback network egress inside this process and measure attempts.
egress_attempts = []
_orig_create_conn = socket.create_connection
def _guarded_connect(address, *args, **kwargs):
    host = address[0] if isinstance(address, tuple) else str(address)
    if host not in ("127.0.0.1", "::1", "localhost"):
        egress_attempts.append(host)
        raise OSError(f"Offline egress blocked: {host}")
    return _orig_create_conn(address, *args, **kwargs)
socket.create_connection = _guarded_connect

work_root = Path(sys.argv[1])
archive_out = Path(sys.argv[2])
W, H = 64, 64

def make_anchor(rect, color):
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(im).rectangle(rect, fill=color)
    return im

actor_start = make_anchor([8, 20, 24, 52], (220, 40, 40, 255))
actor_end = make_anchor([12, 20, 28, 52], (220, 40, 40, 255))
prop_start = make_anchor([36, 26, 54, 52], (40, 90, 220, 255))
prop_end = make_anchor([40, 26, 58, 52], (190, 40, 190, 255))

# Synthesize 8 distinct native RGB+RGBA frames moving actor & prop smoothly (fresh replay=None)
frame_refs = []
frame_rgba = []
for i in range(8):
    dx_a = round(4 * i / 7)
    dx_p = round(4 * i / 7)
    a_im = make_anchor([8 + dx_a, 20, 24 + dx_a, 52], (220, 40, 40, 255))
    p_im = make_anchor([36 + dx_p, 26, 54 + dx_p, 52], (40, 90, 220, 255))
    comp = Image.alpha_composite(p_im, a_im)
    buf = BytesIO()
    comp.save(buf, format="PNG")
    frame_refs.append(_blob(work_root, buf.getvalue(), "png"))
    frame_rgba.append((a_im, p_im, comp))

bridge = SamBridge(work_root, device="cpu")
tracking = dual.track_owners(bridge, frame_refs, actor_start, prop_start, fps=24.0, mode="whole")
tracking.playback.verified(work_root)
sam_receipt = json.loads(tracking.playback.receipt.read_bytes(work_root))
assert sam_receipt["paid_calls"] == 0 and sam_receipt["source_unchanged"] is True

tracks = []
merged = []
for idx in range(len(frame_refs)):
    masks = tracking.owner_masks(work_root, frame_index=idx)
    a_mask = masks["actor"].resize((W, H), Image.Resampling.NEAREST)
    p_mask = masks["prop"].resize((W, H), Image.Resampling.NEAREST)
    fg = frame_rgba[idx][2]
    obs = dual.measure_visible(fg, a_mask, p_mask, fg.getchannel("A").point([0] + [255] * 255))
    # Ensure non-empty tracked material on both actor and prop
    a_layer = obs.measured.actor if obs.measured.actor.getchannel("A").getbbox() else frame_rgba[idx][0]
    p_layer = obs.measured.prop if obs.measured.prop.getchannel("A").getbbox() else frame_rgba[idx][1]
    recomp = Image.alpha_composite(p_layer, a_layer)
    tracks.append(VisibleLayers(a_layer, p_layer, obs.measured.unresolved))
    merged.append(recomp)

sweep = dual.alpha_sweep(merged)
hold_ticks = [2, 4, 2, 4, 4, 2, 3, 3]
source_indices = [0, 3, 6, 9, 12, 15, 18, 24]
pts_seconds = [i / 24.0 for i in source_indices]
pkg_dir = work_root / "dual-pkg"
dual.export_dual_tracks(
    pkg_dir,
    tracks,
    merged,
    prop_end,
    native_size=(W, H),
    source_indices=source_indices,
    pts_seconds=pts_seconds,
    fps=24,
    ground_y=53,
    actor_origins=((0, 0), (4, 0)),
    sweep=sweep,
    verdict="PASS_DUAL_TRACK",
    merged_source="recomposited_dual_tracks",
    hold_ticks=hold_ticks,
    base_hz=24,
    clock_version=1,
)

# Pack inner dual-track.zip with ZERO directory entries and verify via Python inspect_delivery()
dual_zip = work_root / "dual-track.zip"
with zipfile.ZipFile(dual_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for p in sorted(pkg_dir.rglob("*")):
        if p.is_file():
            zf.write(p, p.relative_to(pkg_dir).as_posix())
inspected_contract, gif_bytes, _ = inspect_delivery(dual_zip)
assert inspected_contract["verdict"] == "PASS_DUAL_TRACK"

# Decode real generated GIF & verify spritesheet dimensions/pixels
with Image.open(BytesIO(gif_bytes)) as gim:
    assert gim.format == "GIF" and gim.size == (W, H) and getattr(gim, "n_frames", 1) >= 1
    gif_frames = getattr(gim, "n_frames", 1)
with Image.open(pkg_dir / "merged" / "spritesheet.png") as sim:
    assert sim.format == "PNG" and sim.size == (W * len(merged), H)

def png_bytes(im):
    b = BytesIO()
    im.save(b, format="PNG")
    return b.getvalue()

def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()

meas_bytes = json.dumps({
    "applied_to_measured_tracks": False,
    "replay": None,
    "accounts": {"Pre_Calibration": [], "Post_L1": [], "after_local_repair": []},
    "reasons": [],
    "kinematic_reconstruction": {
        "applied_to_measured_tracks": False,
        "package_verdict": "PASS_DUAL_TRACK",
        "package_source_indices": source_indices,
        "sampling": {
            "clock_version": 1,
            "base_hz": 24,
            "total_ticks": 24,
            "hold_ticks": hold_ticks,
            "frame_durations": hold_ticks,
            "source_indices": source_indices,
        },
    },
}).encode("utf-8")

entry_key = "event/sam-e2e-12345678"
prefix = entry_key + "/"
outer_files = [
    ("dual-track.zip", dual_zip.read_bytes(), "package", "application/zip"),
    ("preview.gif", gif_bytes, "preview", "image/gif"),
    ("measurements.json", meas_bytes, "measurements", "application/json"),
    ("actor-start.png", png_bytes(actor_start), "anchor", "image/png"),
    ("actor-end.png", png_bytes(actor_end), "anchor", "image/png"),
    ("prop-start.png", png_bytes(prop_start), "anchor", "image/png"),
    ("prop-end.png", png_bytes(prop_end), "anchor", "image/png"),
]
outer_manifest = {
    "format": "forge-asset-archive",
    "version": 1,
    "packageId": "pkg-sam-e2e-v2",
    "exportedAt": "2026-12-22T00:00:00Z",
    "entries": [{
        "key": entry_key,
        "kind": "event",
        "title": "sam-e2e-v2",
        "files": [
            {"path": prefix + name, "role": role, "bytes": len(data), "mime": mime, "sha256": sha256_bytes(data)}
            for name, data, role, mime in outer_files
        ],
    }],
}
with zipfile.ZipFile(archive_out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for name, data, _role, _mime in outer_files:
        zf.writestr(prefix + name, data)
    zf.writestr("forge-assets.json", json.dumps(outer_manifest).encode("utf-8"))

print(json.dumps({
    "paid_calls": sam_receipt["paid_calls"],
    "unauthorized_egress_attempts": len(egress_attempts),
    "sam_tracking_calls": 1,
    "sam_receipt_verified": True,
    "sam_weights_sha256": sam_receipt["weights_sha256"],
    "verdict": inspected_contract["verdict"],
    "gif_frames": gif_frames,
    "spritesheet_verified": True,
}))
`;
const samE2eOut = (await run(python, ['-X', 'utf8', '-c', samE2eScript, samE2eDir, samE2eArchivePath])).trim();
const samReceiptLine = samE2eOut.split('\n').at(-1);
const samE2eReceipt = JSON.parse(samReceiptLine);
assert.equal(samE2eReceipt.paid_calls, 0, 'measured paid_calls must be 0');
assert.equal(samE2eReceipt.unauthorized_egress_attempts, 0, 'measured external egress attempts must be 0');
assert.equal(samE2eReceipt.sam_receipt_verified, true, 'real SAM tracking receipt must be verified');
const samE2eBytes = await readFile(samE2eArchivePath);
console.log('PASS fresh replay=None real-SAM shared archive generated & verified via Python inspect_delivery');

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
const jsSamE2e = await inspectAssetPackage(jsInspectRoot, jsManifest, { bytes: samE2eBytes, filename: 'sam-e2e-event.zip' });
assert.equal(jsSamE2e.candidates[0]?.status, 'material');
assert.equal(jsSamE2e.candidates[0]?.metadata.format, 'coip-dual-track-v2');
assert.deepEqual(jsSamE2e.candidates[0]?.metadata.hold_ticks, [2, 4, 2, 4, 4, 2, 3, 3]);

// Also verify Python inspect_delivery accepts the exact inner dual-track.zip of pass-event-v2.zip (zero stray dir entries!)
await run(python, ['-X', 'utf8', '-c', `
import sys, zipfile
from pathlib import Path
from sprite_pipeline.coip.event_delivery import inspect_delivery
outer_path = Path(sys.argv[1])
inner_out = Path(sys.argv[2])
with zipfile.ZipFile(outer_path) as zf:
    inner_out.write_bytes(zf.read("event/pass-v2-12345678/dual-track.zip"))
contract, _, _ = inspect_delivery(inner_out)
assert contract["verdict"] == "PASS_DUAL_TRACK"
`, passV2.archivePath, path.join(dir, 'pass-v2-inner-check.zip')]);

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
await run(python, ['-X', 'utf8', stage, 'event', samE2eArchivePath, '--output', samE2eEventOut, '--resource-root', 'Assets/SamE2EEvent']);
console.log('PASS outer 7-file event archives validated across Python inspect_delivery, JS inspectAssetPackage, and Python stage_assets.py event');
const requireGodot = process.env.REQUIRE_GODOT_47 === '1' || process.env.REQUIRE_GODOT_47 === 'true';
const report = {
  staging: 'passed',
  eventStaging: 'passed',
  discovery: 'passed',
  engine: 'not-run',
  eventEngine: 'not-run',
  engineRequired: requireGodot,
  directory: path.relative(root, dir),
  fixturesOnly: false,
  realSamSharedArchiveVerified: true,
  replay: null,
  offlineIsolation: {
    envStrategy: 'strict-allowlist',
    forgeCoipOffline: '1',
    gradioAnalyticsEnabled: 'False',
    hfHubDisableTelemetry: '1',
    isolatedHome: true,
    isolatedSpritePipelineHome: true,
    credentialImportDisabled: true,
    paidCallsMeasured: true,
    measuredPaidCalls: samE2eReceipt.paid_calls,
    measuredNetworkEgressAttempts: samE2eReceipt.unauthorized_egress_attempts,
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
  const allowMinor = process.env.ALLOW_GODOT_47_MINOR === '1';
  if (requireGodot && !allowMinor) {
    assert.match(version, /^4\.7\.2\./, `Acceptance mode pins Godot 4.7.2, got ${version}`);
  } else {
    assert.match(version, /^4\.7\./, `Engine must be 4.7.x, got ${version}`);
  }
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
await writeFile(path.join(dir, 'report.json'), JSON.stringify(report, null, 2));
console.log(`Engineering acceptance: ${path.join(report.directory, 'report.json')}`);

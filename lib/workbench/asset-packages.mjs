import { lstat, mkdir, readFile, writeFile, rename, rm, copyFile, readdir, stat } from 'node:fs/promises';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import { setTimeout as delay } from 'node:timers/promises';
import sharp from 'sharp';
import { normalizeProject } from '../../features/interactable-editor/contract.mjs';
import { requireAssetKind } from './asset-type-registry.mjs';
import { ASSET_PACKAGE_LIMITS as limits, assetArchiveManifestSchema, packageCommitSchema } from './asset-package-contract.mjs';
import { safeAssetPackagePath, readBoundedAssetZip } from './asset-packages-zip.mjs';
import { assetPackageDirectories, assetPackageHash as hash, readPackageJson, confinedPackageFile, listImportedAssets, resolveImportedAssetFile, withAssetPackageCommitLock, readAssetPackageCommit } from './asset-packages-store.mjs';

export { readAssetPackageCommit } from './asset-packages-store.mjs';

async function publishPackageBatch(transaction, final) {
  for (let attempt = 0; ; attempt++) {
    try { await rename(transaction, final); return; }
    catch (error) {
      if (process.platform !== 'win32' || !['EPERM', 'EACCES', 'EBUSY'].includes(error.code) || attempt === 7) throw error;
      // File scanners can temporarily hold a freshly staged directory open.
      // Retry only the same atomic publication and never replace a collision.
      const destination = await lstat(final).catch(error => { if (error.code !== 'ENOENT') throw error; });
      if (destination) throw error;
      await delay(10 * (attempt + 1));
    }
  }
}
const decoder = new TextDecoder('utf-8', { fatal: true });
const json = (bytes, reviver) => {
  if (!bytes || bytes.length > limits.jsonBytes) throw new Error('清单缺失或超过读取上限。');
  return JSON.parse(decoder.decode(bytes), reviver);
};
const mime = name => /\.png$/i.test(name) ? 'image/png' : /\.jpe?g$/i.test(name) ? 'image/jpeg' : /\.webp$/i.test(name) ? 'image/webp' : /\.gif$/i.test(name) ? 'image/gif' : /\.psd$/i.test(name) ? 'image/vnd.adobe.photoshop' : /\.json$/i.test(name) ? 'application/json' : /\.zip$/i.test(name) ? 'application/zip' : /\.wav$/i.test(name) ? 'audio/wav' : /\.ogg$/i.test(name) ? 'audio/ogg' : /\.mp3$/i.test(name) ? 'audio/mpeg' : 'application/octet-stream';
const naturalSort = (a, b) => a.localeCompare(b, 'en', { numeric: true });
const localArchivePath = name => name.replace(/^(?:character|prop|animation|interactable|event)\/[^/]+\//, '');
const basename = name => path.posix.basename(name).replace(/[^\p{L}\p{N}._ -]/gu, '_').replace(/[. ]+$/, '').slice(0, 150) || '素材包.zip';
const stable = value => JSON.stringify(value, (_, item) => item && typeof item === 'object' && !Array.isArray(item) ? Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]])) : item);
const role = name => /(^|\/)frames\/[^/]+\.png$/i.test(name) || /(^|\/)frame[_-]\d+\.png$/i.test(name) ? 'frame' : /(?:godot|sprite-frames).*\.zip$/i.test(name) ? 'godot' : /(?:source|state).*\.zip$/i.test(name) || /interactable-project\.json$/i.test(name) ? 'source' : /sprite-sheet\.png$/i.test(name) ? 'sheet' : /preview\.(png|gif)$/i.test(name) ? 'preview' : /\.(png|jpe?g|webp|gif)$/i.test(name) ? 'image' : 'attachment';
function fileRecord(name, data, fileRole = role(name), sourceMime = mime(name)) {
  safeAssetPackagePath(name);
  return { path: name, role: fileRole, bytes: data.length, mime: sourceMime, sha256: hash(data), data };
}
function candidate(kind, label, files, options = {}) {
  return { kind, label: String(label || '导入素材').slice(0, 1000), status: 'material', recoverable: [], warnings: [], missing: [], requiredParameters: [], metadata: {}, payload: {}, files, ...options };
}
async function imageInfo(bytes) {
  const info = await sharp(bytes, { limitInputPixels: 100_000_000, animated: false }).metadata();
  if (!info.width || !info.height || !['png', 'jpeg', 'webp', 'gif'].includes(info.format)) throw new Error('媒体不是可识别的图片。');
  return { width: info.width, height: info.height };
}
function dataBytes(source, expectedMime) {
  const match = /^data:([^;,]+);base64,([A-Za-z0-9+/]*={0,2})$/.exec(source);
  if (!match || match[1] !== expectedMime || match[2].length % 4) throw new Error('内嵌媒体编码或 MIME 无效。');
  const data = Buffer.from(match[2], 'base64');
  if (!data.length || data.length > 64 * 1024 * 1024 || data.toString('base64') !== match[2]) throw new Error('内嵌媒体缺失或超过 64 MB。');
  return data;
}
async function validateProject(input, archive) {
  const project = normalizeProject(input);
  let total = 0;
  for (const asset of project.assets) {
    let data;
    if (asset.source.startsWith('data:')) data = dataBytes(asset.source, asset.mime);
    else {
      safeAssetPackagePath(asset.source);
      data = archive?.get(asset.source);
      if (!data) throw new Error(`缺少媒体依赖：${asset.name} (${asset.source})`);
      if (data.length > 64 * 1024 * 1024) throw new Error('项目媒体超过 64 MB。');
      asset.source = `data:${asset.mime};base64,${data.toString('base64')}`;
    }
    total += data.length;
    if (total > 256 * 1024 * 1024) throw new Error('项目媒体累计超过 256 MB。');
    if (asset.generation && hash(data) !== asset.generation.sha256) throw new Error(`媒体来源哈希不符：${asset.name}`);
    if (asset.mime.startsWith('image/')) await imageInfo(data);
  }
  return project;
}
function addFile(files, name, bytes, fileRole, sourceMime) {
  const existing = files.find(file => file.path === name);
  if (existing) {
    if (existing.sha256 !== hash(bytes)) throw new Error('素材附件文件名冲突。');
    return existing;
  }
  const value = fileRecord(name, bytes, fileRole, sourceMime);
  files.push(value);
  return value;
}
async function interactableCandidate(bytes, sourceName, archive, files, context) {
  const raw = json(bytes), project = await validateProject(raw, archive);
  const embedded = project.assets.every((asset, index) => asset.source === raw.assets?.[index]?.source);
  const sourcePath = embedded ? sourceName : 'recovered/interactable-project.json';
  addFile(files, sourcePath, embedded ? bytes : Buffer.from(JSON.stringify(project)), 'source');
  const exact = context.metadata?.selectedDefinitionIds || context.metadata?.definitionIds || (context.metadata?.definitionId ? [context.metadata.definitionId] : undefined);
  if (exact && (!Array.isArray(exact) || exact.some(id => !project.objects.some(object => object.definitionId === id)))) throw new Error('清单所选物件在源项目中不存在。');
  const result = candidate('interactable', project.name, files, {
    status: exact || project.objects.length === 1 ? 'editable' : 'needs-input',
    recoverable: ['项目、行为、状态、图片、动画、音效与范围'],
    metadata: { projectId: project.projectId, definitionIds: exact || (project.objects.length === 1 ? [project.objects[0].definitionId] : []), objectCount: project.objects.length },
    objects: project.objects.map(object => ({ definitionId: object.definitionId, displayName: object.displayName })),
    payload: { sourcePath, sourceFormat: 'workbench-interactable', project: { id: project.projectId, name: project.name, definitionIds: exact || [] }, groupId: `interactable:${project.projectId}:${hash(bytes)}` },
    _projectContentHash: hash(bytes),
  });
  if (!exact && project.objects.length > 1) result.requiredParameters.push({ key: 'definitionIds', label: '选择要恢复的物件' });
  const object = project.objects.find(object => (exact || [project.objects[0].definitionId]).includes(object.definitionId));
  const frame = object.visual.clips.find(clip => clip.name === object.visual.idleAnimation)?.frames[0];
  const preview = project.assets.find(asset => asset.id === (frame?.assetId || object.visual.assetId));
  if (preview?.mime.startsWith('image/')) {
    let image = sharp(dataBytes(preview.source, preview.mime), { limitInputPixels: 100_000_000 });
    if (frame?.region) image = image.extract({ left: frame.region.x, top: frame.region.y, width: frame.region.width, height: frame.region.height });
    const previewFile = addFile(files, 'recovered/preview.png', await image.resize({ width: 512, height: 512, fit: 'inside', withoutEnlargement: true }).png().toBuffer(), 'preview', 'image/png');
    result.payload.previewPath = previewFile.path;
  }
  return result;
}
function animationIdentity(objectId, objectType, characterId) {
  if (typeof objectId !== 'string' || !/^[a-z0-9][a-z0-9_]{0,99}$/.test(objectId) ||
      !['character', 'interactable'].includes(objectType) ||
      (characterId != null && characterId !== objectId)) throw new Error('动画对象类型或身份不一致。');
  return { objectId, objectType };
}
function exportObjectIdentity(contract) {
  // Historical exports retain their original metadata and character-facing rule.
  if (!Object.hasOwn(contract, 'object_id') && !Object.hasOwn(contract, 'object_type')) return {};
  return animationIdentity(contract.object_id, contract.object_type === undefined ? 'character' : contract.object_type, contract.character_id);
}
async function animationExportContract(archive) {
  const exports = [...archive.keys()].filter(name => name.endsWith('/export.json') || name === 'export.json');
  const known = exports.map(name => ({ name, data: json(archive.get(name)) })).filter(item => item.data.format === 'sprite-pipeline-godot');
  if (known.length !== 1) throw new Error('动画引擎包没有唯一的可识别播放清单。');
  const { name, data: contract } = known[0];
  const identity = exportObjectIdentity(contract);
  if (contract.version !== 1 || !Number.isFinite(contract.fps) || contract.fps <= 0 || contract.fps > 1000 || typeof contract.loop !== 'boolean' || !Array.isArray(contract.source_region_px) || !Number.isInteger(contract.frame_count) || contract.frame_count < 1 || contract.frame_count > 10000 || contract.source_region_px.length !== contract.frame_count) throw new Error('动画播放参数或帧区域不完整。');
  const sheetPath = name.replace(/export\.json$/, 'sprite-sheet.png'), sheet = archive.get(sheetPath);
  if (!sheet || hash(sheet) !== contract.sheet_sha256) throw new Error('动画精灵表缺失或哈希不符。');
  const dimensions = await imageInfo(sheet);
  const validFacing = identity.objectType === 'interactable' ? contract.source_facing === undefined : ['left', 'right'].includes(contract.source_facing);
  if (!Array.isArray(contract.cell_size) || contract.cell_size.length !== 2 || !contract.cell_size.every(value => Number.isInteger(value) && value > 0) || !Array.isArray(contract.anchor) || contract.anchor.length !== 2 || !contract.anchor.every((value, index) => Number.isFinite(value) && value >= 0 && value < contract.cell_size[index]) || !validFacing) throw new Error('动画锚点、朝向或单帧尺寸无效。');
  if (contract.cell_size[0] * contract.cell_size[1] * contract.frame_count > 100_000_000) throw new Error('恢复动画的累计帧像素超过限制。');
  for (const region of contract.source_region_px) {
    if (!Array.isArray(region) || region.length !== 4 || !region.every(Number.isInteger)) throw new Error('动画帧区域必须是精确像素矩形。');
    const [x, y, width, height] = region;
    if (x < 0 || y < 0 || width !== contract.cell_size[0] || height !== contract.cell_size[1] || x + width > dimensions.width || y + height > dimensions.height) throw new Error('动画帧区域越过精灵表。');
  }
  return { contract, sheet, identity };
}
async function exportedAnimation(archive, files, label, context) {
  const { contract, sheet, identity } = await animationExportContract(archive);
  context.budget.files += contract.frame_count;
  if (context.budget.files > limits.files) throw new Error('恢复动画的累计文件数超过限制。');
  const frames = [];
  for (const [index, [x, y, width, height]] of contract.source_region_px.entries()) {
    const data = await sharp(sheet, { limitInputPixels: 100_000_000 }).extract({ left: x, top: y, width, height }).png().toBuffer();
    context.budget.bytes += data.length;
    if (context.budget.bytes > limits.expandedBytes) throw new Error('恢复动画的累计展开大小超过限制。');
    const frame = addFile(files, `recovered-frames/frame_${String(index).padStart(4, '0')}.png`, data, 'frame', 'image/png');
    frames.push(frame.path);
  }
  addFile(files, 'recovered/sprite-sheet.png', sheet, 'sheet', 'image/png');
  return candidate('animation', contract.animation || label, files, { recoverable: ['导出动画的精确帧区域、FPS、循环、锚点与对象属性'], metadata: { ...identity, fps: contract.fps, loop: contract.loop, frameCount: frames.length, width: contract.cell_size[0], height: contract.cell_size[1], anchor: contract.anchor, ...(contract.source_facing ? { sourceFacing: contract.source_facing } : {}), candidateIndex: contract.candidate_index, jobId: contract.job_id }, payload: { framePaths: frames, previewPath: frames[0], primaryPath: frames[0], animation: { ...identity, representation: 'sheet', fps: contract.fps, loop: contract.loop, regions: contract.source_region_px, anchor: contract.anchor, ...(contract.source_facing ? { sourceFacing: contract.source_facing } : {}), visualOffset: contract.visual_offset, sheetPath: 'recovered/sprite-sheet.png', exportContract: contract } } });
}
function validateKnownGodotArchive(archive, recovered) {
  const paths = [...archive.keys()];
  const portablePaths = paths.filter(name => /^forge_packages\/[^/]+\/manifest\.json$/.test(name));
  if (portablePaths.length > 1) throw new Error('引擎包含多个交付清单。');
  let known = false;
  if (portablePaths.length) {
    const manifest = json(archive.get(portablePaths[0]));
    if (manifest.format !== 'forge-godot-export' || manifest.version !== 1 || manifest.kind !== recovered.kind || !Array.isArray(manifest.files)) throw new Error('Godot 交付清单与恢复素材类型不一致。');
    const names = new Set();
    for (const file of manifest.files) {
      safeAssetPackagePath(file.path);
      const data = archive.get(file.path);
      if (names.has(file.path) || !data || file.bytes !== data.length || file.sha256 !== hash(data)) throw new Error(`Godot 交付文件校验失败：${file.path}`);
      names.add(file.path);
    }
    if (paths.some(name => name !== portablePaths[0] && !names.has(name))) throw new Error('Godot 交付包含未登记文件。');
    known = true;
  }
  const objects = paths.filter(name => /(^|\/)package-manifest\.json$/.test(name));
  if (objects.length && recovered.kind === 'interactable') {
    if (objects.length !== 1) throw new Error('交互物引擎包含多个项目。');
    const manifest = json(archive.get(objects[0]));
    if (manifest.format !== 'workbench-interaction-kit' || manifest.schemaVersion !== 1 || !Array.isArray(manifest.objects) || manifest.objects.length !== recovered.objects.length || manifest.objects.some(object => !recovered.objects.some(source => source.definitionId === object.definitionId))) throw new Error('交互物引擎清单物件与源项目不符。');
    known = true;
  }
  return known;
}
function markGodotAttachment(archive, recovered, files, name) {
  const outer = files.find(file => file.path === name);
  if (validateKnownGodotArchive(archive, recovered)) {
    recovered.payload.godotPath = name;
    if (outer) outer.role = 'godot';
    recovered.warnings.push('包内源数据用于编辑恢复；Godot 脚本和节点保留为附件。');
  } else {
    if (outer) outer.role = 'attachment';
    recovered.warnings.push('此容器没有已知 Godot 清单；已保留原件并恢复其中的源项目。');
  }
  return recovered;
}
async function identifyZip(bytes, name, files, context) {
  const archive = readBoundedAssetZip(bytes, context);
  const projects = [...archive.keys()].filter(key => /(^|\/)interactable-project\.json$/i.test(key));
  if (projects.length) {
    if (projects.length !== 1) throw new Error('包内包含多个交互物项目。');
    const data = archive.get(projects[0]);
    const local = 'recovered/original-interactable-project.json';
    addFile(files, local, data, 'attachment', 'application/json');
    const result = await interactableCandidate(data, local, archive, files, context);
    return markGodotAttachment(archive, result, files, name);
  }
  if ([...archive.keys()].some(key => /(^|\/)export\.json$/.test(key))) {
    const result = await exportedAnimation(archive, files, context.label, context);
    result.payload.godotPath = name;
    const outer = files.find(file => file.path === name);
    if (outer) outer.role = 'godot';
    return result;
  }
  throw new Error('没有可识别的 Forge 源项目、引擎恢复数据或图片集合。');
}
// A downloaded event is an immutable playback asset. It cannot recreate a
// server-side completion record or confer permission to submit a request.
async function eventCandidate(files, context) {
  function check(ok) {
    if (!ok) throw new Error('交互事件的文件、帧序、舞台或交付记录不完整。');
  }
  const outer = new Map(files.map(file => [file.path, file.data]));
  const required = ['preview.gif', 'dual-track.zip', 'measurements.json', 'actor-start.png', 'actor-end.png', 'prop-start.png', 'prop-end.png'];
  check(outer.size === required.length && required.every(key => outer.has(key)));
  const members = readBoundedAssetZip(outer.get('dual-track.zip'), { ...context, depth: context.depth + 1 });
  const seen = new Set(['manifest.json']);
  function get(ref, prefix = '') {
    const name = safeAssetPackagePath(prefix + safeAssetPackagePath(ref.path));
    const bytes = members.get(name);
    check(bytes && !seen.has(name) && hash(bytes) === ref.sha256);
    seen.add(name);
    return bytes;
  }
  // JSON.parse normalizes 4.0 and 4e0 to 4. Preserve that distinction only
  // where the event contract requires an integer, leaving FPS and PTS numeric.
  const floatArrays = new WeakSet(), floatFields = new WeakMap();
  function eventJson(bytes) {
    return json(bytes, function (key, value, context) {
      if (Number.isSafeInteger(value) && context.source !== String(value) && context.source !== '-0') {
        if (Array.isArray(this)) floatArrays.add(this);
        else if (['clock_version', 'base_hz', 'total_ticks', 'version'].includes(key)) {
          if (!floatFields.has(this)) floatFields.set(this, new Set());
          floatFields.get(this).add(key);
        }
      }
      return value;
    });
  }
  const integerArray = values => Array.isArray(values) && !floatArrays.has(values) && values.every(Number.isSafeInteger);
  const contract = eventJson(members.get('manifest.json'));
  const score = eventJson(outer.get('measurements.json'));
  const isV1 = contract.format === 'coip-dual-track-v1';
  const isV2 = contract.format === 'coip-dual-track-v2';
  const v2ClockKeys = ['clock_version', 'base_hz', 'total_ticks', 'hold_ticks', 'frame_durations'];
  const hasAnyV2ClockKey = obj => obj && typeof obj === 'object' && v2ClockKeys.some(k => Object.hasOwn(obj, k));
  check((isV1 || isV2) && ['PASS_DUAL_TRACK', 'FALLBACK_MERGED'].includes(contract.verdict));
  check(contract.applied_to_measured_tracks === false && score.applied_to_measured_tracks === false);
  if (score.kinematic_reconstruction != null) {
    check(score.kinematic_reconstruction.applied_to_measured_tracks === false);
  }
  if (score.interaction_quality != null) {
    check(score.interaction_quality.applied_to_measured_tracks === false);
  }
  if (score.kinematic_reconstruction?.package_verdict != null) {
    check(score.kinematic_reconstruction.package_verdict === contract.verdict);
  }
  if (Object.hasOwn(contract, 'merged_source')) {
    check(
      ['recomposited_dual_tracks', 'purified_merged_fallback', 'legacy_observed_foreground'].includes(
        contract.merged_source,
      ),
    );
    if (contract.merged_source === 'recomposited_dual_tracks') check(contract.verdict === 'PASS_DUAL_TRACK');
    if (contract.merged_source === 'purified_merged_fallback') check(contract.verdict === 'FALLBACK_MERGED');
  }
  check(['Pre_Calibration','Post_L1','after_local_repair'].every(k => Object.hasOwn(score.accounts, k)));
  if (contract.verdict === 'FALLBACK_MERGED') check(Array.isArray(score.reasons) && score.reasons.length);
  const playable = contract.verdict === 'PASS_DUAL_TRACK';
  const capabilityKeys = ['dual_tracks_playable','actor_track_status','prop_track_status',
    'uncertainty_semantics','terminal_requires_actor_restore'];
  const explicit = isV2 || capabilityKeys.some(k => Object.hasOwn(contract, k));
  if (isV2) {
    check(capabilityKeys.every(k => Object.hasOwn(contract, k)));
  }
  if (explicit) {
    check(contract.dual_tracks_playable === playable && contract.terminal_requires_actor_restore === true);
    check(contract.uncertainty_semantics === 'ownership_audit_only');
  }
  const stage = eventJson(get(contract.S));
  for (const pair of [stage.actor_origin_start, stage.actor_origin_end, stage.actor_delta]) {
    check(integerArray(pair) && pair.length === 2);
  }
  check(stage.actor_delta.every((n, i) => n === stage.actor_origin_end[i] - stage.actor_origin_start[i]));
  check(integerArray(stage.size) && stage.size.length === 2 && stage.size.every(n => n > 0 && n <= 1024));
  check(integerArray(stage.source_indices) && Array.isArray(stage.pts_seconds));
  check(Number.isFinite(stage.fps) && stage.fps >= 0.001 && stage.fps <= 240);
  const [width,height] = stage.size;
  const count = stage.source_indices.length;
  check(count > 0 && count <= 256 && stage.pts_seconds.length === count);
  function validateV2Clock(obj, expected = null) {
    check(obj && typeof obj === 'object');
    check(obj.clock_version === 1);
    check(obj.base_hz === 24);
    check(obj.total_ticks === 24 || obj.total_ticks === 48);
    check(Array.isArray(obj.hold_ticks) && obj.hold_ticks.length === count);
    check(Array.isArray(obj.frame_durations) && obj.frame_durations.length === count);
    let sum = 0;
    for (let i = 0; i < count; i++) {
      const h = obj.hold_ticks[i];
      const d = obj.frame_durations[i];
      check(Number.isInteger(h) && h > 0 && Number.isInteger(d) && d === h);
      sum += h;
    }
    check(sum === obj.total_ticks);
    if (expected) {
      check(obj.base_hz === expected.base_hz && obj.total_ticks === expected.total_ticks);
      check(obj.hold_ticks.every((v, i) => v === expected.hold_ticks[i]));
    }
    return {
      clock_version: obj.clock_version,
      base_hz: obj.base_hz,
      total_ticks: obj.total_ticks,
      hold_ticks: obj.hold_ticks,
      frame_durations: obj.frame_durations,
    };
  }
  let stageClock = null;
  if (isV1) {
    check(!hasAnyV2ClockKey(contract) && !hasAnyV2ClockKey(stage));
  } else {
    stageClock = validateV2Clock(stage);
    check(stage.fps === stageClock.base_hz);
    validateV2Clock(contract, stageClock);
    const branch = playable ? 'recomposited_dual_tracks' : 'purified_merged_fallback';
    const kr = score.kinematic_reconstruction;
    check(contract.merged_source === branch && kr?.merged_source === branch && kr.package_verdict === contract.verdict);
    check(kr.applied_to_measured_tracks === false);
    check(Array.isArray(kr.package_source_indices));
    validateV2Clock(kr.temporal_rd, stageClock);
    check(Array.isArray(kr.temporal_rd.boundaries_ticks));
    validateV2Clock(kr.sampling, stageClock);
    check(kr.sampling.fps === 24 && Array.isArray(kr.sampling.indices));
    validateV2Clock(kr.sampling.exposure_sheet, stageClock);
    check(Array.isArray(kr.sampling.exposure_sheet.source_indices));
  }
  const bounds = [0];
  for (const hold of stageClock?.hold_ticks ?? []) bounds.push(bounds.at(-1) + hold);
  const canonicalSchedule = {
    ...stageClock, fps: 24,
    pts_seconds: stage.pts_seconds,
    source_indices: stage.source_indices, indices: stage.source_indices,
    package_source_indices: stage.source_indices, boundaries_ticks: bounds,
    start_ticks: bounds.slice(0, -1), end_ticks: bounds.slice(1),
  };
  function checkSchedule(holder) {
    check(holder && typeof holder === 'object' && !Array.isArray(holder));
    for (const [key, expected] of Object.entries(canonicalSchedule)) {
      if (!Object.hasOwn(holder, key)) continue;
      const value = holder[key];
      if (Array.isArray(expected)) {
        check((key === 'pts_seconds' ? Array.isArray(value) : integerArray(value)) &&
          value.length === expected.length && value.every((v, i) => v === expected[i]));
      } else {
        check(value === expected && !floatFields.get(holder)?.has(key));
      }
    }
  }
  if (isV2) {
    checkSchedule(stage);
    checkSchedule(contract);
  }
  for (const parent of [score, score.kinematic_reconstruction, score.interaction_quality]) {
    if (parent === undefined) continue;
    const holders = [parent];
    for (const key of ['temporal_rd', 'sampling', 'exposure_sheet']) {
      if (parent && Object.hasOwn(parent, key)) holders.push(parent[key]);
    }
    if (parent?.sampling && Object.hasOwn(parent.sampling, 'exposure_sheet')) holders.push(parent.sampling.exposure_sheet);
    for (const holder of holders) {
      if (isV2) checkSchedule(holder);
      else if (holder) {
        check(!hasAnyV2ClockKey(holder));
        const indices = holder.source_indices;
        if (indices != null) check(integerArray(indices) && indices.length === count &&
          indices.every((v, i) => v === stage.source_indices[i]));
      }
    }
  }
  const audit = score.interaction_quality?.interruption;
  if (audit != null) {
    if (audit.replay != null) check(typeof audit.replay === 'object' && !Array.isArray(audit.replay));
    if (isV2) {
      checkSchedule(audit);
      if (audit.replay != null) checkSchedule(audit.replay);
    }
    check(audit.version === 1 && !floatFields.get(audit)?.has('version') && audit.mode === 'shadow' && audit.status === 'experimental' &&
      audit.applied_to_playback === false && audit.applied_to_measured_tracks === false &&
      Array.isArray(audit.source_indices));
    const action = audit.synchronization?.action;
    check(action === 'review' || (isV1 && ['ask', 'direct'].includes(action) && playable &&
      score.kinematic_reconstruction?.delivered_prop_mode === 'parametric' &&
      audit.branch === 'parametric' && audit.replay?.retained_mpx != null));
  }
  for (const indices of [score.interaction_quality?.source_indices, score.kinematic_reconstruction?.package_source_indices,
    audit?.source_indices, audit?.replay?.source_indices]) {
    if (indices != null) check(integerArray(indices) && indices.length === count &&
      indices.every((value, i) => value === stage.source_indices[i]));
  }
  check([stage.source_indices,stage.pts_seconds].every(v => v.every((t,i) => Number.isFinite(t) && t >= 0 && (!i || (isV2 ? t > v[i - 1] : t >= v[i - 1])))));
  if (isV1) check(stage.source_indices.every((v, i, a) =>
    !i || (v === a[i - 1]) === (stage.pts_seconds[i] === stage.pts_seconds[i - 1])));
  const grid = async (bytes, channel) => {
    const image = sharp(bytes, { limitInputPixels: width * height });
    const info = await image.metadata();
    check(info.format === 'png' && info.width === width && info.height === height);
    if (channel === 'mask') {
      check(info.channels === 1);
      return image.greyscale().raw().toBuffer();
    }
    if (channel === 'alpha') return image.ensureAlpha().extractChannel('alpha').raw().toBuffer();
    return image.ensureAlpha().raw().toBuffer();
  };
  await grid(get(stage.sweep));
  const regions = stage.sweep_regions;
  let expectedSweep;
  if (Object.hasOwn(stage, 'sweep_regions')) {
    check(regions && Object.keys(regions).length === 3 && regions.observed === 'sweep' &&
      stage.sweep.path === 'sweep.png');
    for (const key of ['clean_native', 'playback']) {
      check(regions[key]?.path === 'sweep-' + key + '.png');
      const mask = await grid(get(regions[key]), 'mask');
      check(mask.length === width * height && mask.every(v => v === 0 || v === 255));
      if (key === 'playback') expectedSweep = mask;
    }
  }
  const actualSweep = expectedSweep && Buffer.alloc(width * height);
  check(contract.uncertainty.length === count);
  for (const mask of contract.uncertainty) await grid(get(mask));
  const terminal = await grid(get(contract.P_S1));
  for (const name of required.slice(3)) {
    const pixels = await grid(outer.get(name));
    if (name === 'prop-end.png') check(terminal.equals(pixels));
  }
  const roleTracks = [['F_A','actor'],['F_P','prop'],['merged_comparator','merged']];
  if (Object.hasOwn(contract, 'raw_observed_comparator')) roleTracks.push(['raw_observed_comparator','raw_observed']);
  for (const [key,role] of roleTracks) {
    check(contract[key] && typeof contract[key] === 'object' && contract[key].path === role + '/manifest.json');
    const track = eventJson(get(contract[key]));
    const expectedRoleFormat = isV2 ? 'coip-role-playback-v2' : 'coip-role-playback-v1';
    check(track.role === role && track.format === expectedRoleFormat && track.frames.length === count &&
      track.fps === stage.fps && track.width === width && track.height === height);
    if (isV1) {
      check(!hasAnyV2ClockKey(track));
    } else {
      validateV2Clock(track, stageClock);
      checkSchedule(track);
      check(track.fps === stageClock.base_hz);
    }
    let nonempty = false;
    const plane = explicit && (role === 'actor' || role === 'prop');
    for (const [i,frame] of track.frames.entries()) {
      check(frame.path === 'frames/' + String(i+1).padStart(4,'0') + '.png');
      const alpha = await grid(get(frame,role+'/'), 'alpha');
      if (actualSweep && role === 'merged') {
        for (let p = 0; p < alpha.length; p++) if (alpha[p]) actualSweep[p] = 255;
      }
      if (plane && !nonempty) nonempty = alpha.some(v => v > 0);
    }
    if (plane) {
      check(!playable || nonempty);
      check(contract[role + '_track_status'] === (playable ? 'playable' : nonempty ? 'diagnostic_only' : 'empty_placeholder'));
    }
    const sheet = sharp(get(track.spritesheet,role+'/'), { limitInputPixels: 64_000_000 });
    const sheetInfo = await sheet.metadata();
    check(sheetInfo.format === 'png' && sheetInfo.width >= width && sheetInfo.height >= height &&
      sheetInfo.width % width === 0 && sheetInfo.height % height === 0 &&
      (sheetInfo.width / width) * (sheetInfo.height / height) >= count);
    // Force decoding without materializing full sheets or stacks of GIF frames in JS.
    await sheet.resize(1, 1, { fit: 'fill' }).raw().toBuffer();
    const preview = get(track.preview,role+'/');
    check(preview.at(-1) === 0x3b); // GIF trailer
    const gif = sharp(preview, { animated: true, limitInputPixels: 100_000_000 });
    const previewInfo = await gif.metadata();
    const previewFrameHeight = previewInfo.pageHeight ?? previewInfo.height;
    const pages = previewInfo.pages ?? 1;
    check(previewInfo.format === 'gif' && previewInfo.width === width && previewFrameHeight === height && pages >= 1 && pages <= 256);
    await gif.resize(1, 1, { fit: 'fill' }).raw().toBuffer();
    if (role === 'merged') check(preview.equals(outer.get('preview.gif')));
  }
  if (expectedSweep) check(actualSweep.equals(expectedSweep));
  check(seen.size === members.size);
  return candidate('event', context.label, files, {
    recoverable: [contract.verdict === 'PASS_DUAL_TRACK' ? '双轨动画及独立终态' : '合体降级动画及独立终态'],
    metadata: {
      width,
      height,
      frameCount: count,
      fps: stage.fps,
      verdict: contract.verdict,
      dual_tracks_playable: playable,
      ...(isV2 ? {
        format: contract.format,
        clock_version: stageClock.clock_version,
        base_hz: stageClock.base_hz,
        total_ticks: stageClock.total_ticks,
        hold_ticks: stageClock.hold_ticks,
        frame_durations: stageClock.frame_durations,
      } : {}),
    },
    payload: { previewPath: 'preview.gif', primaryPath: 'preview.gif' },
  });
}
async function identifyFiles(inputFiles, context) {
  if (context.kind) requireAssetKind(context.manifest, context.kind);
  const files = inputFiles.map(file => ({ ...file }));
  if (context.kind === 'event') return eventCandidate(files, context);
  const find = predicate => files.find(file => predicate(file.path));
  const source = find(name => /(^|\/)interactable-project\.json$/i.test(name)) || files.find(file => file.role === 'source' && /\.json$/i.test(file.path));
  let result;
  if (source?.path.endsWith('.json')) result = await interactableCandidate(source.data, source.path, new Map(files.map(file => [file.path, file.data])), files, context);
  else if (source) result = await identifyZip(source.data, source.path, files, { ...context, depth: context.depth + 1 });
  if (!result) {
    const frames = files.filter(file => file.role === 'frame' || role(file.path) === 'frame');
    if (frames.length) {
      const order = context.metadata?.frameOrder;
      const ordered = order ? order.map(name => frames.find(file => file.path === name || file.originalPath === name)) : frames.sort((a, b) => naturalSort(a.path, b.path));
      if (!Array.isArray(ordered) || ordered.length !== frames.length || ordered.some(file => !file) || new Set(ordered.map(file => file.path)).size !== frames.length) throw new Error('动画帧顺序清单不完整或重复。');
      const dimensions = await Promise.all(ordered.map(file => imageInfo(file.data)));
      if (dimensions.some(info => info.width !== dimensions[0].width || info.height !== dimensions[0].height)) throw new Error('动画原始帧尺寸不一致。');
      const metadata = { ...dimensions[0], frameCount: ordered.length, fps: context.metadata?.fps, loop: context.metadata?.loop };
      const rawRepresentation = context.metadata?.animationRepresentations?.find(item => item.representation === 'frames');
      const objectId = context.metadata?.objectId ?? rawRepresentation?.objectId;
      const objectType = context.metadata?.objectType ?? rawRepresentation?.objectType;
      const identity = objectId != null || objectType != null ? animationIdentity(objectId, objectType ?? 'character', context.metadata?.characterId) : {};
      if ((rawRepresentation?.objectId != null && rawRepresentation.objectId !== identity.objectId) || (rawRepresentation?.objectType != null && rawRepresentation.objectType !== identity.objectType)) throw new Error('原始动画表示与对象身份不一致。');
      Object.assign(metadata, identity);
      if (rawRepresentation?.framePaths && (!Array.isArray(rawRepresentation.framePaths) || rawRepresentation.framePaths.length !== ordered.length || rawRepresentation.framePaths.some((name, index) => localArchivePath(name) !== ordered[index].path))) throw new Error('原始动画表示与实际帧顺序不一致。');
      const anchor = rawRepresentation?.anchor || context.metadata?.anchor;
      const sourceFacing = rawRepresentation?.sourceFacing || context.metadata?.sourceFacing || context.metadata?.facing;
      if (anchor != null) {
        if (!Array.isArray(anchor) || anchor.length !== 2 || !anchor.every((value, index) => Number.isFinite(value) && value >= 0 && value < (index ? metadata.height : metadata.width))) throw new Error('原始动画帧锚点越过画布。');
        metadata.anchor = anchor;
      }
      if (sourceFacing != null) {
        if (identity.objectType === 'interactable' || !['left', 'right'].includes(sourceFacing)) throw new Error('原始动画帧朝向无效。');
        metadata.sourceFacing = sourceFacing;
      }
      for (const key of ['jobId', 'candidateIndex', 'characterId', 'actionId', 'frameDurations']) if (context.metadata?.[key] != null) metadata[key] = context.metadata[key];
      if (metadata.frameDurations && (!Array.isArray(metadata.frameDurations) || metadata.frameDurations.length !== ordered.length || !metadata.frameDurations.every(value => Number.isFinite(value) && value > 0))) throw new Error('动画帧时长不完整或无效。');
      result = candidate('animation', context.label, files, { recoverable: ['有序原始 PNG 帧与已携带附件'], metadata, payload: { framePaths: ordered.map(file => file.path), previewPath: ordered[0].path, primaryPath: ordered[0].path, animation: { ...identity, representation: 'frames', fps: metadata.fps, loop: metadata.loop, ...(metadata.anchor ? { anchor: metadata.anchor } : {}), ...(metadata.sourceFacing ? { sourceFacing: metadata.sourceFacing } : {}), ...(metadata.frameDurations ? { frameDurations: metadata.frameDurations } : {}) } } });
      metadata.animationRepresentations = [{ ...identity, representation: 'frames', framePaths: ordered.map(file => file.path), fps: metadata.fps, loop: metadata.loop, ...(metadata.anchor ? { anchor: metadata.anchor } : {}), ...(metadata.sourceFacing ? { sourceFacing: metadata.sourceFacing } : {}) }];
      if (!Number.isFinite(metadata.fps) || metadata.fps <= 0 || metadata.fps > 1000) result.requiredParameters.push({ key: 'fps', label: '播放速度（FPS）' });
      if (typeof metadata.loop !== 'boolean') result.requiredParameters.push({ key: 'loop', label: '循环或单次播放' });
      if (result.requiredParameters.length) result.status = 'needs-input';
      // A different exported sheet is a separate representation. Its playback
      // parameters must never silently change the raw frames.
      for (const attachment of files.filter(file => file.role === 'godot')) {
        try {
          const nested = readBoundedAssetZip(attachment.data, { ...context, depth: context.depth + 1 });
          const { contract, identity: exportIdentity } = await animationExportContract(nested);
          if ((metadata.jobId != null && contract.job_id !== metadata.jobId) || (metadata.candidateIndex != null && contract.candidate_index !== metadata.candidateIndex)) throw new Error('导出动画属于不同作业或候选');
          if ((identity.objectId != null && (exportIdentity.objectId ?? contract.character_id) !== identity.objectId) || (identity.objectType != null && (exportIdentity.objectType ?? 'character') !== identity.objectType) || (metadata.characterId != null && contract.character_id !== metadata.characterId)) throw new Error('导出动画属于不同对象');
          result.metadata.exportRepresentation = contract;
          result.payload.godotPath ||= attachment.path;
          metadata.animationRepresentations.push({ ...exportIdentity, representation: 'sheet', godotPath: attachment.path, fps: contract.fps, loop: contract.loop, regions: contract.source_region_px, anchor: contract.anchor, ...(contract.source_facing ? { sourceFacing: contract.source_facing } : {}), sheetSha256: contract.sheet_sha256, jobId: contract.job_id, candidateIndex: contract.candidate_index });
        } catch (error) {
          attachment.role = 'attachment';
          result.warnings.push(`随附动画包只保留为原件：${error.message}`);
        }
      }
    }
  }
  if (!result) {
    const archive = files.find(file => file.mime === 'application/zip' || file.path.toLowerCase().endsWith('.zip'));
    if (archive) result = await identifyZip(archive.data, archive.path, files, { ...context, depth: context.depth + 1 });
  }
  if (!result) {
    const primary = files.find(file => file.mime.startsWith('image/'));
    if (!primary) throw new Error('未找到可恢复的素材内容。');
    let dimensions;
    const photoshop = primary.mime === 'image/vnd.adobe.photoshop';
    if (photoshop) {
      const data = primary.data;
      if (data.length < 26 || data.toString('ascii', 0, 4) !== '8BPS' || ![1, 2].includes(data.readUInt16BE(4)) || data.subarray(6, 12).some(value => value !== 0) || data.readUInt16BE(12) < 1 || data.readUInt16BE(12) > 56 || ![1, 8, 16, 32].includes(data.readUInt16BE(22))) throw new Error('Photoshop 文件头无效。');
      dimensions = { width: data.readUInt32BE(18), height: data.readUInt32BE(14) };
      if (!dimensions.width || !dimensions.height || dimensions.width > 300000 || dimensions.height > 300000) throw new Error('Photoshop 图片尺寸无效。');
      primary.role = 'attachment';
    } else dimensions = await imageInfo(primary.data);
    const kind = ['character', 'prop'].includes(context.kind) ? context.kind : 'prop';
    result = candidate(kind, context.label, files, { recoverable: [photoshop ? 'Photoshop 原始文件附件' : '图片素材与原始附件'], warnings: [photoshop ? '保留 PSD 原件；Forge 不提供通用 PSD 图层编辑或工程恢复。' : '图片不包含原生成作业或完整编辑工程。'], metadata: { ...dimensions, attachmentOnly: photoshop }, payload: { primaryPath: primary.path, ...(photoshop ? {} : { previewPath: primary.path }) } });
  }
  if (context.kind && result.kind !== context.kind) throw new Error('清单素材类型与实际源内容不一致。');
  if (context.label && result.kind !== 'interactable') result.label = context.label;
  for (const attachment of files.filter(file => file.role === 'godot' && file.path !== result.payload.godotPath)) {
    try {
      const archive = readBoundedAssetZip(attachment.data, { ...context, depth: context.depth + 1 });
      if (result.kind === 'animation' && [...archive.keys()].some(name => /(^|\/)export\.json$/.test(name))) {
        await animationExportContract(archive);
        result.payload.godotPath ||= attachment.path;
      }
      else if (validateKnownGodotArchive(archive, result)) result.payload.godotPath ||= attachment.path;
      else throw new Error('没有已知 Godot 清单');
    } catch (error) {
      attachment.role = 'attachment';
      result.warnings.push(`随附 ${path.posix.basename(attachment.path)} 只保留为原件，未登记可用引擎包：${error.message}`);
    }
  }
  return result;
}
function incomplete(error, context, files = []) {
  return candidate(context.kind || 'prop', context.label, files, { status: 'incomplete', missing: [error.message], warnings: [], recoverable: [] });
}
function publicCandidate(value) {
  const { files: _files, payload: _payload, identityKey: _identityKey, contentHash: _contentHash, baseContentHash: _baseContentHash, _projectContentHash: _projectContentHash2, ...safe } = value;
  return safe;
}
async function readCandidates(manifest, bytes, filename) {
  const packageHash = hash(bytes), budget = { bytes: 0, files: 0 }, baseContext = { manifest, depth: 0, budget, label: filename.replace(/\.[^.]+$/, '') }, candidates = [];
  if (bytes.subarray(0, 4).equals(Buffer.from([0x50, 0x4b, 0x03, 0x04]))) {
    const archive = readBoundedAssetZip(bytes, baseContext);
    if (archive.has('forge-assets.json')) {
      const manifest = assetArchiveManifestSchema.parse(json(archive.get('forge-assets.json')));
      const keys = new Set();
      for (const entry of manifest.entries) {
        if (keys.has(entry.key)) throw new Error('素材清单条目身份重复。');
        keys.add(entry.key);
        const context = { ...baseContext, depth: 0, kind: entry.kind, label: entry.title || entry.label || entry.key, metadata: entry.metadata };
        let files = [];
        try {
          const paths = new Set(), localPaths = new Set();
          files = entry.files.map(file => {
            safeAssetPackagePath(file.path);
            const local = localArchivePath(file.path);
            if (paths.has(file.path) || localPaths.has(local.normalize('NFC').toLowerCase())) throw new Error('素材清单文件重复或本地名称冲突。');
            paths.add(file.path);
            localPaths.add(local.normalize('NFC').toLowerCase());
            const data = archive.get(file.path);
            if (!data || data.length !== file.bytes || hash(data) !== file.sha256) throw new Error(`清单文件缺失、长度或 SHA-256 不符：${file.path}`);
            return { ...fileRecord(local, data, file.role, file.mime), originalPath: file.path };
          });
          const result = await identifyFiles(files, context);
          result.sourceIdentity = entry.sourceIdentity || { packageId: manifest.packageId, entryKey: entry.key };
          result.sourceVersion = entry.sourceVersion ?? null;
          result.provenance = { ...entry.provenance, sourceMetadata: entry.metadata, archiveFormat: manifest.format, archiveVersion: manifest.version, packageId: manifest.packageId, exportedAt: manifest.exportedAt, importedClaimsAreUnverified: true };
          result._entryKey = entry.key;
          candidates.push(result);
        } catch (error) { candidates.push({ ...incomplete(error, context, files), _entryKey: entry.key }); }
      }
    } else {
      const grouped = new Map();
      for (const [name, data] of archive) {
        const match = /^(character|prop|animation|interactable)\/([^/]+)\/(.+)$/.exec(name);
        if (!match) continue;
        const key = `${match[1]}/${match[2]}`;
        if (!grouped.has(key)) grouped.set(key, { kind: match[1], label: match[2].replace(/-[a-f0-9]{8}$/i, ''), files: [] });
        grouped.get(key).files.push(fileRecord(match[3], data));
      }
      if (grouped.size) {
        if (grouped.size > limits.candidates) throw new Error('素材包包含超过 100 个素材条目。');
        for (const [key, group] of grouped) {
          const description = group.files.find(file => file.path === '素材说明.txt');
          const text = description ? decoder.decode(description.data) : '';
          const fps = Number(/(?:播放速度[：:]\s*)?([\d.]+)\s*FPS/i.exec(text)?.[1]);
          const context = { ...baseContext, kind: group.kind, label: group.label, metadata: fps > 0 && fps <= 1000 ? { fps } : {} };
          try { candidates.push({ ...await identifyFiles(group.files, context), _entryKey: key, provenance: { archiveFormat: 'legacy-forge-assets', importedClaimsAreUnverified: true } }); }
          catch (error) { candidates.push({ ...incomplete(error, context, group.files), _entryKey: key }); }
        }
      } else {
        const files = [fileRecord(filename, bytes, 'source')];
        try { candidates.push(await identifyZip(bytes, filename, files, { ...baseContext, budget: { bytes: 0, files: 0 } })); }
        catch (error) { candidates.push(incomplete(error, baseContext, files)); }
      }
    }
  } else if (/\.json$/i.test(filename) || bytes[0] === 123) {
    const files = [fileRecord(filename, bytes, 'source', 'application/json')];
    try { candidates.push(await interactableCandidate(bytes, filename, null, files, baseContext)); }
    catch (error) { candidates.push(incomplete(error, baseContext, files)); }
  } else {
    const files = [fileRecord(filename, bytes, 'image')];
    try { candidates.push(await identifyFiles(files, baseContext)); }
    catch (error) { candidates.push(incomplete(error, baseContext, files)); }
  }
  // A whole interactable project can appear in several selected-object folders.
  const groups = new Map(), merged = [];
  for (const value of candidates) {
    const key = value.payload.groupId;
    if (key && groups.has(key)) {
      const existing = groups.get(key);
      existing._sourceIdentities ||= [existing.sourceIdentity || { packageHash, entryKey: existing._entryKey }];
      existing._sourceIdentities.push(value.sourceIdentity || { packageHash, entryKey: value._entryKey });
      const definitions = [...new Set([...existing.metadata.definitionIds, ...value.metadata.definitionIds])];
      existing.metadata.definitionIds = definitions;
      existing.payload.project.definitionIds = definitions;
      if (definitions.length) { existing.requiredParameters = []; existing.status = 'editable'; }
      for (const file of value.files) {
        const same = existing.files.find(other => other.path === file.path);
        if (!same) existing.files.push(file);
        else if (same.sha256 !== file.sha256) {
          const name = `attachments/${hash(value._entryKey || value.label).slice(0, 12)}/${path.posix.basename(file.path)}`;
          existing.files.push({ ...file, path: name });
        }
      }
      existing.provenance.groupedSources ||= [];
      existing.provenance.groupedSources.push(value.sourceIdentity || { entryKey: value._entryKey });
    } else { if (key) groups.set(key, value); merged.push(value); }
  }
  for (const [index, value] of merged.entries()) {
    value.provenance ||= {};
    value.sourceIdentity ||= { packageHash, entryKey: value._entryKey || `standalone:${index}` };
    if (value._sourceIdentities) {
      value.sourceIdentity = { projectId: value.payload.project.id, sources: [...new Map(value._sourceIdentities.map(identity => [stable(identity), identity])).entries()].sort(([a], [b]) => a.localeCompare(b)).map(([, identity]) => identity) };
      delete value._sourceIdentities;
    }
    const semanticMetadata = Object.fromEntries(['width', 'height', 'frameCount', 'anchor', 'sourceFacing', 'frameDurations', 'format', 'version', 'jobId', 'candidateIndex', 'characterId', 'actionId', 'objectId', 'objectType'].filter(key => value.metadata[key] !== undefined).map(key => [key, value.metadata[key]]));
    value.baseContentHash = hash(stable({ kind: value.kind, source: value.files.filter(file => !localArchivePath(file.path).startsWith('recovered') && !/\.txt$/i.test(file.path)).map(({ path: filePath, sha256 }) => ({ path: localArchivePath(filePath), sha256 })).sort((a, b) => a.path.localeCompare(b.path)), metadata: semanticMetadata, frameOrder: value.payload.framePaths?.map(name => value.files.find(file => file.path === name)?.sha256) }));
    value.contentHash = effectiveContentHash(value);
    value.identityKey = hash(stable(value.sourceIdentity));
    value.id = `candidate-${hash(`${packageHash}:${value._entryKey || index}:${value.kind}`).slice(0, 24)}`;
    delete value._entryKey;
  }
  return merged;
}

export async function cleanupExpiredAssetPackageInspections(root, manifest, now = Date.now()) {
  const directory = assetPackageDirectories(root, manifest).staging;
  let entries;
  try { entries = await readdir(directory, { withFileTypes: true }); } catch (error) { if (error.code === 'ENOENT') return; throw error; }
  for (const entry of entries.filter(entry => entry.isDirectory() && /^inspection-[a-f0-9]{32}$/.test(entry.name))) {
    const base = path.join(directory, entry.name);
    if (now - (await stat(base)).mtimeMs > limits.inspectionLifetimeMs) await rm(base, { recursive: true, force: true });
  }
}
async function verifyReusableAsset(root, manifest, record) {
  let name = '文件清单';
  try {
    if (!record.files.length) throw new Error('empty asset');
    for (const file of record.files) {
      name = file.path;
      await resolveImportedAssetFile(root, record, name, manifest);
    }
  } catch {
    throw Object.assign(new Error(`已有素材「${record.label}」的 ${name} 缺失或校验失败，无法复用。请从备份还原原文件后重新检查。`), { status: 409 });
  }
}

export async function inspectAssetPackage(root, manifest, { bytes: inputBytes, filename: originalName = 'forge-assets.zip' }) {
  const bytes = Buffer.isBuffer(inputBytes) ? inputBytes : Buffer.from(inputBytes);
  if (!bytes.length || bytes.length > limits.uploadBytes) throw Object.assign(new Error('素材包为空或超过 768 MiB 上传上限。'), { status: 413 });
  const filename = basename(originalName);
  const { staging } = assetPackageDirectories(root, manifest);
  await mkdir(staging, { recursive: true });
  await cleanupExpiredAssetPackageInspections(root, manifest);
  const id = `inspection-${randomUUID().replaceAll('-', '')}`, base = path.join(staging, id);
  await mkdir(base);
  try {
    await writeFile(path.join(base, 'original.bin'), bytes, { flag: 'wx' });
    const candidates = await readCandidates(manifest, bytes, filename);
    const existing = await listImportedAssets(root, manifest);
    for (const value of candidates) {
      const matchingIdentity = existing.filter(record => record.identityKey === value.identityKey);
      const match = matchingIdentity.find(record => record.contentHash === value.contentHash) || matchingIdentity[0];
      if (match) {
        const exact = match.contentHash === value.contentHash;
        try {
          if (exact) await verifyReusableAsset(root, manifest, match);
          value.duplicate = { assetId: match.id, exact };
        } catch (error) {
          // Choosing parameters may still produce a distinct asset.
          if (value.requiredParameters.length) value.warnings.push(error.message);
          else {
            value.status = 'incomplete';
            value.missing.push(error.message);
          }
        }
      }
      if (value.payload.previewPath || value.payload.framePaths?.length) value.previewUrl = `/api/workbench/assets/packages/preview?inspectionId=${encodeURIComponent(id)}&candidateId=${encodeURIComponent(value.id)}`;
      const filesRoot = path.join(base, value.id, 'files');
      await mkdir(filesRoot, { recursive: true });
      for (const file of value.files) {
        await mkdir(path.dirname(path.join(filesRoot, file.path)), { recursive: true });
        await writeFile(path.join(filesRoot, file.path), file.data, { flag: 'wx' });
        delete file.data;
      }
    }
    const inspection = { inspectionId: id, filename, packageHash: hash(bytes), bytes: bytes.length, createdAt: new Date().toISOString(), expiresAt: new Date(Date.now() + limits.inspectionLifetimeMs).toISOString(), candidates };
    await writeFile(path.join(base, 'inspection.json'), JSON.stringify(inspection), { flag: 'wx' });
    return { ...inspection, candidates: candidates.map(publicCandidate) };
  } catch (error) { await rm(base, { recursive: true, force: true }); throw error; }
}

function effectiveContentHash(value) {
  const parameters = { ...(value.kind === 'animation' ? { fps: value.metadata.fps, loop: value.metadata.loop } : {}), ...(value.kind === 'interactable' ? { definitionIds: [...(value.metadata.definitionIds || [])].sort((a, b) => a.localeCompare(b)) } : {}) };
  return hash(stable({ originalContentHash: value.baseContentHash, parameters }));
}

export async function readAssetPackagePreview(root, manifest, { inspectionId, candidateId, frame = 0 }) {
  if (!/^inspection-[a-f0-9]{32}$/.test(inspectionId) || !/^candidate-[a-f0-9]{24}$/.test(candidateId) || !Number.isInteger(frame) || frame < 0 || frame > 10000) throw new Error('素材包预览参数无效。');
  const base = path.join(assetPackageDirectories(root, manifest).staging, inspectionId), inspection = await readPackageJson(await confinedPackageFile(base, 'inspection.json'));
  if (Date.parse(inspection.expiresAt) < Date.now()) throw new Error('检查记录已过期。');
  const value = inspection.candidates.find(candidate => candidate.id === candidateId);
  if (value) requireAssetKind(manifest, value.kind);
  const name = value?.payload.framePaths?.[frame] || (frame === 0 ? value?.payload.previewPath : null);
  const file = value?.files.find(file => file.path === name);
  if (!file || !file.mime.startsWith('image/') || file.bytes > 64 * 1024 * 1024) throw new Error('此素材没有可读取的预览帧。');
  const bytes = await readFile(await confinedPackageFile(path.join(base, candidateId, 'files'), name));
  if (bytes.length !== file.bytes || hash(bytes) !== file.sha256) throw new Error('预览文件校验失败。');
  return { bytes, mime: file.mime };
}

export async function commitAssetPackages(root, manifest, input) {
  const request = packageCommitSchema.parse(input), requestHash = hash(stable({ selections: request.selections }));
  const previous = await readAssetPackageCommit(root, manifest, request.commandId);
  if (previous) {
    if (previous.requestHash !== requestHash) throw Object.assign(new Error('commandId 已用于不同的导入选择；请保留原请求或使用新命令。'), { status: 409 });
    return previous.result;
  }
  return withAssetPackageCommitLock(root, manifest, async ({ persistent, batchKey }) => {
    const replay = await readAssetPackageCommit(root, manifest, request.commandId);
    if (replay) {
      if (replay.requestHash !== requestHash) throw Object.assign(new Error('commandId 与原导入请求不一致。'), { status: 409 });
      return replay.result;
    }
    const { staging } = assetPackageDirectories(root, manifest), inspections = new Map(), selected = [], selectedIds = new Set();
    const existing = await listImportedAssets(root, manifest);
    for (const selection of request.selections) {
      const key = `${selection.inspectionId}:${selection.candidateId}`;
      if (selectedIds.has(key)) throw new Error('导入选择重复。');
      selectedIds.add(key);
      if (!inspections.has(selection.inspectionId)) {
        const base = path.join(staging, selection.inspectionId), inspection = await readPackageJson(await confinedPackageFile(base, 'inspection.json'));
        if (inspection.inspectionId !== selection.inspectionId || Date.parse(inspection.expiresAt) < Date.now()) throw new Error('检查记录已经过期，请重新选择素材包。');
        const original = await readFile(await confinedPackageFile(base, 'original.bin'));
        if (hash(original) !== inspection.packageHash || original.length !== inspection.bytes) throw new Error('上传原件在检查后发生变化。');
        inspections.set(selection.inspectionId, inspection);
      }
      const inspection = inspections.get(selection.inspectionId), value = structuredClone(inspection.candidates.find(candidate => candidate.id === selection.candidateId));
      if (!value || value.status === 'incomplete') throw new Error('所选素材不完整或不属于本次检查。');
      requireAssetKind(manifest, value.kind);
      const allowed = new Set(value.requiredParameters.map(parameter => parameter.key));
      for (const parameter of Object.keys(selection.parameters)) if (!allowed.has(parameter)) throw new Error(`此素材不需要补充 ${parameter}；请重新检查后提交。`);
      for (const required of value.requiredParameters) if (selection.parameters[required.key] === undefined) throw new Error(`${value.label}：请补充${required.label}。`);
      if (value.kind === 'animation') {
        Object.assign(value.metadata, selection.parameters);
        Object.assign(value.payload.animation, selection.parameters);
        if (!Number.isFinite(value.metadata.fps) || value.metadata.fps <= 0 || typeof value.metadata.loop !== 'boolean') throw new Error('动画需要明确的 FPS 和循环设置。');
      }
      if (value.kind === 'interactable' && selection.parameters.definitionIds) {
        const ids = selection.parameters.definitionIds;
        if (new Set(ids).size !== ids.length || ids.some(id => !value.objects.some(object => object.definitionId === id))) throw new Error('所选物件不属于此交互物项目。');
        value.metadata.definitionIds = ids;
        value.payload.project.definitionIds = ids;
      }
      value.contentHash = effectiveContentHash(value);
      const old = existing.find(record => record.identityKey === value.identityKey && record.contentHash === value.contentHash);
      if (old) {
        // A previously checked asset can change before a new command acquires the lock.
        if (!selected.some(item => item.record.id === old.id)) await verifyReusableAsset(root, manifest, old);
        selected.push({ record: old, reused: true });
      } else {
        const id = `imported:${hash(`${value.identityKey}:${value.contentHash}`).slice(0, 32)}`;
        const already = selected.find(item => item.record.id === id);
        if (already) { selected.push({ ...already, reused: true }); continue; }
        const now = new Date().toISOString();
        const record = { id, kind: value.kind, label: value.label, title: value.label, createdAt: now, updatedAt: now, sourceIdentity: value.sourceIdentity, sourceVersion: value.sourceVersion ?? null, identityKey: value.identityKey, contentHash: value.contentHash, provenance: { ...value.provenance, importedAt: now, filename: inspection.filename, packageHash: inspection.packageHash, sourceStatusIsUnverified: true }, metadata: value.metadata, payload: value.payload, files: value.files, storageBatchKey: batchKey(request.commandId), originalUpload: { path: `uploads/${inspection.packageHash}.bin`, sha256: inspection.packageHash, bytes: inspection.bytes, filename: inspection.filename }, trashed: false, engineValidated: false };
        selected.push({ record, inspectionId: selection.inspectionId, candidateId: selection.candidateId, reused: false });
      }
    }
    const batch = batchKey(request.commandId), transaction = path.join(persistent, '.pending', randomUUID()), final = path.join(persistent, 'batches', batch);
    await mkdir(transaction, { recursive: true });
    try {
      const newRecords = selected.filter((item, index) => !item.reused && selected.findIndex(other => other.record.id === item.record.id) === index);
      for (const item of newRecords) {
        const destination = path.join(transaction, 'assets', item.record.id.slice(9));
        await mkdir(path.join(destination, 'files'), { recursive: true });
        for (const file of item.record.files) {
          const source = await confinedPackageFile(path.join(staging, item.inspectionId, item.candidateId, 'files'), file.path);
          const bytes = await readFile(source);
          if (bytes.length !== file.bytes || hash(bytes) !== file.sha256) throw new Error('素材文件在检查后发生变化。');
          const target = path.join(destination, 'files', safeAssetPackagePath(file.path));
          await mkdir(path.dirname(target), { recursive: true });
          await writeFile(target, bytes, { flag: 'wx' });
        }
        await writeFile(path.join(destination, 'record.json'), JSON.stringify(item.record), { flag: 'wx' });
      }
      await mkdir(path.join(transaction, 'uploads'));
      const copied = new Set();
      for (const [id, inspection] of inspections) {
        if (copied.has(inspection.packageHash)) continue;
        copied.add(inspection.packageHash);
        await copyFile(await confinedPackageFile(path.join(staging, id), 'original.bin'), path.join(transaction, 'uploads', `${inspection.packageHash}.bin`));
      }
      const resultAssets = new Map();
      for (const item of selected) {
        const old = resultAssets.get(item.record.id);
        resultAssets.set(item.record.id, { id: item.record.id, kind: item.record.kind, label: item.record.label, reused: old ? old.reused && item.reused : item.reused, viewPath: `/assets?asset=${encodeURIComponent(item.record.id)}` });
      }
      const assets = [...resultAssets.values()];
      const result = { commandId: request.commandId, status: 'completed', assets, importedCount: newRecords.length, reusedCount: assets.filter(asset => asset.reused).length };
      await writeFile(path.join(transaction, 'commit.json'), JSON.stringify({ commandId: request.commandId, requestHash, status: 'completed', completedAt: new Date().toISOString(), records: newRecords.map(item => item.record.id), result }), { flag: 'wx' });
      await mkdir(path.dirname(final), { recursive: true });
      await publishPackageBatch(transaction, final);
      return result;
    } catch (error) { await rm(transaction, { recursive: true, force: true }); throw error; }
  });
}

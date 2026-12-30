import '../helpers/runtime-workspace.mjs';
import './object-animation.mjs';
import assert from 'node:assert/strict';
import { fixtureReconstruction } from '../game-engineering/measurement-fixture.mjs';
import fs, { mkdtemp, mkdir, readFile, writeFile, rm, readdir, utimes } from 'node:fs/promises';
import { syncBuiltinESMExports } from 'node:module';
import { deflateRawSync } from 'node:zlib';
import os from 'node:os';
import path from 'node:path';
import JSZip from 'jszip';
import sharp from 'sharp';
import { createProject, createObject } from '../../features/interactable-editor/contract.mjs';
import { buildGodotPackage } from '../../features/interactable-editor/godot-builder.mjs';
import { repositoryRoot } from '../../lib/workbench/runtime.mjs';
import { ASSET_PACKAGE_LIMITS } from '../../lib/workbench/asset-package-contract.mjs';
import { inspectAssetPackage, commitAssetPackages, readAssetPackagePreview, readAssetPackageCommit } from '../../lib/workbench/asset-packages.mjs';
import { assetPackageDirectories, assetPackageHash as sha, listImportedAssets, readImportedAsset, resolveImportedAssetFile, withAssetPackageCommitLock } from '../../lib/workbench/asset-packages-store.mjs';
import { readBoundedAssetZip } from '../../lib/workbench/asset-packages-zip.mjs';

const root = await mkdtemp(path.join(os.tmpdir(), 'forge-package-core-'));
const manifest = { workspace: { importedAssetDirectory: 'work/imported-assets', packageImportDirectory: 'work/asset-package-imports' } };
const png = await sharp({ create: { width: 16, height: 16, channels: 4, background: '#ab3478' } }).png().toBuffer();
const frame2 = await sharp({ create: { width: 16, height: 16, channels: 4, background: '#127fa4' } }).png().toBuffer();
const zipBytes = zip => zip.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
const inspect = (bytes, filename = 'fixture.zip') => inspectAssetPackage(root, manifest, { bytes, filename });
const commit = (inspected, commandId, parameters = {}) => commitAssetPackages(root, manifest, { commandId, selections: inspected.candidates.filter(item => item.status !== 'incomplete').map(item => ({ inspectionId: inspected.inspectionId, candidateId: item.id, parameters: parameters[item.kind] || {} })) });
try {
  assert.equal(ASSET_PACKAGE_LIMITS.containerExpandedBytes, ASSET_PACKAGE_LIMITS.uploadBytes);
  assert.equal(ASSET_PACKAGE_LIMITS.expandedBytes, 3 * 1024 * 1024 * 1024);
  assert(ASSET_PACKAGE_LIMITS.expandedBytes >= 4 * ASSET_PACKAGE_LIMITS.uploadBytes, 'bounded known nested duplication must fit current maximal downloads');
  const project = createProject();
  project.assets = [{ id: 'image', name: 'sprite.png', mime: 'image/png', source: `data:image/png;base64,${png.toString('base64')}` }];
  project.objects = [createObject('toggle'), createObject('pickup')];
  for (const object of project.objects) object.visual.assetId = 'image';
  const rawProject = Buffer.from(JSON.stringify(project));
  const archive = new JSZip();
  archive.file('character/角色-12345678/reference.png', png);
  archive.file('prop/物品-12345678/prop.png', png);
  archive.file('animation/动作-12345678/frames/frame_010.png', frame2);
  archive.file('animation/动作-12345678/frames/frame_002.png', png);
  archive.file('animation/动作-12345678/素材说明.txt', '播放速度：12 FPS\n');
  archive.file('interactable/开关-12345678/interactable-project.json', rawProject);
  archive.file('interactable/物件-23456789/interactable-project.json', rawProject);
  const broken = structuredClone(project); broken.assets[0].source = 'missing.png';
  archive.file('interactable/损坏-45678900/interactable-project.json', JSON.stringify(broken));
  const inspection = await inspect(await zipBytes(archive), 'forge-assets.zip');
  assert.equal(inspection.candidates.length, 5, 'repeated whole projects group once; broken group remains visible');
  assert.equal(inspection.candidates.filter(item => item.status === 'incomplete').length, 1);
  const animation = inspection.candidates.find(item => item.kind === 'animation');
  assert.equal(animation.metadata.fps, 12); assert.deepEqual(animation.requiredParameters.map(item => item.key), ['loop']);
  assert.deepEqual((await readAssetPackagePreview(root, manifest, { inspectionId: inspection.inspectionId, candidateId: animation.id, frame: 0 })).bytes, png);
  assert.deepEqual((await readAssetPackagePreview(root, manifest, { inspectionId: inspection.inspectionId, candidateId: animation.id, frame: 1 })).bytes, frame2);
  const object = inspection.candidates.find(item => item.kind === 'interactable' && item.status !== 'incomplete');
  assert.equal(object.objects.length, 2); assert.deepEqual(object.requiredParameters.map(item => item.key), ['definitionIds']);
  await assert.rejects(commit(inspection, 'missing-parameters'), /补充/);
  assert.equal((await listImportedAssets(root, manifest)).length, 0);
  const receipt = await commit(inspection, 'mixed', { animation: { loop: false }, interactable: { definitionIds: [project.objects[0].definitionId] } });
  assert.equal(receipt.importedCount, 4);
  const retainedTypes = { ...manifest, agentAssets: { assetCatalog: { disabledKinds: ['prop'] } } };
  const disabledInspection = await inspectAssetPackage(root, retainedTypes, { bytes: await zipBytes(archive), filename: 'disabled-types.zip' });
  assert(disabledInspection.candidates.filter(item => item.kind === 'prop').every(item => item.status === 'incomplete' && item.missing.some(message => message.includes('未启用'))));
  assert(disabledInspection.candidates.some(item => item.kind === 'interactable' && item.status !== 'incomplete'));
  const inspectedProp = inspection.candidates.find(item => item.kind === 'prop');
  await assert.rejects(commitAssetPackages(root, retainedTypes, { commandId: 'disabled-after-inspection', selections: [{ inspectionId: inspection.inspectionId, candidateId: inspectedProp.id }] }), /素材类型未启用/);
  assert.deepEqual(await commit(inspection, 'mixed', { animation: { loop: false }, interactable: { definitionIds: [project.objects[0].definitionId] } }), receipt);
  assert.deepEqual((await readAssetPackageCommit(root, manifest, 'mixed')).result, receipt);
  await assert.rejects(commit(inspection, 'mixed', { animation: { loop: true }, interactable: { definitionIds: [project.objects[0].definitionId] } }), /commandId/);
  const reused = await commit(inspection, 'mixed-again', { animation: { loop: false }, interactable: { definitionIds: [project.objects[0].definitionId] } });
  assert.equal(reused.importedCount, 0); assert.equal(reused.reusedCount, 4);
  for (const record of await listImportedAssets(root, manifest)) for (const file of record.files) assert.equal(sha(await readFile(await resolveImportedAssetFile(root, record, file.path, manifest))), file.sha256);
  const [firstAsset] = await listImportedAssets(root, manifest);
  const batchRoot = path.join(assetPackageDirectories(root, manifest).persistent, 'batches');
  const stray = path.join(batchRoot, '0'.repeat(64));
  const unknownAsset = 'imported:' + '0'.repeat(32);
  await writeFile(stray, 'An unrelated file, not a batch.');
  assert.deepEqual(await readImportedAsset(root, firstAsset.id, manifest), firstAsset);
  assert.deepEqual(await readImportedAsset(root, firstAsset.id, manifest, firstAsset.storageBatchKey), firstAsset);
  assert.equal(await readImportedAsset(root, unknownAsset, manifest), null);
  assert.equal((await listImportedAssets(root, manifest)).length, 4);
  await rm(stray);
  const vanishedBatch = path.join(batchRoot, '1'.repeat(64));
  await mkdir(vanishedBatch);
  await assert.rejects(readImportedAsset(root, unknownAsset, manifest), { code: 'ENOENT' });
  const realReadPath = fs.realpath;
  let vanished = false;
  fs.realpath = async (file, options) => {
    if (file === path.join(vanishedBatch, 'commit.json')) {
      await rm(vanishedBatch, { recursive: true });
      vanished = true;
    }
    return realReadPath(file, options);
  };
  syncBuiltinESMExports();
  try { assert.equal(await readImportedAsset(root, unknownAsset, manifest), null); }
  finally { fs.realpath = realReadPath; syncBuiltinESMExports(); }
  assert.equal(vanished, true);

  // Source wrappers restore one logical asset and retain original Godot bytes.
  const objectGodot = (await buildGodotPackage({ project }, { repositoryRoot })).bytes;
  {
    const value = await inspect(objectGodot, 'interactable-godot.zip');
    assert.equal(value.candidates.length, 1); assert.equal(value.candidates[0].kind, 'interactable');
    assert.notEqual(value.candidates[0].status, 'incomplete', JSON.stringify(value));
    await commit(value, 'interactable-godot', { interactable: { definitionIds: project.objects.map(item => item.definitionId) } });
    const record = (await listImportedAssets(root, manifest)).find(item => item.provenance.packageHash === sha(objectGodot));
    assert.deepEqual(await readFile(await resolveImportedAssetFile(root, record, record.payload.godotPath, manifest)), objectGodot);
  }
  const sheet = await sharp({ create: { width: 32, height: 16, channels: 4, background: '#00000000' } }).composite([{ input: png, left: 0, top: 0 }, { input: frame2, left: 16, top: 0 }]).png().toBuffer();
  const exportContract = { format: 'sprite-pipeline-godot', version: 1, animation: 'hit', frame_count: 2, fps: 9, loop: false, source_region_px: [[16, 0, 16, 16], [0, 0, 16, 16]], cell_size: [16, 16], anchor: [7, 14], source_facing: 'left', visual_offset: [1, -6], sheet_sha256: sha(sheet), job_id: 'job', candidate_index: 3 };
  const godotAnimation = await zipBytes(new JSZip().file('forge_sprites/job/export.json', JSON.stringify(exportContract)).file('forge_sprites/job/sprite-sheet.png', sheet).file('forge_sprites/job/sprite_frames.tres', 'read-only'));
  const exported = await inspect(godotAnimation, 'animation-godot.zip');
  assert.equal(exported.candidates[0].kind, 'animation'); assert.equal(exported.candidates[0].metadata.loop, false);
  assert.deepEqual(exported.candidates[0].metadata.anchor, [7, 14]);
  const recoveredFrame = (await readAssetPackagePreview(root, manifest, { inspectionId: exported.inspectionId, candidateId: exported.candidates[0].id, frame: 0 })).bytes;
  assert.deepEqual(await sharp(recoveredFrame).raw().toBuffer(), await sharp(frame2).raw().toBuffer());
  await commit(exported, 'godot-animation');

  const rawWithExport = new JSZip();
  const animationFiles = [
    ['animation/source/frames/frame_000.png', png, 'frame', 'image/png'],
    ['animation/source/frames/frame_001.png', frame2, 'frame', 'image/png'],
    ['animation/source/godot/sprite-frames.zip', godotAnimation, 'godot', 'application/zip'],
  ];
  for (const [name, data] of animationFiles) rawWithExport.file(name, data);
  const rawManifest = { format: 'forge-asset-archive', version: 1, packageId: 'raw-and-export', exportedAt: new Date().toISOString(), entries: [{ key: 'animation', kind: 'animation', title: '两个播放表示', sourceIdentity: { assetId: 'animation:job:3', origin: 'sprite-pipeline' }, metadata: { fps: 12, loop: true, candidateIndex: 3, jobId: 'job', frameOrder: animationFiles.slice(0, 2).map(([name]) => name) }, files: animationFiles.map(([name, data, fileRole, fileMime]) => ({ path: name, role: fileRole, mime: fileMime, bytes: data.length, sha256: sha(data) })) }] };
  rawWithExport.file('forge-assets.json', JSON.stringify(rawManifest));
  const representations = await inspect(await zipBytes(rawWithExport));
  assert.equal(representations.candidates[0].metadata.fps, 12);
  assert.equal(representations.candidates[0].metadata.loop, true);
  assert.equal(representations.candidates[0].metadata.animationRepresentations.find(item => item.representation === 'sheet').fps, 9);
  assert.equal(representations.candidates[0].metadata.animationRepresentations.find(item => item.representation === 'sheet').loop, false);
  rawManifest.entries[0].metadata.candidateIndex = 4;
  rawWithExport.file('forge-assets.json', JSON.stringify(rawManifest));
  const mismatch = await inspect(await zipBytes(rawWithExport));
  assert(mismatch.candidates[0].warnings.some(message => message.includes('不同作业或候选')));
  await commit(mismatch, 'candidate-mismatch');
  const mismatchedRecord = (await listImportedAssets(root, manifest)).find(item => item.metadata.candidateIndex === 4);
  assert.equal(mismatchedRecord.payload.godotPath, undefined, 'different candidate export is an inert attachment');
  assert.equal(mismatchedRecord.files.find(file => file.path === 'godot/sprite-frames.zip').role, 'attachment');

  const manifestZip = new JSZip();
  manifestZip.file('prop/same/prop.png', png);
  const newManifest = { format: 'forge-asset-archive', version: 1, packageId: 'fixed', exportedAt: new Date().toISOString(), entries: [{ key: 'prop', kind: 'prop', title: 'same', sourceIdentity: { assetId: 'remote:prop', origin: 'remote' }, metadata: {}, files: [{ path: 'prop/same/prop.png', role: 'image', mime: 'image/png', bytes: png.length, sha256: sha(png) }] }] };
  manifestZip.file('forge-assets.json', JSON.stringify(newManifest));
  const manifestInspection = await inspect(await zipBytes(manifestZip));
  const otherInspection = await inspect(await zipBytes(manifestZip));
  const duplicateSelection = await commitAssetPackages(root, manifest, { commandId: 'duplicate-new', selections: [manifestInspection, otherInspection].map(item => ({ inspectionId: item.inspectionId, candidateId: item.candidates[0].id })) });
  assert.equal(duplicateSelection.importedCount, 1); assert.equal(duplicateSelection.reusedCount, 0);
  const exact = await inspect(await zipBytes(manifestZip)); assert.equal(exact.candidates[0].duplicate.exact, true);
  const reusedReceipt = await commit(exact, 'valid-reuse');
  assert.equal(reusedReceipt.reusedCount, 1);
  const original = await readImportedAsset(root, reusedReceipt.assets[0].id, manifest);
  const oldFile = await resolveImportedAssetFile(root, original, 'prop.png', manifest);
  const damaged = Buffer.from(png);
  damaged[damaged.length - 1] ^= 1;
  await writeFile(oldFile, damaged); // Same length as the source, after a successful inspection.
  assert.deepEqual(await commit(exact, 'valid-reuse'), reusedReceipt);
  await assert.rejects(commit(exact, 'corrupt-reuse'), /same.*prop\.png.*还原/);
  assert.equal(await readAssetPackageCommit(root, manifest, 'corrupt-reuse'), null);
  assert.deepEqual(await readFile(oldFile), damaged);
  const damagedCandidate = (await inspect(await zipBytes(manifestZip))).candidates[0];
  assert.equal(damagedCandidate.status, 'incomplete');
  assert.equal(damagedCandidate.duplicate, undefined);
  assert.match(damagedCandidate.missing.join(' '), /same.*prop\.png.*还原/);
  await fs.rename(oldFile, oldFile + '.damaged');
  await assert.rejects(commit(exact, 'missing-reuse'), /same.*prop\.png.*还原/);
  assert.deepEqual(await readFile(oldFile + '.damaged'), damaged);
  await writeFile(oldFile, png, { flag: 'wx' });
  assert.equal((await commit(exact, 'corrupt-reuse')).reusedCount, 1);
  newManifest.entries[0].files[0].sha256 = '0'.repeat(64);
  manifestZip.file('forge-assets.json', JSON.stringify(newManifest));
  assert.equal((await inspect(await zipBytes(manifestZip))).candidates[0].status, 'incomplete');
  manifestZip.file('forge-assets.json', '{broken');
  await assert.rejects(inspect(await zipBytes(manifestZip)), /JSON/);

  await assert.rejects(inspect(await zipBytes(new JSZip().file('../escape.png', png))), /路径/);
  const symlink = new JSZip().file('link', 'outside', { unixPermissions: 0o120777 });
  await assert.rejects(inspect(await symlink.generateAsync({ type: 'nodebuffer', platform: 'UNIX' })), /链接/);
  const duplicateZip = Buffer.from(await zipBytes(new JSZip().file('one.png', png).file('two.png', frame2)));
  for (let i = 0; i <= duplicateZip.length - 7; i++) if (duplicateZip.toString('ascii', i, i + 7) === 'two.png') duplicateZip.write('one.png', i, 'ascii');
  assert.throws(() => readBoundedAssetZip(duplicateZip), /重名/);
  const corrupted = Buffer.from(await zipBytes(new JSZip().file('file.txt', 'content')));
  corrupted[38] ^= 1;
  assert.throws(() => readBoundedAssetZip(corrupted), /校验|解压/);

  // JSZip stores directories without compression. Construct a DEFLATE entry
  // with the same zero-length declaration produced by Python's zipfile.
  async function directoryZip(encoded, crc = 0) {
    const zip = new JSZip().file('actor_', encoded).file('actor/frame.png', png, { createFolders: false });
    const bytes = await zip.generateAsync({ type: 'nodebuffer', compression: 'STORE' });
    const central = bytes.readUInt32LE(bytes.length - 6);
    for (const [header, name] of [[8, 30], [central + 10, central + 46]]) {
      bytes.write('actor/', name);
      bytes.writeUInt16LE(8, header);
      bytes.writeUInt32LE(crc, header + 6);
      bytes.writeUInt32LE(0, header + 14);
    }
    return bytes;
  }
  const emptyDirectory = deflateRawSync(Buffer.alloc(0));
  const members = readBoundedAssetZip(await directoryZip(emptyDirectory));
  assert.deepEqual([...members.keys()], ['actor/frame.png']);
  assert.deepEqual(members.get('actor/frame.png'), png);
  for (const bytes of [
    await directoryZip(emptyDirectory, 1),
    await directoryZip(deflateRawSync(Buffer.from('x'))),
    await directoryZip(Buffer.concat([emptyDirectory, Buffer.from('x')])),
    await directoryZip(emptyDirectory.subarray(0, 1)),
  ]) assert.throws(() => readBoundedAssetZip(bytes), /目录|校验|解压/);

  // Re-check all staged hashes before the atomic publication.
  const tamper = await inspect(png, 'tamper.png');
  const directories = assetPackageDirectories(root, manifest);
  const stagedFile = path.join(directories.staging, tamper.inspectionId, tamper.candidates[0].id, 'files', 'tamper.png');
  await writeFile(stagedFile, frame2);
  const before = (await listImportedAssets(root, manifest)).length;
  await assert.rejects(commit(tamper, 'tampered'), /变化/);
  assert.equal((await listImportedAssets(root, manifest)).length, before);
  assert.equal(await readAssetPackageCommit(root, manifest, 'tampered'), null);
  assert.equal((await readdir(path.join(directories.persistent, '.pending'))).length, 0);
  const lock = path.join(directories.persistent, '.commit-lock');
  const legacyOwner = path.join(lock, 'owner.json');
  const recover = () => withAssetPackageCommitLock(root, manifest, async () => 'recovered');
  await mkdir(path.join(lock, 'recovery'), { recursive: true });
  await writeFile(legacyOwner, JSON.stringify({ pid: 2147483647, token: 'dead' }));
  assert.equal(await recover(), 'recovered', 'an abandoned legacy recovery election cannot block a dead owner');
  await mkdir(lock);
  await writeFile(legacyOwner, '{"pid":');
  const stale = new Date(Date.now() - 20000);
  await utimes(legacyOwner, stale, stale);
  assert.equal(await recover(), 'recovered', 'a stale partial legacy owner can be reclaimed');

  const realWriteFile = fs.writeFile;
  fs.writeFile = async (file, value, options) => {
    if (path.basename(path.dirname(file)).startsWith('.commit-lock-') || file === legacyOwner) {
      await realWriteFile(file, '{"pid":', options);
      throw Object.assign(new Error('partial owner write'), { code: 'EIO' });
    }
    return realWriteFile(file, value, options);
  };
  syncBuiltinESMExports();
  try { await assert.rejects(recover(), { code: 'EIO' }); }
  finally { fs.writeFile = realWriteFile; syncBuiltinESMExports(); }
  assert.equal(await recover(), 'recovered', 'a partial owner write never publishes the lock');
  assert.ok(!(await readdir(directories.persistent)).some(name => name.startsWith('.commit-lock')));

  if (process.platform === 'win32') {
    const retry = await inspect(frame2, 'sharing-retry.png');
    const realRename = fs.rename;
    let publications = 0;
    fs.rename = async (source, destination) => {
      if (path.basename(path.dirname(source)) === '.pending' && publications++ === 0)
        throw Object.assign(new Error('temporary sharing violation'), { code: 'EPERM' });
      return realRename(source, destination);
    };
    syncBuiltinESMExports();
    try { assert.equal((await commit(retry, 'sharing-retry')).status, 'completed'); }
    finally { fs.rename = realRename; syncBuiltinESMExports(); }
    assert.equal(publications, 2);
    assert.equal((await readAssetPackageCommit(root, manifest, 'sharing-retry')).commandId, 'sharing-retry');
  }

  let releaseHolder, enterHolder;
  const entered = new Promise(resolve => { enterHolder = resolve; });
  const held = new Promise(resolve => { releaseHolder = resolve; });
  const holder = withAssetPackageCommitLock(root, manifest, async () => { enterHolder(); await held; });
  await entered;
  const events = [];
  const ownerNames = await readdir(lock);
  const waiter = withAssetPackageCommitLock(root, manifest, async () => { events.push('waiter acquired'); });
  try {
    await new Promise(resolve => setTimeout(resolve, 70));
    assert.deepEqual(await readdir(lock), ownerNames, 'a live owner keeps its lock while another writer waits');
    assert.deepEqual(events, []);
  } finally { releaseHolder(); await Promise.all([holder, waiter]); }
  assert.deepEqual(events, ['waiter acquired']);

  // Event package contract with optional raw_observed_comparator
  const gifBytes = await sharp({ create: { width: 16, height: 16, channels: 4, background: '#ab3478' } }).gif().toBuffer();
  const innerZip = new JSZip();
  const roleEntries = {};
  for (const role of ['actor', 'prop', 'merged', 'raw_observed']) {
    innerZip.file(`${role}/frames/0001.png`, png, { createFolders: false });
    innerZip.file(`${role}/spritesheet.png`, png, { createFolders: false });
    innerZip.file(`${role}/preview.gif`, gifBytes, { createFolders: false });
    const roleManifest = Buffer.from(JSON.stringify({
      format: 'coip-role-playback-v1',
      role,
      width: 16,
      height: 16,
      fps: 8,
      frames: [{ path: 'frames/0001.png', sha256: sha(png) }],
      spritesheet: { path: 'spritesheet.png', sha256: sha(png) },
      preview: { path: 'preview.gif', sha256: sha(gifBytes) },
    }));
    innerZip.file(`${role}/manifest.json`, roleManifest, { createFolders: false });
    roleEntries[role] = { path: `${role}/manifest.json`, sha256: sha(roleManifest) };
  }
  innerZip.file('uncertainty/0001.png', png, { createFolders: false });
  innerZip.file('prop-terminal.png', png, { createFolders: false });
  innerZip.file('sweep.png', png, { createFolders: false });
  const stageJson = Buffer.from(JSON.stringify({
    size: [16, 16],
    fps: 8,
    source_indices: [0],
    pts_seconds: [0],
    actor_origin_start: [0, 0],
    actor_origin_end: [0, 0],
    actor_delta: [0, 0],
    sweep: { path: 'sweep.png', sha256: sha(png) },
  }));
  innerZip.file('stage.json', stageJson);
  innerZip.file('manifest.json', Buffer.from(JSON.stringify({
    format: 'coip-dual-track-v1',
    verdict: 'PASS_DUAL_TRACK',
    applied_to_measured_tracks: false,
    merged_source: 'recomposited_dual_tracks',
    F_A: roleEntries.actor,
    F_P: roleEntries.prop,
    merged_comparator: roleEntries.merged,
    raw_observed_comparator: roleEntries.raw_observed,
    uncertainty: [{ path: 'uncertainty/0001.png', sha256: sha(png) }],
    P_S1: { path: 'prop-terminal.png', sha256: sha(png) },
    S: { path: 'stage.json', sha256: sha(stageJson) },
  })));
  const dualTrackZip = await zipBytes(innerZip);
  const measurementsJson = Buffer.from(JSON.stringify({
    applied_to_measured_tracks: false,
    accounts: { Pre_Calibration: [], Post_L1: [], after_local_repair: [] },
    reasons: [],
  }));
  const outerEventZip = new JSZip();
  const evPrefix = 'event/raw-comparator-event-12345678/';
  const evOuterFiles = [
    ['dual-track.zip', dualTrackZip, 'package', 'application/zip'],
    ['preview.gif', gifBytes, 'preview', 'image/gif'],
    ['measurements.json', measurementsJson, 'measurements', 'application/json'],
    ['actor-start.png', png, 'anchor', 'image/png'],
    ['actor-end.png', png, 'anchor', 'image/png'],
    ['prop-start.png', png, 'anchor', 'image/png'],
    ['prop-end.png', png, 'anchor', 'image/png'],
  ];
  for (const [name, data] of evOuterFiles) outerEventZip.file(evPrefix + name, data);
  outerEventZip.file('forge-assets.json', Buffer.from(JSON.stringify({
    format: 'forge-asset-archive',
    version: 1,
    packageId: 'pkg-event-raw-comparator',
    exportedAt: '2026-12-10T00:00:00Z',
    entries: [{
      key: 'event/raw-comparator-event-12345678',
      kind: 'event',
      title: 'raw-comparator-event',
      files: evOuterFiles.map(([name, data, role, mime]) => ({
        path: evPrefix + name,
        role,
        bytes: data.length,
        mime,
        sha256: sha(data),
      })),
    }],
  })));
  const inspectedEvent = await inspect(await zipBytes(outerEventZip), 'raw-comparator-event.zip');
  assert.equal(inspectedEvent.candidates.length, 1);
  assert.equal(inspectedEvent.candidates[0].kind, 'event');
  assert.equal(inspectedEvent.candidates[0].status, 'material');
  assert.equal(inspectedEvent.candidates[0].metadata.verdict, 'PASS_DUAL_TRACK');

  const legacy = JSON.parse(await innerZip.file('manifest.json').async('string'));
  const explicit = {
    ...legacy, dual_tracks_playable: true, actor_track_status: 'playable', prop_track_status: 'playable',
    uncertainty_semantics: 'ownership_audit_only', terminal_requires_actor_restore: true,
  };
  // Rehash outer members for each variant to exercise semantic checks, not checksum rejection.
  const fixture = await zipBytes(outerEventZip);
  async function inspectCapabilities(flags, measurementPatch = {}, coverage) {
    const outer = await JSZip.loadAsync(fixture);
    const outerManifest = JSON.parse(await outer.file('forge-assets.json').async('string'));
    const inner = await JSZip.loadAsync(dualTrackZip);
    if (coverage) {
      const stage = JSON.parse(stageJson);
      stage.sweep_regions = { observed: 'sweep' };
      for (const [id, value] of Object.entries(coverage)) {
        const file = 'sweep-' + id + '.png';
        const bytes = await sharp(Buffer.alloc(16 * 16, value), {
          raw: { width: 16, height: 16, channels: 1 },
        }).toColourspace('b-w').png().toBuffer();
        inner.file(file, bytes);
        stage.sweep_regions[id] = { path: file, sha256: sha(bytes) };
      }
      const encoded = Buffer.from(JSON.stringify(stage));
      inner.file("stage.json", encoded);
      flags = { ...flags, S: { ...flags.S, sha256: sha(encoded) } };
    }
    inner.file('manifest.json', JSON.stringify(flags));
    const score = { ...JSON.parse(measurementsJson), ...measurementPatch };
    for (const [name, data] of [['dual-track.zip', await zipBytes(inner)],
      ['measurements.json', Buffer.from(JSON.stringify(score))]]) {
      outer.file(evPrefix + name, data);
      const ref = outerManifest.entries[0].files.find(f => f.path === evPrefix + name);
      ref.bytes = data.length;
      ref.sha256 = sha(data);
    }
    outer.file('forge-assets.json', JSON.stringify(outerManifest));
    return (await inspect(await zipBytes(outer), 'track-capability-check.zip')).candidates[0];
  }
  assert.equal((await inspectCapabilities(explicit)).metadata.dual_tracks_playable, true);
  assert.equal((await inspectCapabilities(explicit, {}, {clean_native: 0, playback: 255})).status, 'material');
  for (const masks of [{clean_native: 255, playback: 0}, {clean_native: 1, playback: 255}, {playback: 255}]) {
    assert.notEqual((await inspectCapabilities(explicit, {}, masks))?.status, 'material');
  }
  for (const bad of [{ dual_tracks_playable: false }, { actor_track_status: 'diagnostic_only' },
      { prop_track_status: 'empty_placeholder' }, { uncertainty_semantics: 'subtract' },
      { terminal_requires_actor_restore: false }]) {
    assert.notEqual((await inspectCapabilities({ ...explicit, ...bad }))?.status, 'material');
  }
  const diagnostic = { version: 1, mode: 'shadow', status: 'experimental', source_indices: [0],
    applied_to_measured_tracks: false, applied_to_playback: false, synchronization: { action: 'review' } };
  const withDiagnostic = (fields) => ({ interaction_quality: { applied_to_measured_tracks: false,
    interruption: { ...diagnostic, ...fields } } });
  assert.equal((await inspectCapabilities(explicit, withDiagnostic({}))).status, 'material');
  const parametric = { delivered_prop_mode: 'parametric', applied_to_measured_tracks: false };
  const syncDiagnostic = (action, source_indices) => withDiagnostic({
    source_indices, synchronization: { action }, branch: 'parametric', replay: { retained_mpx: 0 },
  });
  for (const action of ['direct', 'ask']) {
    const patch = { ...syncDiagnostic(action, [0]), kinematic_reconstruction: parametric };
    assert.equal((await inspectCapabilities(explicit, patch)).status, 'material');
  }
  for (const patch of [{ interaction_quality: { applied_to_measured_tracks: true } },
      withDiagnostic({ source_indices: [2] }), withDiagnostic({ applied_to_playback: true }),
      withDiagnostic({ source_indices: [JSON.rawJSON('0e0')] }), withDiagnostic({ version: JSON.rawJSON('1.0') }),
      withDiagnostic({ replay: [] }),
      withDiagnostic({ synchronization: { action: 'direct' } }),
      withDiagnostic({ replay: { source_indices: [3] } }),
      { interaction_quality: { applied_to_measured_tracks: false, source_indices: [99] } },
      { kinematic_reconstruction: { applied_to_measured_tracks: false, package_verdict: 'FALLBACK_MERGED' } }]) {
    assert.notEqual((await inspectCapabilities(explicit, patch))?.status, 'material');
  }

  // Negative check: kinematic_reconstruction.applied_to_measured_tracks=true must fail event validation
  const badMeasZip = new JSZip();
  const badMeasurements = Buffer.from(JSON.stringify({
    applied_to_measured_tracks: false,
    accounts: { Pre_Calibration: [], Post_L1: [], after_local_repair: [] },
    reasons: [],
    kinematic_reconstruction: { applied_to_measured_tracks: true },
  }));
  const badOuterFiles = evOuterFiles.map(([name, data, role, mime]) =>
    name === 'measurements.json' ? [name, badMeasurements, role, mime] : [name, data, role, mime],
  );
  for (const [name, data] of badOuterFiles) badMeasZip.file(evPrefix + name, data);
  badMeasZip.file('forge-assets.json', Buffer.from(JSON.stringify({
    format: 'forge-asset-archive',
    version: 1,
    packageId: 'pkg-event-bad-kr',
    exportedAt: '2026-12-10T00:00:00Z',
    entries: [{
      key: 'event/raw-comparator-event-12345678',
      kind: 'event',
      title: 'bad-kr-event',
      files: badOuterFiles.map(([name, data, role, mime]) => ({
        path: evPrefix + name,
        role,
        bytes: data.length,
        mime,
        sha256: sha(data),
      })),
    }],
  })));
  const inspectedBadKr = await inspect(await zipBytes(badMeasZip), 'bad-kr-event.zip');
  assert.notEqual(inspectedBadKr.candidates[0]?.status, 'material');

  // coip-dual-track-v2 validation (2s fixture [4,6,5,8,7,5,6,7] @ 24 Hz, total_ticks=48) + malformed rejections
  async function buildV2OuterEvent({
    verdict = 'PASS_DUAL_TRACK',
    clockVersion = 1,
    baseHz = 24,
    totalTicks = 48,
    holdTicks = [4, 6, 5, 8, 7, 5, 6, 7],
    frameDurations = [4, 6, 5, 8, 7, 5, 6, 7],
    stageFps = 24,
    roleClockOverride = null,
    roleFormatOverride = null,
    omitExplicitCapabilities = false,
    format = 'coip-dual-track-v2',
    roleFormat = 'coip-role-playback-v2',
    sourceIndices = null,
    ptsSeconds = null,
    stagePatch = {},
    measurementPatch = {},
    mutate = () => {},
    previewGifBytes = gifBytes,
    sheetOverride = null,
    firstFrame = png,
  } = {}) {
    const count = holdTicks.length;
    const realSheet = await sharp({ create: { width: 16 * count, height: 16, channels: 4, background: '#00000000' } })
      .composite(Array.from({ length: count }, (_, i) => ({ input: i % 2 === 0 ? png : frame2, left: i * 16, top: 0 })))
      .png()
      .toBuffer();
    const sheetBytes = sheetOverride ?? realSheet;
    const inner = new JSZip();
    const roleRefs = {};
    for (const role of ['actor', 'prop', 'merged']) {
      const frames = [];
      for (let i = 0; i < count; i++) {
        const frameBytes = i === 0 ? firstFrame : i % 2 === 0 ? png : frame2;
        const rel = `frames/${String(i + 1).padStart(4, '0')}.png`;
        inner.file(`${role}/${rel}`, frameBytes, { createFolders: false });
        frames.push({ path: rel, sha256: sha(frameBytes) });
      }
      inner.file(`${role}/spritesheet.png`, sheetBytes, { createFolders: false });
      inner.file(`${role}/preview.gif`, previewGifBytes, { createFolders: false });
      const roleClock = roleClockOverride?.[role] ?? {
        clock_version: clockVersion,
        base_hz: baseHz,
        total_ticks: totalTicks,
        hold_ticks: holdTicks,
        frame_durations: frameDurations,
      };
      const rm = Buffer.from(JSON.stringify({
        format: roleFormatOverride?.[role] ?? roleFormat,
        role,
        width: 16,
        height: 16,
        fps: stageFps,
        ...(format === 'coip-dual-track-v2' || roleClockOverride?.[role] ? roleClock : {}),
        frames,
        spritesheet: { path: 'spritesheet.png', sha256: sha(sheetBytes) },
        preview: { path: 'preview.gif', sha256: sha(previewGifBytes) },
      }));
      inner.file(`${role}/manifest.json`, rm, { createFolders: false });
      roleRefs[role] = { path: `${role}/manifest.json`, sha256: sha(rm) };
    }
    const uncertainty = [];
    for (let i = 0; i < count; i++) {
      const rel = `uncertainty/${String(i + 1).padStart(4, '0')}.png`;
      inner.file(rel, png, { createFolders: false });
      uncertainty.push({ path: rel, sha256: sha(png) });
    }
    inner.file('prop-terminal.png', frame2, { createFolders: false });
    inner.file('sweep.png', png, { createFolders: false });
    const stageObj = {
      size: [16, 16],
      fps: stageFps,
      source_indices: sourceIndices ?? Array.from({ length: count }, (_, i) => i * 6),
      pts_seconds: ptsSeconds ?? Array.from({ length: count }, (_, i) => (i * 6) / 24),
      actor_origin_start: [0, 0],
      actor_origin_end: [8, -4],
      actor_delta: [8, -4],
      sweep: { path: 'sweep.png', sha256: sha(png) },
      clock_version: clockVersion,
      base_hz: baseHz,
      total_ticks: totalTicks,
      hold_ticks: holdTicks,
      frame_durations: frameDurations,
    };
    const stageBuf = Buffer.from(JSON.stringify({ ...stageObj, ...stagePatch }));
    inner.file('stage.json', stageBuf, { createFolders: false });
    const isPass = verdict === 'PASS_DUAL_TRACK';
    const manifestObj = {
      format,
      verdict,
      applied_to_measured_tracks: false,
      merged_source: isPass ? 'recomposited_dual_tracks' : 'purified_merged_fallback',
      clock_version: clockVersion,
      base_hz: baseHz,
      total_ticks: totalTicks,
      hold_ticks: holdTicks,
      frame_durations: frameDurations,
      F_A: roleRefs.actor,
      F_P: roleRefs.prop,
      merged_comparator: roleRefs.merged,
      uncertainty,
      P_S1: { path: 'prop-terminal.png', sha256: sha(frame2) },
      S: { path: 'stage.json', sha256: sha(stageBuf) },
      ...(omitExplicitCapabilities ? {} : {
        dual_tracks_playable: isPass,
        actor_track_status: isPass ? 'playable' : 'diagnostic_only',
        prop_track_status: isPass ? 'playable' : 'diagnostic_only',
        uncertainty_semantics: 'ownership_audit_only',
        terminal_requires_actor_restore: true,
      }),
    };
    const kr = fixtureReconstruction(stageObj, verdict);
    mutate(kr, manifestObj);
    inner.file('manifest.json', Buffer.from(JSON.stringify(manifestObj)), { createFolders: false });
    const innerBytes = await zipBytes(inner);
    const measBuf = Buffer.from(JSON.stringify({
      applied_to_measured_tracks: false,
      accounts: { Pre_Calibration: [], Post_L1: [], after_local_repair: [] },
      reasons: isPass ? [] : ['endpoint silhouette IoU below 0.88'],
      kinematic_reconstruction: kr,
      ...measurementPatch,
    }));
    const prefix = 'event/v2-event-12345678/';
    const outerFiles = [
      ['dual-track.zip', innerBytes, 'package', 'application/zip'],
      ['preview.gif', previewGifBytes, 'preview', 'image/gif'],
      ['measurements.json', measBuf, 'measurements', 'application/json'],
      ['actor-start.png', png, 'anchor', 'image/png'],
      ['actor-end.png', png, 'anchor', 'image/png'],
      ['prop-start.png', png, 'anchor', 'image/png'],
      ['prop-end.png', frame2, 'anchor', 'image/png'],
    ];
    const outer = new JSZip();
    for (const [name, data] of outerFiles) outer.file(prefix + name, data, { createFolders: false });
    outer.file('forge-assets.json', Buffer.from(JSON.stringify({
      format: 'forge-asset-archive',
      version: 1,
      packageId: 'pkg-event-v2',
      exportedAt: '2026-12-22T00:00:00Z',
      entries: [{
        key: 'event/v2-event-12345678',
        kind: 'event',
        title: 'v2-event',
        files: outerFiles.map(([name, data, fileRole, fileMime]) => ({
          path: prefix + name,
          role: fileRole,
          bytes: data.length,
          mime: fileMime,
          sha256: sha(data),
        })),
      }],
    })), { createFolders: false });
    return (await inspect(await zipBytes(outer), 'v2-event.zip')).candidates[0];
  }

  const v2Pass = await buildV2OuterEvent();
  assert.equal(v2Pass.kind, 'event');
  assert.equal(v2Pass.status, 'material');
  assert.equal(v2Pass.metadata.format, 'coip-dual-track-v2');
  assert.equal(v2Pass.metadata.clock_version, 1);
  assert.equal(v2Pass.metadata.base_hz, 24);
  assert.equal(v2Pass.metadata.total_ticks, 48);
  assert.deepEqual(v2Pass.metadata.hold_ticks, [4, 6, 5, 8, 7, 5, 6, 7]);
  assert.deepEqual(v2Pass.metadata.frame_durations, [4, 6, 5, 8, 7, 5, 6, 7]);

  const v2Fallback = await buildV2OuterEvent({ verdict: 'FALLBACK_MERGED' });
  assert.equal(v2Fallback.status, 'material');
  assert.equal(v2Fallback.metadata.verdict, 'FALLBACK_MERGED');
  assert.equal(v2Fallback.metadata.dual_tracks_playable, false);

  // JSON.stringify would otherwise normalize integer-valued floats before validation.
  const animated = await sharp([png, frame2], { join: { animated: true } }).gif().toBuffer();
  const corruptGif = Buffer.from(animated);
  corruptGif.subarray(-10, -2).fill(0xff); // Break only the second image's LZW data, preserving the trailer.
  assert.equal((await sharp(corruptGif, { animated: true }).metadata()).pages, 2);
  const floating = await buildV2OuterEvent({
    stageFps: JSON.rawJSON('24.0'),
    stagePatch: { pts_seconds: [JSON.rawJSON('0e0'), .25, .5, .75, 1, 1.25, 1.5, 1.75] },
    mutate: kr => { kr.sampling.exposure_sheet.pts_seconds = [0, .25, .5, .75, 1, 1.25, 1.5, 1.75]; },
    measurementPatch: {
      ...withDiagnostic({ source_indices: [0, 6, 12, 18, 24, 30, 36, 42], reason: 'unsupported_clock' }),
      diagnostics: { total_ticks: JSON.rawJSON('48.0'), sample: [0.125] },
    },
    previewGifBytes: animated,
  });
  assert.equal(floating.status, 'material', JSON.stringify(floating.missing));
  const wrongSheet = await sharp(png).resize(128, 16).jpeg().toBuffer();
  const rejectedCases = [
    ...['direct', 'ask'].map(action => ({ label: `v2 interruption ${action}`, opts: {
      mutate: kr => Object.assign(kr, parametric),
      measurementPatch: syncDiagnostic(action, [0, 6, 12, 18, 24, 30, 36, 42]),
    } })),
    { label: 'contradictory exposure timestamps', opts: { mutate: kr => {
      kr.sampling.exposure_sheet.pts_seconds = [0, .25, .5, .75, 1, 1.25, 1.5, 2];
    } } },
    { label: 'boolean timestamp', opts: { mutate: (_, m) => { m.pts_seconds = [false, .25, .5, .75, 1, 1.25, 1.5, 1.75]; } } },
    { label: 'three-dimensional stage', opts: { stagePatch: { size: [16, 16, 1] } } },
    { label: 'float stage size', opts: { stagePatch: { size: [16, JSON.rawJSON('16.0')] } } },
    { label: 'float source index', opts: { stagePatch: { source_indices: [0, JSON.rawJSON('6e0'), 12, 18, 24, 30, 36, 42] } } },
    { label: 'float hold', opts: { stagePatch: { hold_ticks: [JSON.rawJSON('4.0'), 6, 5, 8, 7, 5, 6, 7] } } },
    { label: 'float manifest clock', opts: { mutate: (_, m) => { m.base_hz = JSON.rawJSON('2.4e1'); } } },
    { label: 'float role duration', opts: { roleClockOverride: { actor: {
      clock_version: 1, base_hz: 24, total_ticks: 48, hold_ticks: v2Pass.metadata.hold_ticks,
      frame_durations: [4, 6, 5, 8, 7, 5, 6, JSON.rawJSON('7.0')],
    } } } },
    { label: 'float measurement boundary', opts: { mutate: kr => { kr.temporal_rd.boundaries_ticks[0] = JSON.rawJSON('0.0'); } } },
    { label: 'GIF in place of frame PNG', opts: { firstFrame: gifBytes } },
    { label: 'JPEG in place of sheet PNG', opts: { sheetOverride: wrongSheet } },
    { label: 'GIF missing trailer', opts: { previewGifBytes: animated.subarray(0, -1) } },
    { label: 'corrupt second GIF image', opts: { previewGifBytes: corruptGif } },
    { label: 'fake 6-byte GIF89a', opts: { previewGifBytes: Buffer.from('GIF89a') } },
    { label: 'undersized 1-frame spritesheet', opts: { sheetOverride: png } },
    { label: 'missing merged_source', opts: { mutate: (_, m) => { delete m.merged_source; } } },
    { label: 'legacy merged_source', opts: { mutate: (_, m) => { m.merged_source = 'legacy_observed_foreground'; } } },
    { label: 'wrong branch', opts: { mutate: (kr) => { kr.merged_source = 'purified_merged_fallback'; } } },
    { label: 'nested temporal boundaries', opts: { mutate: (kr) => { kr.temporal_rd.boundaries_ticks = [0, 48]; } } },
    { label: 'boolean version', opts: { mutate: (kr) => { kr.temporal_rd.clock_version = true; } } },
    { label: 'nested sampling indices', opts: { mutate: (kr) => { kr.sampling.indices = [1]; } } },
    { label: 'nested sampling fps', opts: { mutate: (kr) => { kr.sampling.fps = 8; } } },
    { label: 'unknown clock_version', opts: { clockVersion: 2 } },
    { label: 'mismatched frame_durations', opts: { frameDurations: [4, 6, 5, 8, 7, 5, 6, 6] } },
    { label: 'normalized float frame_durations', opts: { frameDurations: [0.5, 1, 1, 1, 1, 1, 1, 1.5] } },
    { label: 'wrong total_ticks sum', opts: { totalTicks: 47 } },
    { label: 'noncanonical total_ticks 36', opts: { totalTicks: 36, holdTicks: [4, 4, 5, 5, 5, 5, 4, 4], frameDurations: [4, 4, 5, 5, 5, 5, 4, 4] } },
    { label: 'noncanonical base_hz 12 (4s)', opts: { baseHz: 12, stageFps: 12 } },
    { label: 'mixed coip-role-playback-v1 inside v2', opts: { roleFormatOverride: { actor: 'coip-role-playback-v1' } } },
    { label: 'repeated source_indices in v2', opts: { sourceIndices: [0, 6, 6, 18, 24, 30, 36, 42], ptsSeconds: [0, 0.25, 0.25, 0.75, 1.0, 1.25, 1.5, 1.75] } },
    { label: 'contradictory measurement hold_ticks', opts: { measurementPatch: { kinematic_reconstruction: { applied_to_measured_tracks: false, sampling: { hold_ticks: [6, 4, 5, 8, 7, 5, 6, 7] } } } } },
    { label: 'non-positive hold_ticks', opts: { holdTicks: [0, 6, 5, 8, 7, 5, 6, 11], frameDurations: [0, 6, 5, 8, 7, 5, 6, 11] } },
    { label: 'stage fps != base_hz', opts: { stageFps: 8 } },
    { label: 'missing explicit capabilities in v2', opts: { omitExplicitCapabilities: true } },
    { label: 'role track clock mismatch', opts: { roleClockOverride: { prop: { clock_version: 1, base_hz: 24, total_ticks: 48, hold_ticks: [6, 4, 5, 8, 7, 5, 6, 7], frame_durations: [6, 4, 5, 8, 7, 5, 6, 7] } } } },
    { label: 'v1 mixing v2 clock fields rejected', opts: { format: 'coip-dual-track-v1', roleFormat: 'coip-role-playback-v1' } },
  ];
  const accepted = [];
  for (const { label, opts } of rejectedCases) {
    const bad = await buildV2OuterEvent(opts);
    if (bad?.status !== 'incomplete') accepted.push(label);
  }
  assert.deepEqual(accepted, []);

  console.log('Package core passed: mixed/legacy archives, missing parameters/media, grouped objects, exact playback, source/Godot wrappers, hash/path/duplicate/link defenses, atomic/idempotent commit, interrupted lock recovery, event raw_observed_comparator, and coip-dual-track-v2 validation.');
} finally { await rm(root, { recursive: true, force: true }); }

import assert from 'node:assert/strict';
import { resolve } from 'node:path';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createTestViteServer as createServer } from '../helpers/vite-server.mjs';

const server = await createServer({
  root: process.cwd(),
  configFile: false,
  appType: 'custom',
  optimizeDeps: { noDiscovery: true, entries: [] },
  logLevel: 'error',
  resolve: { alias: { '@': resolve(process.cwd()) } },
  server: { middlewareMode: true },
});
const tests = [];
const test = (name, run) => tests.push({ name, run });

try {
  const { workbenchModules: modules, productionLines: lines } =
    await server.ssrLoadModule('/lib/workbench/modules.ts');
  const { workspaceGroups, currentWorkbenchPage, assetReturnHref, headerTools } =
    await server.ssrLoadModule('/lib/workbench/navigation.ts');
  const { taskWorkItems, spriteWorkItem, mergeWorkItems, interactableItemId } =
    await server.ssrLoadModule('/lib/workbench/work-items.ts');
  const sessions = await server.ssrLoadModule(
    '/lib/workbench/editor-session.ts',
  );
  const { isUntouchedStarterProject, isLegacyEmptyWorkItem } =
    await server.ssrLoadModule(
      '/features/interactable-editor/draft-activity.ts',
    );
  const { createProject } = await server.ssrLoadModule(
    '/features/interactable-editor/contract.mjs',
  );
  const { restoreTaskProject } = await server.ssrLoadModule('/features/interactable-editor/task-project.ts');
  test('shared navigation names every tool once and resolves compatibility deep links', () => {
    assert.deepEqual(headerTools.map(tool => tool.id).sort(), modules.map(tool => tool.id).sort());
    assert.deepEqual(headerTools.map(tool => tool.name), ['角色原图', '角色动画', '交互物动画', '交互物编辑', '交互事件']);
    assert.deepEqual(workspaceGroups.flatMap(group => group.tools.map(tool => tool.id)).sort(),
      modules.filter(tool => !tool.headerOnly).map(tool => tool.id).sort());
    assert.equal(currentWorkbenchPage('/tools/interaction-event').group, undefined);
    for (const tool of modules) {
      assert.equal(tool.name, tool.shortName);
      assert.equal(tool.name, tool.entryTitle);
      assert.equal(currentWorkbenchPage(tool.href).tool.id, tool.id);
      if (!tool.headerOnly) assert.equal(currentWorkbenchPage(tool.href).group.id, tool.productionLine);
    }
    assert.equal(currentWorkbenchPage('/player').name, '角色制作总览');
    assert.equal(currentWorkbenchPage('/tools/interactable-editor').group.id, 'interactable');
    assert.equal(currentWorkbenchPage('/tools/interactable-motion').tool.id, 'interactable-motion');
    assert.deepEqual(workspaceGroups.find((group) => group.id === 'interactable').tools.map((tool) => tool.id), ['interactable-motion', 'interactable-editor']);
  });
  const {
    eventReferences,
    formatApprovedColors,
    freezeBlocker,
    initial,
    normalizeEventSpec,
    parseApprovedColorsInput,
    propTrackReview,
    selectEventAsset,
  } = await server.ssrLoadModule('/components/interaction-event/client.ts');
  test('submitted events can reopen from frozen previews without the editable PNGs', async () => {
    const original = globalThis.fetch;
    const spec = { actor: { sha256: 'a'.repeat(64) }, prop: { sha256: 'b'.repeat(64) } };
    try {
      globalThis.fetch = async (_, init) => {
        const { role } = JSON.parse(init.body);
        return role === 'actor'
          ? Response.json({ error: 'Missing editable image' }, { status: 409 })
          : Response.json({ role, png: 'present' });
      };
      for (const state of ['submitted', 'processing', 'unknown', 'attention_required'])
        assert.deepEqual(await eventReferences(spec, state), { prop: { role: 'prop', png: 'present' } });
      for (const state of ['draft', 'frozen', 'stale'])
        await assert.rejects(eventReferences(spec, state), /Missing editable image/);
    } finally {
      globalThis.fetch = original;
    }
  });
  test('prop review follows the delivered branch and maps native risks to actual slots', () => {
    const result = { verdict: 'PASS_DUAL_TRACK', stage: { source_indices: [0, 3, 10, 10, 24] } };
    const kin = {
      delivered_prop_mode: 'sam_fallback',
      fallback_audit: { bridged_low_obs_frames: [9, 10], oom_frames: [10], appearance_error_frames: [7] },
    };
    const tracks = { actor: Array(5).fill('actor'), prop: Array(5).fill('prop') };
    const media = { tracks, measurements: { kinematic_reconstruction: kin } };
    assert.deepEqual(propTrackReview(result, media), { frames: [7, 9, 10], slot: 2 });
    for (const verdict of [{ verdict: 'FALLBACK_MERGED' }, { dual_tracks_playable: false }]) {
      assert.equal(propTrackReview({ ...result, ...verdict }, media), null);
    }
    assert.equal(propTrackReview(result, { ...media, tracks: {} }), null);
    assert.equal(propTrackReview(result, { ...media, tracks: { ...tracks, actor: [] } }), null);
    assert.equal(propTrackReview(result, { ...media, tracks: { ...tracks, prop: ['partial'] } }), null);
    assert.equal(propTrackReview(result, { ...media, measurements: {} }), null);
    for (const mode of [undefined, 'merged_only', 'legacy_repair', 'parametric', 'sam_hidden_grip']) {
      kin.delivered_prop_mode = mode;
      assert.equal(propTrackReview(result, media), null);
    }
    kin.delivered_prop_mode = 'sam_fallback';
    kin.fallback_audit = { fallback_reason: 'in_place_no_kinematics' };
    assert.equal(propTrackReview(result, media), null);
    kin.fallback_audit = { oom_frames: [8, 9] };
    assert.deepEqual(propTrackReview(result, media), { frames: [8, 9], slot: null });
    delete kin.fallback_audit;
    assert.deepEqual(propTrackReview(result, media), { frames: [], slot: null });
  });
  const { validateEvent } = await import('../../lib/workbench/interaction-event-contract.mjs');
  test('interruption reports compare hypothetical switches without changing the playback clock', async () => {
    const { InterruptionReview } = await server.ssrLoadModule('/components/interaction-event/interruption-review.tsx');
    const { InteractionTiming } = await server.ssrLoadModule('/components/interaction-event/interaction-timing.tsx');
    const order = [0, 3, 7, 10, 14, 17, 21, 24];
    const plan = { issue_slot: 5, indices: [0, 3, 7, 10, 11, 17, 21, 24],
      worst_lag_ms: '125', physics_tick: 75, peak_jump_mpx: 12000 };
    const report = {
      status: 'experimental', mode: 'shadow', applied_to_measured_tracks: false,
      applied_to_playback: false, source_indices: order, decision: 'yes', threshold_mpx: 7500,
      native_range: [9, 12], slot_range: [3, 4], prefix_mpx: Array(25).fill([6000, 9000]),
      witnesses: { slot: { through: 11, lower_mpx: 6000, upper_mpx: 9000 } },
      synchronization: { action: 'ask', question: {
        frame: 9, comparator: '>=', cut_mpx: 6500, strict_error_mpx: 1500, yes: plan, no: { ...plan, indices: order },
      } },
    };
    const render = (value) => renderToStaticMarkup(createElement(InterruptionReview, {
      report: value, order, width: 128, slot: 4, readings: { 9: 'dGVzdA==' },
      seek: () => assert.fail('render must not seek'),
    }));
    assert.equal(render(undefined), '');
    const view = render(report);
    assert.match(view, /原帧不可用/);
    assert.match(render({ ...report, replay: { evidence: { position_mpx: [82000] } } }), /配准后的原帧 #9/);
    for (const label of ['仅供作者复核', '同一条物件轨迹', '6.5 px', '小于 1.5 px',
      '原帧 #14 改为 #11', '沿用当前选帧', '假设已达到', '假设未达到']) {
      assert.ok(view.includes(label), label);
    }
    assert.match(render({ ...report, applied_to_playback: true }), /交付不一致/);
    assert.match(render({ ...report, source_indices: [1] }), /交付不一致/);
    assert.match(render({ ...report, decision: 'unavailable',
      synchronization: { action: 'review', reason: 'merged_only' } }), /合体播放无法验证/);
    const unavailable = {
      status: 'experimental', mode: 'shadow', applied_to_measured_tracks: false, applied_to_playback: false,
      source_indices: order, decision: 'unavailable', synchronization: { action: 'review', reason: 'unsupported_clock' },
    };
    for (const replay of [undefined, {}, { evidence: {} }]) {
      const output = render({ ...unavailable, replay });
      assert.match(output, /等间隔原始时间轴/);
      assert.doesNotMatch(output, /物理步|所有可行轨迹都过线|NaN/);
    }
    for (const patch of [
      { prefix_mpx: [] }, { prefix_mpx: [[0, 0], [0, 9000]] },
      { synchronization: { action: 'direct' } }, { synchronization: { action: 'ask' } },
      { synchronization: { action: 'ask', question: { ...report.synchronization.question, no: undefined } } },
    ]) {
      const output = render({ ...report, ...patch });
      assert.match(output, /复核/);
      assert.doesNotMatch(output, /物理步|所有可行轨迹都过线|NaN/);
    }
    assert.match(render({ ...report, synchronization: { action: 'direct', plan } }), /物理步.*75/);
    const timing = renderToStaticMarkup(createElement(InteractionTiming, {
      draft: { ...initial, interaction: { version: 1, contact: [0.2, 0.8], interruption: {} } },
      locked: true, edit: () => assert.fail('render must not edit'),
    }));
    assert.match(timing, /中断时的开关同步诊断/);
    assert.match(timing, /物理更新频率/);
    assert.match(timing, /disabled/);
  });
  test('event freeze explains missing input and geometry errors without blocking on contact distance', () => {
    const actor = { sha256: 'a'.repeat(64) };
    const prop = { sha256: 'b'.repeat(64) };
    const draft = { ...initial, actor, prop, intent: '向右推开门' };
    const preview = { valid: true, contact: { distance_px: 5.4, codes: ['CONTACT_TOO_FAR'] } };
    assert.match(freezeBlocker(initial).message, /角色和交互物/);
    assert.match(freezeBlocker({ ...initial, actor }).message, /交互物/);
    assert.match(freezeBlocker({ ...initial, prop }).message, /角色/);
    for (const intent of ['', '  \n　']) {
      const blocker = freezeBlocker({ ...draft, intent }, preview);
      assert.match(blocker.message, /填写交互意图/);
      assert.equal(blocker.focusIntent, true);
    }
    assert.match(freezeBlocker(draft).message, /正在计算/);
    assert.match(freezeBlocker(draft, { valid: false, code: 'OVERLAP' }).message, /重叠/);
    assert.match(freezeBlocker(draft, { valid: false, code: 'BOUNDS' }).message, /舞台/);
    assert.match(freezeBlocker(draft, { valid: false, message: '预览失败' }).message, /未通过/);
    assert.equal(freezeBlocker(draft, preview), null);
  });
  test('approved_new_colors manual input supports char-by-char typing, paste, append, backspace, and freeze blocking', () => {
    const actor = { sha256: 'a'.repeat(64) };
    const prop = { sha256: 'b'.repeat(64) };
    const terminal = { sha256: 'c'.repeat(64) };
    const baseDraft = {
      ...initial,
      actor,
      prop,
      terminal,
      motion: 'translate',
      intent: '踩下石质地压板并点亮符文',
    };
    const preview = { valid: true, contact: { distance_px: 1.0, codes: [] } };

    // Geometric motion + terminal with empty approved_new_colors blocks freeze
    assert.match(freezeBlocker(baseDraft, preview, null).message, /核准色/);

    // Character-by-character typing of #b66620 preserves raw text, blocks incomplete tokens, then succeeds
    const steps = ['#', '#b', '#b6', '#b66', '#b666', '#b6662'];
    for (const partial of steps) {
      const parsed = parseApprovedColorsInput(partial);
      assert.equal(parsed.colors, null);
      assert.deepEqual(parsed.invalidTokens, [partial]);
      assert.match(parsed.error, /格式无效/);
      assert.match(freezeBlocker({ ...baseDraft, approved_new_colors: parsed.colors }, preview, parsed.error).message, /格式无效/);
    }
    const firstDone = parseApprovedColorsInput('#b66620');
    assert.equal(firstDone.error, null);
    assert.deepEqual(firstDone.colors, [[182, 102, 32]]);
    assert.equal(freezeBlocker({ ...baseDraft, approved_new_colors: firstDone.colors }, preview, firstDone.error), null);

    // Trailing comma/space while appending second color stays valid (does not swallow comma)
    for (const sep of ['#b66620,', '#b66620, ', '#b66620， ']) {
      const parsed = parseApprovedColorsInput(sep);
      assert.equal(parsed.error, null);
      assert.deepEqual(parsed.colors, [[182, 102, 32]]);
    }

    // Partial second color or invalid token blocks freeze with explicit error
    const badSecond = parseApprovedColorsInput('#b66620, #zzzzzz');
    assert.equal(badSecond.colors, null);
    assert.deepEqual(badSecond.invalidTokens, ['#zzzzzz']);
    assert.match(freezeBlocker({ ...baseDraft, approved_new_colors: badSecond.colors }, preview, badSecond.error).message, /#zzzzzz/);

    // Backspace & fix to full 3 Stone Pressure Plate colors (also covers full-string paste)
    const three = parseApprovedColorsInput('#b66620, #da8a2a, #f2b844');
    assert.equal(three.error, null);
    assert.deepEqual(three.colors, [
      [182, 102, 32],
      [218, 138, 42],
      [242, 184, 68],
    ]);
    assert.equal(formatApprovedColors(three.colors), '#b66620, #da8a2a, #f2b844');
    assert.equal(freezeBlocker({ ...baseDraft, approved_new_colors: three.colors }, preview, three.error), null);

    // Duplicate color detection blocks freeze
    const dup = parseApprovedColorsInput('#b66620, #B66620');
    assert.equal(dup.colors, null);
    assert.match(dup.error, /重复/);
    assert.match(freezeBlocker({ ...baseDraft, approved_new_colors: dup.colors }, preview, dup.error).message, /重复/);

    // >64 unique colors blocks freeze cleanly on client side
    const tooMany = Array.from({ length: 65 }, (_, i) => '#' + i.toString(16).padStart(6, '0')).join(', ');
    const overLimit = parseApprovedColorsInput(tooMany);
    assert.equal(overLimit.colors, null);
    assert.match(overLimit.error, /64/);
    assert.match(freezeBlocker({ ...baseDraft, approved_new_colors: overLimit.colors }, preview, overLimit.error).message, /64/);
  });
  test('event picker binds the current asset revision, reports rejection, and accepts the next selection', async () => {
    const previous = globalThis.fetch;
    const controller = new AbortController();
    const revision = '7'.repeat(64);
    const calls = [];
    let status = 422;
    let mime;
    try {
      globalThis.fetch = async (url, init) => {
        assert.equal(init.signal, controller.signal);
        if (url.startsWith('/api/workbench/assets?')) {
          assert.equal(init.cache, 'no-store');
          assert.equal(new URL(url, 'http://localhost').searchParams.get('assetId'), 'reference:sample');
          return Response.json({ asset: { revision, primaryMime: mime } });
        }
        assert.equal(url, '/api/workbench/interaction-event');
        const cmd = JSON.parse(init.body);
        calls.push(cmd);
        return status === 422
          ? Response.json({ error: 'Adapter returned HTTP 422: request validation failed' }, { status })
          : Response.json({ role: cmd.role, png: 'original' });
      };
      const choose = role => selectEventAsset(role, 'reference:sample', controller.signal);
      await assert.rejects(choose('actor'), /重启本机工作台服务/);
      status = 200;
      assert.equal((await choose('actor')).png, 'original');
      mime = 'image/png';
      assert.equal((await choose('prop')).role, 'prop');
      assert.equal((await choose('terminal')).role, 'terminal');
      assert.equal((await choose('surface_reference')).role, 'surface_reference');
      mime = 'image/jpeg';
      await assert.rejects(choose('actor'), /透明背景的 PNG/);
      mime = 'image/png';
      controller.abort();
      await assert.rejects(choose('actor'), { name: 'AbortError' });
      assert.deepEqual(calls, ['actor','actor','prop','terminal','surface_reference'].map(role => ({
        operation:'reference',role,assetId:'reference:sample',assetRevision:revision,
      })));
      const actorBind = { sha256: 'a'.repeat(64), version: 'alpha-v1', box: [0, 0, 8, 8], part: null };
      const propBind = { sha256: 'b'.repeat(64), version: 'alpha-v1', box: [0, 0, 8, 8], part: null };
      const normalized = normalizeEventSpec({
        ...initial,
        actor: actorBind,
        prop: propBind,
        intent: '向下踩压板',
        amount: 0,
        amount_y: 3,
        base_on_top: false,
      });
      assert.equal(normalized.amount_y, 3);
      assert.equal(normalized.base_on_top, false);
      assert.equal(Object.hasOwn(normalized, 'axis'), false);
      assert.deepEqual(validateEvent({ operation: 'preview', spec: normalized }), []);
      assert.ok(validateEvent({ operation: 'preview', spec: { ...normalized, tip_inset: -2 } }).length);
      const timing = {
        version: 1, contact: [0.25, 0.75], response: [0.3, 0.6], max_delay_ms: 300,
        sampling: 'events', solver: 'joint', send_timing: false, contact_first: true, enhancements: ['temporal'],
        interruption: { physics_hz: 120, max_lag_ms: 125, fault_budget: 1, hand_error_mpx: 1000 },
      };
      const timed = normalizeEventSpec({ ...normalized, interaction: timing });
      assert.deepEqual(timed.interaction, timing);
      assert.deepEqual(validateEvent({ operation: 'preview', spec: timed }), []);
      for (const change of [{ contact: [0.4, 0.2] }, { response: [0, 0.1] },
        { interruption: { physics_hz: 7 } }, { interruption: { fault_budget: 3 } },
        { interruption: { auto_apply: true } }, { interruption: { hand_error_mpx: -1 } },
        { interruption: { gap_error_mpx: 1.5 } }, { interruption: { answer_error_mpx: false } },
        { enhancements: ['temporal', 'temporal'] }, { solver: 'invalid' }, { version: 2 }, { contact_first: 1 }]) {
        assert.ok(validateEvent({ operation: 'preview', spec: {
          ...normalized, interaction: { ...timing, ...change },
        } }).length);
      }
    } finally { globalThis.fetch = previous; }
  });
  test('asset return links preserve list and detail state and reject other navigation targets', () => {
    const source = '/assets?q=城门&kind=interactable&scope=active&offset=40&asset=example#selected';
    assert.equal(decodeURI(assetReturnHref('?returnTo=' + encodeURIComponent(source))), source);
    for (const target of ['https://evil.example/assets', '//evil.example/assets', '/advanced', '/assets/other', '/assets\\other', '/assets\n', 'javascript:alert(1)', '']) {
      assert.equal(assetReturnHref('?returnTo=' + encodeURIComponent(target)), undefined, target);
    }
    assert.equal(assetReturnHref('?importAsset=example'), undefined);
  });
  test('Agent project resume preserves different local drafts and reuses the imported version', async () => {
    const project = createProject();
    const local = structuredClone(project);
    local.objects[0].displayName = '本机未导出的门';
    const records = new Map([[`interactable-project:${project.projectId}`, local]]);
    let requests = 0;
    const storage = {
      read: async (key) => records.get(key),
      save: async (key, value, _items, mapping) => { records.set(key, value); records.set(mapping, key); },
      items: () => [],
      request: async function (url) { assert.equal(this, undefined, 'Native fetch must be called without the storage receiver'); requests++; return Response.json(url.includes('/tasks/') ? { task: { capabilityId: 'interactable-editor', status: 'completed', input: { operation: 'save-project' }, outputs: ['outputs/t1/interactable-project.json'] } } : project); },
    };
    const loaded = await restoreTaskProject('t1', storage);
    assert.notEqual(loaded.projectId, project.projectId);
    assert.equal(records.get(`interactable-project:${project.projectId}`).objects[0].displayName, '本机未导出的门');
    loaded.objects[0].displayName = '继续编辑 Agent 版本';
    assert.equal((await restoreTaskProject('t1', storage)).objects[0].displayName, '继续编辑 Agent 版本');
    assert.equal(requests, 2);
    await assert.rejects(restoreTaskProject('bad', { ...storage, request: async () => Response.json({ task: { capabilityId: 'reference-art', status: 'completed' } }) }), /尚未完成或无法读取/);
  });
  test('saved Agent projects appear saved and link directly to the editor', () => {
    const project = createProject();
    const [item] = taskWorkItems([{ id: 'saved-task', capabilityId: 'interactable-editor', status: 'completed', input: { operation: 'save-project', project } }], modules);
    assert.equal(item.state, 'saved');
    assert.match(item.detail, /尚未导出/);
    assert.match(item.href, /interactable-editor\?task=saved-task/);
    assert.equal(lines.find((line) => line.id === 'player').name, '角色制作总览');
  });

  test('prop generation records open the exact image in interactable artwork, not the character editor', () => {
    for (const input of [{operation:'generate',subject:'prop'}, {operation:'import',subject:'prop'}, {operation:'convert-prop'}]) {
      const [item] = taskWorkItems([{id:'prop-task',capabilityId:'reference-art',status:'completed',input}], modules);
      assert.equal(item.capabilityId,'interactable-editor');
      assert.equal(item.title,'物品原图');
      assert.equal(item.href,'/tools/interactable-editor?artTask=prop-task');
    }
  });
  test('Image 2.6 work items use existing editors without duplicate navigation modules', () => {
    assert.equal(modules.some((entry) => entry.id === 'image-assets'), false);
    for (const [operation, kind, module] of [['generate-prop', 'prop', 'interactable-editor'], ['edit-image', 'prop', 'interactable-editor']]) {
      const [item] = taskWorkItems([{ id: 'image-result', capabilityId: 'image-assets', status: 'completed', input: { operation, kind } }], modules);
      assert.equal(item.capabilityId, module);
      assert.equal(item.href, `/tools/${module}?imageTask=image-result`);
    }
  });
  const at = '2026-09-05T10:00:00.000Z';
  const later = '2026-09-05T10:01:00.000Z';
  const task = (overrides = {}) => ({
    id: 'task-1',
    capabilityId: 'sprite-generator',
    status: 'prepared',
    updatedAt: at,
    input: {},
    ...overrides,
  });

  test('untouched legacy starters are hidden while edits, explicit saves and exports stay visible', () => {
    const draft = createProject();
    const item = {
      id: 'legacy',
      capabilityId: 'interactable-editor',
      state: 'saved',
    };
    assert.equal(isUntouchedStarterProject(draft), true);
    assert.equal(isUntouchedStarterProject(createProject()), true);
    assert.equal(isLegacyEmptyWorkItem(item, draft), true);
    assert.equal(
      isLegacyEmptyWorkItem({ ...item, userInitiated: true }, draft),
      false,
    );
    assert.equal(
      isLegacyEmptyWorkItem({ ...item, outputs: ['object.zip'] }, draft),
      false,
    );
    assert.equal(
      isLegacyEmptyWorkItem({ ...item, taskIds: ['export-1'] }, draft),
      false,
    );
    assert.equal(
      isLegacyEmptyWorkItem({ ...item, state: 'completed' }, draft),
      false,
    );
    assert.equal(isLegacyEmptyWorkItem(item, undefined), false);
    assert.equal(
      isLegacyEmptyWorkItem(item, { ...draft, name: '我的项目' }),
      false,
    );
    const edited = structuredClone(draft);
    edited.objects[0].displayName = '箱子';
    assert.equal(isLegacyEmptyWorkItem(item, edited), false);
    const behavior = structuredClone(draft);
    behavior.objects[0].behavior.repeat = !behavior.objects[0].behavior.repeat;
    assert.equal(isLegacyEmptyWorkItem(item, behavior), false);
    assert.equal(
      isLegacyEmptyWorkItem(item, {
        ...draft,
        assets: [{ id: 'uploaded-art' }],
      }),
      false,
    );
  });
  test('entering and leaving a clean editor never invokes a draft save', async () => {
    let saves = 0;
    let guards = 0;
    sessions.publishEditorSession({
      capabilityId: 'untouched-editor',
      items: [],
      dirty: false,
      busy: false,
      save: async () => {
        saves++;
      },
      beforeLeave: () => {
        guards++;
      },
    });
    await sessions.saveBeforeNavigation();
    await sessions.saveBeforeNavigation();
    await sessions.saveBeforeReplacement('untouched-editor');
    assert.equal(saves, 0);
    assert.equal(guards, 3);
  });

  test('manifest production lines route every tool to a valid workflow', () => {
    assert.deepEqual(
      lines.map((line) => line.id),
      ['player', 'interactable'],
    );
    assert.equal(lines.find((line) => line.id === 'player').href, '/player');
    assert.equal(lines.find((line) => line.id === 'interactable').href, '/tools/interactable-editor');
    for (const capability of modules) {
      assert.ok(lines.some((line) => line.id === capability.productionLine));
      assert.ok(capability.stages.length >= 2);
      assert.ok(capability.entryTitle && capability.starterHint);
    }
    assert.deepEqual(
      modules
        .filter((m) => m.productionLine === 'interactable')
        .map((m) => m.id)
        .sort(),
      ['interactable-editor', 'interactable-motion'],
    );
  });
  test('pages read a current UI manifest without capability schemas', async () => {
    const { readFile } = await import('node:fs/promises');
    const { syncUiManifest } = await import('../../scripts/sync-ui-manifest.mjs');
    assert.equal(await syncUiManifest({ check: true }), false);
    const full = JSON.parse(await readFile('workbench/manifest.json', 'utf8'));
    const text = await readFile('lib/workbench/ui-manifest.json', 'utf8');
    assert.ok(!text.includes('inputSchema') && !text.includes('connector'));
    assert.ok(text.length < JSON.stringify(full).length / 5);
    const executable = full.capabilities.filter((c) => 'connector' in c).map((c) => c.id);
    assert.deepEqual(modules.filter((m) => m.executable).map((m) => m.id).sort(),
      executable.filter((id) => modules.some((m) => m.id === id)).sort());
  });
  test('prepared and unconfigured tasks never appear completed or running', () => {
    for (const status of ['prepared', 'awaiting_configuration', 'failed']) {
      assert.equal(
        taskWorkItems([task({ status })], modules)[0].state,
        'attention',
      );
    }
    assert.match(taskWorkItems([task()], modules)[0].detail, /尚未执行/);
  });
  test('sprite states distinguish saved, review, generation and actual export', () => {
    const expected = {
      created: 'saved',
      queued: 'running',
      not_submitted: 'not_submitted',
      submitting: 'running',
      provider_pending: 'running',
      saving: 'running',
      review_required: 'attention',
      approved: 'saved',
      exported: 'completed',
      failed: 'attention',
      attention_required: 'attention',
      unknown: 'attention',
    };
    for (const [status, state] of Object.entries(expected)) {
      const item = spriteWorkItem(
        {
          job_id: 'job 1',
          status,
          updated_at: at,
          character_name: '主角',
          action_name: '待机',
        },
        '/tools/sprite-generator',
      );
      assert.equal(item.state, state, status);
      assert.equal(item.title, '主角 · 待机');
      assert.equal(item.href, '/tools/sprite-generator?job=job%201');
    }
  });
  test('execution attempts for one sprite merge while different sprites stay separate', () => {
    const items = taskWorkItems(
      [
        task({
          id: 'retry',
          status: 'completed',
          updatedAt: later,
          adapter: { remoteJobId: 'job-a', remoteStatus: 'review_required' },
          outputs: ['outputs/retry/result.json'],
        }),
        task({
          id: 'first',
          status: 'running',
          adapter: { remoteJobId: 'job-a', remoteStatus: 'provider_pending' },
        }),
        task({ id: 'other', adapter: { remoteJobId: 'job-b' } }),
      ],
      modules,
    );
    assert.equal(items.length, 2);
    const item = items.find((item) => item.id === 'sprite:job-a');
    assert.equal(item.state, 'attention');
    assert.deepEqual(item.taskIds, ['first', 'retry']);
    assert.deepEqual(item.outputs, ['outputs/retry/result.json']);
  });
  test('an Agent export without a local draft opens its real task and artifacts', () => {
    const [item] = taskWorkItems(
      [
        task({
          capabilityId: 'interactable-editor',
          status: 'completed',
          input: {
            project: {
              projectId: 'p1',
              objects: [{ definitionId: 'chest', displayName: '宝箱' }],
            },
          },
          outputs: ['outputs/task-1/godot.zip'],
        }),
      ],
      modules,
    );
    assert.equal(item.id, interactableItemId('p1', 'chest'));
    assert.equal(item.href, '/tools/interactable-editor?task=task-1&object=chest');
    assert.equal(item.title, '宝箱');
    assert.equal(item.state, 'completed');
  });
  test('local drafts preserve editable links and names while gathering execution outputs', () => {
    const local = {
      id: 'interactable:p1:chest',
      capabilityId: 'interactable-editor',
      title: '森林宝箱',
      detail: '本机草稿',
      state: 'saved',
      updatedAt: at,
      savedAt: at,
      href: '/tools/interactable-editor?project=p1&object=chest',
      draftKey: 'interactable-project:p1',
    };
    const remote = {
      ...local,
      title: '旧名称',
      state: 'completed',
      updatedAt: later,
      href: '/advanced?task=t1',
      draftKey: undefined,
      savedAt: undefined,
      taskIds: ['t1'],
      outputs: ['outputs/t1/godot.zip'],
    };
    const [item] = mergeWorkItems([local], [remote], [remote]);
    assert.equal(item.title, local.title);
    assert.equal(item.href, local.href);
    assert.equal(item.savedAt, at);
    assert.equal(item.state, 'completed');
    assert.deepEqual(item.outputs, remote.outputs);
    assert.deepEqual(item.taskIds, ['t1']);
    const [edited] = mergeWorkItems(
      [{ ...local, updatedAt: '2026-09-05T11:00:00.000Z' }],
      [remote],
    );
    assert.equal(
      edited.state,
      'saved',
      'editing after export must return to work in progress',
    );
  });
  test('navigation validates all editors before saving any of them', async () => {
    let saves = 0;
    sessions.publishEditorSession({
      capabilityId: 'test-art',
      items: [],
      dirty: false,
      busy: false,
      save: async () => {
        saves++;
      },
    });
    sessions.publishEditorSession({
      capabilityId: 'test-object',
      items: [],
      dirty: false,
      busy: true,
      save: async () => {
        saves++;
      },
      beforeLeave: () => {
        throw new Error('busy');
      },
    });
    await assert.rejects(sessions.saveBeforeNavigation(), /busy/);
    assert.equal(saves, 0);
  });
  test('save failures block navigation and edits during a save are flushed before leaving', async () => {
    sessions.publishEditorSession({
      capabilityId: 'test-art',
      items: [],
      dirty: true,
      busy: false,
      save: async () => {
        throw new Error('disk full');
      },
    });
    await assert.rejects(sessions.saveBeforeNavigation(), /disk full/);
    let saves = 0;
    sessions.publishEditorSession({
      capabilityId: 'test-art',
      items: [],
      dirty: true,
      busy: false,
      save: async () => {
        saves++;
        if (saves === 2) sessions.markEditorSaved('test-art');
      },
    });
    await sessions.saveBeforeNavigation();
    assert.equal(saves, 2);
    assert.equal(sessions.getEditorSessions()[0].dirty, false);
  });
  test('replacing a workspace also respects the active operation guard', async () => {
    let saves = 0;
    sessions.publishEditorSession({
      capabilityId: 'test-art',
      items: [],
      dirty: true,
      busy: true,
      save: async () => {
        saves++;
      },
      beforeLeave: () => {
        throw new Error('queue running');
      },
    });
    await assert.rejects(
      sessions.saveBeforeReplacement('test-art'),
      /queue running/,
    );
    assert.equal(saves, 0);
  });

  test('history reads older pages without losing or duplicating records', async () => {
    const { readTaskHistory } = await server.ssrLoadModule('/lib/workbench/task-history.ts');
    const source = Array.from({ length: 413 }, (_, i) => ({ id: `task-${i}` }));
    const offsets = [];
    const tasks = await readTaskHistory(async (url) => {
      const params = new URL(url, 'http://localhost').searchParams;
      const offset = Number(params.get('offset'));
      offsets.push(offset);
      assert.equal(params.get('refresh'), String(offset === 0));
      if (offset) assert.equal(params.get('snapshot'), 'stable');
      return { tasks: source.slice(offset, offset + 200), snapshot: 'stable', nextOffset: offset + 200 < source.length ? offset + 200 : null };
    });
    assert.deepEqual(offsets, [0, 200, 400]);
    assert.deepEqual(tasks, source);
    await assert.rejects(readTaskHistory(async () => ({ tasks: source.slice(0, 200) })), /重启/);
    await assert.rejects(readTaskHistory(async () => ({ tasks: [], snapshot: 'stable', nextOffset: 0 })), /分页无效/);
    let calls = 0;
    await assert.rejects(readTaskHistory(async () => ++calls === 1
      ? { tasks: source.slice(0, 200), snapshot: 'first', nextOffset: 200 }
      : { tasks: [], snapshot: 'changed', nextOffset: null }), /历史已变化/);
  });

  test('an unchanged history revision keeps records without resending them', async () => {
    const { readTaskHistoryRevision } = await server.ssrLoadModule('/lib/workbench/task-history.ts');
    const first = await readTaskHistoryRevision(async (url) => {
      assert.equal(new URL(url, 'http://localhost').searchParams.get('since'), null);
      return { tasks: [{ id: 'a' }], snapshot: 's1', revision: 'r1', nextOffset: null };
    });
    assert.deepEqual(first, { tasks: [{ id: 'a' }], revision: 'r1' });
    const same = await readTaskHistoryRevision(async (url) => {
      assert.equal(new URL(url, 'http://localhost').searchParams.get('since'), 'r1');
      return { tasks: [], unchanged: true, snapshot: 's1', revision: 'r1', nextOffset: null };
    }, first);
    assert.equal(same, first);
    // Older bridges ignore `since` and return the full page.
    const legacy = await readTaskHistoryRevision(async () => ({ tasks: [{ id: 'b' }], nextOffset: null }), first);
    assert.deepEqual(legacy.tasks, [{ id: 'b' }]);
  });

  for (const { name, run } of tests) {
    try {
      await run();
      console.log(`PASS ${name}`);
    } finally {
      for (const session of sessions.getEditorSessions())
        sessions.removeEditorSession(session.capabilityId);
    }
  }
  console.log(`Workbench shell: ${tests.length} tests passed.`);
} finally {
  await server.close();
}

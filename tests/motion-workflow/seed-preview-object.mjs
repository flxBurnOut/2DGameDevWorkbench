import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { createObject, createProject } from '../../features/interactable-editor/contract.mjs';
import { findCapability, loadManifest, runConnector } from '../../lib/workbench/task-runtime.mjs';

if (!process.env.WORKBENCH_TEST_RUN?.startsWith('motion-')) {
  throw new Error('Offline preview workspace required');
}
const project = createProject();
project.name = '联合预览验收';
const lamp = createObject('toggle');
lamp.displayName = '验收信号灯';
project.objects = [lamp];
for (const state of ['off', 'mid', 'on']) {
  const name = 'lamp-' + state + '.png';
  const bytes = await readFile(path.join(process.argv[2], name));
  project.assets.push({
    id: state,
    name,
    mime: 'image/png',
    source: 'data:image/png;base64,' + bytes.toString('base64'),
  });
}
lamp.visual.assetId = 'off';
lamp.visual.clips.push({
  name: 'light_up',
  fps: 3,
  loop: false,
  frames: ['off', 'mid', 'on'].map(assetId => ({ assetId, duration: 1 })),
});
for (const [index, state] of lamp.behavior.states.entries()) {
  state.name = index ? '亮' : '灭';
  state.appearance.assetId = index ? 'on' : 'off';
  state.appearance.staticImage = true;
}
lamp.behavior.states[1].feedback = [
  { type: 'play_animation', animation: 'light_up', waitForEnd: true, importedTransition: true },
];

const manifest = await loadManifest();
const { task } = await runConnector(manifest, findCapability(manifest, 'interactable-editor'), {
  operation: 'save-project',
  project,
});
if (task.status !== 'completed') throw new Error('Offline object was not saved to the test asset library');

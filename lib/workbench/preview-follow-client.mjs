// Browser heartbeats and server validation share the same non-secret identities.
export const previewIdentityKeys = Object.freeze([
  'imageFrame', 'imageStage',
  'task', 'job', 'work', 'version', 'candidate', 'character', 'asset', 'project',
  'object', 'artTask', 'imageTask', 'imageEdit', 'imageCandidate', 'document',
  'tab', 'importAsset', 'importPurpose', 'handoff', 'origin', 'fit',
  'saved', 'definition', 'event',
]);

export function validEventIdentity(url) {
  const ids = url.searchParams.getAll('event');
  return !ids.length || (url.pathname === '/tools/interaction-event' &&
    ids.length === 1 && /^[a-f0-9]{32}$/.test(ids[0]));
}

export function previewSnapshotPath(value) {
  const url = new URL(value, 'http://workbench.local');
  for (const key of new Set(url.searchParams.keys())) {
    if (!previewIdentityKeys.includes(key) || (key === 'event' && !validEventIdentity(url))) url.searchParams.delete(key);
  }
  return url.pathname + url.search;
}

export function canonicalView(value) {
  const url = new URL(value, 'http://workbench.local');
  url.searchParams.sort();
  return url.pathname + url.search;
}
export function followDecision({ currentPath, targetPath, following, busy, editing, handled }) {
  if (!following) return 'paused';
  if (canonicalView(currentPath) === canonicalView(targetPath)) return 'displayed';
  if (handled) return 'ignore';
  if (busy) return 'busy';
  if (editing) return 'editing';
  return 'navigate';
}

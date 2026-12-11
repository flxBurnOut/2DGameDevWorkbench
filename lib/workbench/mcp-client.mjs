// Host-specific presentation belongs at the stdio boundary. CLI, HTTP, event
// fingerprints and stored approval records all use the original event schema.
export function clientProfile(name, configured = process.env.FORGE_MCP_HOST) {
  if (configured === 'workbuddy' || /workbuddy|codebuddy/i.test(name || ''))
    return 'workbuddy';
  if (
    configured === 'codex' ||
    configured === 'antigravity' ||
    configured === 'opencode'
  )
    return configured;
  if (/codex/i.test(name || '')) return 'codex';
  if (/antigravity|^agy(?:$|[-_ ])/i.test(name || '')) return 'antigravity';
  if (/opencode/i.test(name || '')) return 'opencode';
  return 'generic';
}

export function clientEnvironment(value, profile, version) {
  if (!['codex', 'antigravity', 'opencode'].includes(profile)) return value;
  const output = { ...value };
  if (value.frontend) {
    const { hostAction: _action, ...frontend } = value.frontend;
    output.frontend = frontend;
    if (output.status === 'starting')
      output.message =
        '查询 workbench_get_environment 确认 frontend.ready。需要预览时使用宿主浏览器或返回页面链接。';
  }
  if (value.environment)
    output.environment = clientEnvironment(value.environment, profile, version);
  output.mcp = {
    host: profile,
    version,
    presentation: 'on-demand',
    eventTool: 'workbench_interaction_event',
    guidanceTopic: 'interaction-event',
  };
  return output;
}

// Keep binary data out of text-only hosts' context. Preserve all fields
// needed for a subsequent guarded operation, especially the exact frozen spec.
export function eventMedia(value, { operation, media, track }, profile) {
  if (media === 'raw' || (!media && !track && profile === 'generic'))
    return value;
  const attach =
    media === 'images' ||
    (!media &&
      ['reference', 'preview', 'freeze', 'playback'].includes(operation));
  const images = [];
  function add(role, data, index) {
    if (attach && data)
      images.push({ role, index, mimeType: 'image/png', data });
  }
  function anchors(pair) {
    const { start, end, ...info } = pair;
    add('start', start);
    add('end', end);
    return info;
  }
  let result;
  if (operation === 'reference') {
    const { png, ...binding } = value;
    result = binding;
    add('reference', png);
  } else if (operation === 'preview') {
    result = anchors(value);
  } else if (operation === 'playback') {
    const { tracks, terminal, comparators, ...info } = value;
    const selected = track || 'merged';
    if (!Array.isArray(tracks[selected]))
      throw new Error(
        '该交付没有可独立播放的所选轨道，请核对事件判定并使用 merged。',
      );
    result = {
      ...info,
      availableTracks: Object.keys(tracks),
      ...(comparators ? { availableComparators: Object.keys(comparators) } : {}),
      selectedTrack: selected,
      frameCount: tracks[selected].length,
      hasTerminal: Boolean(terminal),
    };
    tracks[selected].forEach((png, i) => add(selected, png, i));
    add('terminal', terminal);
  } else if (value.preview) {
    result = { ...value, preview: anchors(value.preview) };
  } else return value;
  return images.length ? { ...result, images } : result;
}

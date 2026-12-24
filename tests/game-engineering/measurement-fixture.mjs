export function fixtureReconstruction(stage, verdict) {
  const { clock_version, base_hz, total_ticks, hold_ticks, frame_durations, source_indices, fps } = stage;
  const clock = { clock_version, base_hz, total_ticks, hold_ticks, frame_durations };
  const boundaries = [0];
  for (const hold of hold_ticks) boundaries.push(boundaries.at(-1) + hold);
  return {
    applied_to_measured_tracks: false, package_verdict: verdict,
    merged_source: verdict === 'PASS_DUAL_TRACK' ? 'recomposited_dual_tracks' : 'purified_merged_fallback',
    package_source_indices: source_indices,
    temporal_rd: { ...clock, boundaries_ticks: boundaries },
    sampling: { ...clock, fps, indices: source_indices, exposure_sheet: { ...clock, source_indices } },
  };
}

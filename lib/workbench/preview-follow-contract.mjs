import * as z from 'zod/v4';

const id = z.string().min(1).max(500);
export const previewInputs = {
  present: z.object({
    taskId: id.optional(),
    jobId: id.optional(),
    eventId: z.string().regex(/^[a-f0-9]{32}$/).optional(),
    assetId: id.optional(),
    capabilityId: id.optional(),
    editId: id.optional(),
    candidateVersion: z.string().min(1).max(200).regex(/^[a-zA-Z0-9_.:-]+$/).optional(),
    candidateIndex: z.number().int().min(1).max(1000).optional(),
  }).strict(),
  'frontend-context': z.object({ requestId: z.uuid().optional() }).strict(),
};

export const previewTools = [
  ['workbench_present', 'present', 'Show a step on a connected page without opening tabs. Choose one taskId, jobId, assetId, editId, eventId or capabilityId. For a frozen or delivered interaction use its eventId. candidateIndex selects an animation candidate, candidateVersion selects an image edit. Arms follow for task and image-edit calls. Check requestId with workbench_get_frontend_context. Respect paused or blocked pages.'],
  ['workbench_get_frontend_context', 'frontend-context', 'Read connected frontend page summaries and presentation acknowledgement. Optional requestId checks a particular presentation. Reports current route, visible editor items and dirty/busy state; does not read canvas pixels, unsaved artwork, or browser storage. No page connection is not asset deletion. Read-only; no generation or navigation.'],
];

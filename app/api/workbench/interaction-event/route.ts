import {
  fetchWorkbenchRuntime,
  runtimeUnavailable,
} from '@/lib/workbench/runtime-proxy';
import { validateEvent } from '@/lib/workbench/interaction-event-contract.mjs';
import { trustedRequest } from '@/lib/workbench/request-security.mjs';

export async function POST(request: Request) {
  const denied = trustedRequest(request, { json: true });
  if (denied) return denied;
  const input = (await request.json().catch(() => null)) as {
    operation?: string;
  } | null;
  if (!input?.operation)
    return Response.json({ error: '请选择事件操作' }, { status: 400 });
  const issues = validateEvent(input);
  if (issues.length)
    return Response.json({ error: issues.join(' ') }, { status: 400 });
  const workspace = request.headers.get('x-forge-workspace');
  if (input.operation === 'submit' && !workspace?.match(/^[a-f0-9]{64}$/))
    return Response.json(
      { error: '请在原工作区重新核对授权' },
      { status: 409 },
    );
  try {
    const response = await fetchWorkbenchRuntime(
      '/v1/agent/interaction-event',
      {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(input),
      },
      input.operation === 'submit' ? workspace! : undefined,
    );
    return new Response(response.body, {
      status: response.status,
      headers: {
        'content-type': 'application/json',
        'cache-control': 'no-store',
      },
    });
  } catch (error) {
    return runtimeUnavailable(error);
  }
}

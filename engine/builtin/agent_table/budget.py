"""Engine-side budget gate. Only claims in a member session use this endpoint."""
from __future__ import annotations

import asyncio

import httpx

from engine.protocol import ACTION_CANCELLED, ACTION_FAIL, TaskAction
from ..result import hook_result


async def check_budget(ctx, *, report=False):
    run = ctx.rctx
    if not (getattr(run, 'task_context', None) or {}).get('member_session'):
        return
    payload = {}
    if report:
        usage = getattr(ctx.response, 'usage', None)
        if not usage:
            return
        payload = {'request_id': run.current_llm_request_id, 'usage': usage}
    params = dict(task_id=run.task_id, worker_id=run.worker_id, generation=run.session_generation,
                  execution_id=run.execution_id)
    url = f'{run.supervisor_url}/v1/plugins/agent_table/budget'
    slot = getattr(run, 'execution_slot', None)
    failures = 0
    while True:
        try:
            response = await run.http.post(url, params=params, json=payload, timeout=5.0)
            if response.status_code == 409:
                return hook_result(action=TaskAction(action=ACTION_CANCELLED, node_id=ctx.node.id))
            response.raise_for_status()
            status = response.json()
            failures = 0
        except (httpx.HTTPError, ValueError):
            # Retrying a report is safe: the server deduplicates the model request.
            failures += 1
            if failures >= 3:
                return hook_result(action=TaskAction(action=ACTION_FAIL, node_id=ctx.node.id,
                                                     error='Table budget check unavailable'))
            await asyncio.sleep(0.5)
            continue
        # Process the response already paid for. Block the *next* model request.
        if report:
            return
        if not status['exhausted']:
            if status['warning']:
                ctx.messages.append({'role': 'user', 'content': (
                    f"[Table 预算提醒] 团队额度已用 {status['charged']}/{status['limit']}，"
                    '请优先完成验收和交付，避免不必要的调用。')})
            return
        if await run.check_cancelled():
            return hook_result(action=TaskAction(action=ACTION_CANCELLED, node_id=ctx.node.id))
        if slot is None or not await slot.park(3):
            await asyncio.sleep(3)

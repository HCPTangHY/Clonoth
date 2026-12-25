"""Schedule memory-only maintenance and checkpoint successful reads."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
from functools import partial
import json
import logging
from pathlib import Path
from typing import Any
import uuid

import yaml

from clonoth_runtime import get_bool, get_str, load_runtime_config
from engine.builtin.knowledge_inject import _BOOK_NAME_RE, _MEMORY_ID_RE
from engine.builtin.memory_hits import hit_key, read_hits
from engine.dream_budget import entry_version, finish_batch, plan_dream_batch
from engine.protocol import ACTION_FINISH

log = logging.getLogger(__name__)
_SAFE_LOADER = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)
PLUGIN_META = {
    'handler_class': 'DreamHandler',
    'hook_points': [('on_schedule_tick', 'on_tick'),
                    ('after_llm_call', 'after_llm_call'), ('on_task_end', 'on_task_end')],
    'priority': 80,
    'requires': ['knowledge_inject'],
    'nodes': [{'file': 'nodes/system.dream.yaml'}],
}


def _match_field(field: str, value: int) -> bool:
    if field == '*':
        return True
    for part in field.split(','):
        try:
            if part.startswith('*/'):
                step = int(part[2:])
                if step > 0 and value % step == 0:
                    return True
            else:
                lo, _, hi = part.partition('-')
                if int(lo) <= value <= int(hi or lo):
                    return True
        except ValueError:
            continue
    return False


def _cron_match(expr: str, dt: datetime) -> bool:
    fields = expr.split()
    # Preserve the existing Dream weekday convention (Monday = 0).
    values = dt.minute, dt.hour, dt.day, dt.month, dt.weekday()
    return len(fields) == 5 and all(_match_field(f, v) for f, v in zip(fields, values))


def _read_progress(root: Path) -> dict:
    try:
        data = json.loads((root / 'data/memory/.dream-lock').read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning('Cannot read Dream progress: %s', exc)
        return {}
    if not isinstance(data, dict) or data.get('format') != 2:
        return {}
    if (not isinstance(data.get('pages'), dict) or not isinstance(data.get('reviewed'), list)
            or not all(isinstance(v, str) for v in data['reviewed'])
            or not isinstance(data.get('scope'), list) or not all(isinstance(v, str) for v in data['scope'])):
        return {}
    return data


def _catalog(root: Path) -> list[dict]:
    """Use physical book identities and retain no full bodies outside the parser."""
    base = root / 'data/memory'
    if not base.is_dir():
        return []
    sources = [(base, '', '')]
    for node in sorted(base.iterdir()):
        if (not node.is_dir() or node.is_symlink() or node.name.startswith('.')
                or node.name in {'system.dream', 'system.memory_extractor'}):
            continue
        sources.append((node, node.name, ''))
        sources.extend((ws, node.name, ws.name) for ws in sorted(node.glob('@*'))
                       if ws.is_dir() and not ws.is_symlink() and len(ws.name) > 1)

    result = []
    for directory, ns, ws in sources:
        for path in sorted(directory.glob('*.yaml')):
            if path.is_symlink() or not _BOOK_NAME_RE.fullmatch(path.stem):
                continue
            try:
                data = yaml.load(path.read_text(encoding='utf-8'), Loader=_SAFE_LOADER)
            except (OSError, ValueError, yaml.YAMLError) as exc:
                log.warning('Dream skipped unreadable book %s: %s', path, exc)
                continue
            if (not isinstance(data, dict) or data.get('book', path.stem) != path.stem
                    or not isinstance(data.get('entries'), list)):
                continue
            indexed = {}
            for item in data['entries']:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get('id') or '').strip()
                if not _MEMORY_ID_RE.fullmatch(mid):
                    continue
                # Duplicate IDs inside one book cannot be addressed safely.
                indexed[mid] = None if mid in indexed else item
            for mid, item in indexed.items():
                if not item or item.get('constant') or item.get('source') != 'auto' or not item.get('enabled', True):
                    continue
                body = item.get('content')
                if not isinstance(body, str) or not body.strip():
                    continue
                keywords = item.get('keywords') or []
                if isinstance(keywords, str):
                    keywords = [keywords]
                keywords = [k.strip() for k in keywords if isinstance(k, str) and k.strip()] if isinstance(keywords, list) else []
                try:
                    version = entry_version(item)
                except (TypeError, ValueError, RecursionError):
                    log.warning('Dream skipped invalid entry %s/%s', path, mid)
                    continue
                result.append({
                    'id': mid, 'book': path.stem, '_source_ns': ns, '_source_ws': ws,
                    '_hit_key': hit_key(root, path, mid), 'version': version,
                    'length': len(body), 'content_preview': body[:100],
                    'keywords': keywords, 'keyword_set': frozenset(keywords),
                    'created_at': str(item.get('created_at') or ''),
                })
    return result


class DreamHandler:
    name = 'dream'

    def __init__(self):
        self._last_dream_fired = ''
        self._dream_pending: tuple[str, dict] | None = None

    def on_tick(self, ctx: dict[str, Any]) -> None:
        if ctx.get('schedule_type') != 'dream' or not ctx.get('workspace_root'):
            return
        root = Path(ctx['workspace_root'])
        now = ctx.get('now') or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        if self._dream_pending:
            tid, batch = self._dream_pending
            snapshot = ctx['task_snapshots']([tid]).get(tid, {})
            status = snapshot.get('status')
            if status == 'completed':
                report = str(snapshot.get('result_text') or '').strip()
                progress = finish_batch(batch, report, snapshot.get('progress') or {})
                payload = {'format': 2, 'last_run': now.isoformat(timespec='seconds'),
                           'note': report[:2000], **progress}
                path = root / 'data/memory/.dream-lock'
                tmp = path.with_name(f'.dream-lock.{uuid.uuid4().hex}.tmp')
                try:
                    tmp.write_text(json.dumps(payload, ensure_ascii=False) + '\n', encoding='utf-8')
                    tmp.replace(path)
                except OSError:
                    log.exception('Dream progress save failed; will retry on the next tick')
                    return
                finally:
                    tmp.unlink(missing_ok=True)
            elif status in {'failed', 'cancelled', 'missing'}:
                log.warning('Dream %s ended with %s; progress unchanged', tid, status)
            else:
                return
            self._dream_pending = None
            return

        cfg = load_runtime_config(root)
        key = now.strftime('%Y-%m-%d %H:%M')
        if (self._last_dream_fired == key or not get_bool(cfg, 'memory.dream.enabled', False)
                or not _cron_match(get_str(cfg, 'memory.dream.cron', '0 3 * * *'), now)):
            return
        self._last_dream_fired = key
        prepare = partial(self._start, ctx, root, cfg, now)
        if ctx.get('defer'):
            ctx['defer'](prepare)
        else:
            prepare()

    def _start(self, ctx, root, cfg, now):
        try:
            hits = read_hits(root)
        except (OSError, ValueError) as exc:
            log.warning('Dream hit times unavailable: %s', exc)
            hits = {}
        batch = plan_dream_batch(_catalog(root), hits, _read_progress(root), now)
        if not batch:
            return
        node = get_str(cfg, 'memory.dream.node_id', 'system.dream').strip()
        key = get_str(cfg, 'memory.dream.conversation_key', 'system:dream').strip()
        channel = key.partition(':')[0] if ':' in key else 'system'
        payload = {
            'instruction': batch['instruction'], '_memory_route': batch['routes'],
            'context_ref': '', 'resume_data': {}, 'use_context': False, '_system_task': True,
            'task_context': {
                '_dream_run': True, '_dream_batch': True, '_dream_resume': batch['resume'],
                'entry_node_id': node, 'is_system_task': True,
                'use_context': False, 'conversation_key': key, 'channel': channel,
                'message_id': f'dream:{uuid.uuid4()}',
            },
        }
        with ctx.get('acquire_lock') or nullcontext():
            task = ctx['create_task'](channel=channel, conversation_key=key, kind='node', node_id=node,
                                      input_data=payload, continuation={}, source_inbound_seq=None, caller_task_id=None)
            if getattr(task, 'task_id', ''):
                self._dream_pending = (task.task_id, batch)

    async def after_llm_call(self, ctx):
        run = ctx.rctx
        tc = getattr(run, 'task_context', None) or {}
        if not tc.get('_dream_run') or not tc.get('_dream_batch'):
            return
        if ctx.response.ok:
            # Only an accepted request proves the model received the previous pages.
            run._dream_seen = dict(getattr(run, '_dream_offsets', {}))

    async def on_task_end(self, ctx):
        run = ctx.rctx
        if (getattr(run, 'task_context', None) or {}).get('_dream_run'):
            action = ctx.extra.get('task_action')
            if action is not None and action.action == ACTION_FINISH:
                action.result['progress'] = dict(getattr(run, '_dream_offsets', {}))

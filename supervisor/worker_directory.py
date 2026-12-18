"""Durable Worker identities. The legacy YAML remains operator-owned, never rewritten."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
from typing import Any


JOIN = 'cln_join_'
DEVICE = 'cln_dev_'


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class WorkerDirectory:
    """Single Supervisor writer. Commit the private snapshot before publishing any change."""

    def __init__(self, data_dir: Path):
        self.path = data_dir / 'keys.remote-workers.json'
        self.settings: dict[str, Any] = {'enabled': False, 'default_mode': 'session', 'join_hash': ''}
        self.records: dict[str, dict] = {}
        if self.path.exists():
            # A damaged store must not silently reset revocations or device ownership.
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if data.get('version') != 1 or not isinstance(data.get('workers'), dict):
                raise ValueError('Invalid remote worker directory')
            self.settings = data['settings']
            self.records = data['workers']

    def _save(self, settings: dict, records: dict) -> None:
        pending = self.path.with_suffix(f'.{secrets.token_hex(8)}.tmp')
        try:
            with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as out:
                json.dump({'version': 1, 'settings': settings, 'workers': records}, out, ensure_ascii=False, allow_nan=False)
                out.flush()
                os.fsync(out.fileno())
            pending.replace(self.path)
        finally:
            pending.unlink(missing_ok=True)
        self.settings, self.records = settings, records

    def configure(self, enabled: bool, default_mode: str) -> None:
        self._save({**self.settings, 'enabled': enabled, 'default_mode': default_mode}, self.records)

    def rotate(self) -> str:
        token = JOIN + secrets.token_urlsafe(32)
        self._save({**self.settings, 'join_hash': digest(token)}, self.records)
        return token

    def accepts_join(self, token: str) -> bool:
        return (self.settings['enabled'] is True and token.startswith(JOIN)
                and hmac.compare_digest(self.settings['join_hash'], digest(token)))

    def device_for(self, token: str) -> dict | None:
        if token.startswith(DEVICE):
            key = digest(token)
            for row in self.records.values():
                if (not row['legacy'] and not row['revoked'] and row['mode'] != 'disabled'
                        and hmac.compare_digest(row['key_hash'], key)):
                    return row
        return None

    def save(self, record: dict) -> None:
        fields = ('mode', 'max_concurrency', 'definitions', 'disabled_tools')
        record['revision'] = digest(json.dumps([record[k] for k in fields], sort_keys=True))
        self._save(self.settings, {**self.records, record['worker_id']: record})

    def register(self, worker, registrations, *, enrolling: bool, transport: str) -> str | None:
        old = self.records.get(worker.worker_id)
        issued = None
        if old:
            if (enrolling or old['revoked'] or old['mode'] == 'disabled' or old['config_id'] != worker.config_id
                    or old['namespace'] != worker.namespace):
                raise ValueError('worker identity unavailable')
        else:
            if len(self.records) >= 1024:
                raise ValueError('worker directory full')
            if enrolling:
                issued = DEVICE + secrets.token_urlsafe(32)
            old = {
                'worker_id': worker.worker_id, 'namespace': worker.namespace, 'config_id': worker.config_id,
                'legacy': not enrolling, 'revoked': False, 'key_hash': digest(issued) if issued else '',
                'mode': self.settings['default_mode'] if enrolling else 'global', 'disabled_tools': [],
                'max_concurrency': worker.max_concurrency, 'changes': [], 'definitions': {},
            }
        definitions = {t.tool_name: {'description': t.description, 'input_schema': t.input_schema,
                                    'timeout_sec': t.timeout_sec, 'stateful': t.stateful} for t in registrations}
        previous = old['definitions']
        disabled = set(old['disabled_tools']).intersection(definitions)
        changes = list(old['changes'])
        stamp = worker.connected_at.isoformat()
        if previous != definitions:
            added = sorted(definitions.keys() - previous.keys())
            removed = sorted(previous.keys() - definitions.keys())
            changed = sorted(k for k in previous.keys() & definitions.keys() if previous[k] != definitions[k])
            for label, names in [('新增', added), ('移除', removed), ('变更', changed)]:
                if names:
                    changes.append(f"{stamp} {label}：{', '.join(names)}")
            # Reconnecting must not silently change the meaning of an approved tool.
            if previous and not old['legacy']:
                disabled.update(added + changed)
        worker.max_concurrency = min(worker.max_concurrency, old['max_concurrency'])
        self.save({**old, 'worker_name': worker.worker_name, 'transport': transport, 'last_seen_at': stamp,
                   'platform': str(worker.capabilities.get('platform', ''))[:80],
                   'version': str(worker.capabilities.get('version', ''))[:80], 'changes': changes[-12:],
                   'definitions': definitions, 'disabled_tools': sorted(disabled)})
        return issued

    def describe(self, online: dict, local: bool) -> dict:
        workers = []
        for wid, row in self.records.items():
            live = online.get(wid)
            item = {key: row[key] for key in ('worker_id', 'worker_name', 'namespace', 'transport', 'legacy',
                    'mode', 'revoked', 'max_concurrency', 'disabled_tools', 'platform', 'version', 'last_seen_at')}
            item.update(tools=list(row['definitions']), online=live is not None,
                        running_calls=len(live.running_calls) if live else 0, changes=row['changes'] if local else [])
            if local:
                item['definitions'] = row['definitions']
                item['revision'] = row['revision']
            if live:
                item['last_seen_at'] = live.last_seen_at.isoformat()
            workers.append(item)
        result = {'local': local, 'workers': workers}
        if local:
            result.update(enabled=self.settings['enabled'], has_key=bool(self.settings['join_hash']),
                          default_mode=self.settings['default_mode'])
        return result

"""Refresh/check the client-side pins for reviewed host scripts and styles."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy

FRONTEND = Path(__file__).resolve().parent
ROOT = FRONTEND.parents[2]
OUTPUT = FRONTEND / 'src/api/hostAssets.json'


def hashes() -> dict[str, list[str]]:
    ide = ROOT / 'plugins/ide/web'
    sources = {
        'agent_table': [ROOT / 'engine/builtin/agent_table/web' / name for name in ('groups.js', 'history.js', 'card.js', 'groups.css')],
        'ide': [ide / f'{name}.js' for name in ('goal_header', 'goal_composer', 'todo_progress', 'preview', 'completer', 'annotator')]
               + [ide / 'renderers' / f'{name}.js' for name in ('execute_command', 'apply_diff', 'read_file', 'write_file', 'list_dir', 'grep')]
               + [ide / 'preview.css'],
        'computer_use': [ROOT / 'plugins/computer_use/web' / name for name in ('header.js', 'composer.js')],
        'session_actions': [ROOT / 'engine/builtin/session_actions/web' / name for name in ('workspace_groups.js', 'fork.js', 'truncate.js')],
        'session_transfer': [ROOT / 'engine/builtin/session_transfer/web' / name for name in ('import.js', 'export.js')],
        'knowledge_inject': [ROOT / 'engine/builtin/knowledge_inject/web/skill_pins.js'],
    }
    contents = {owner: [path.read_text(encoding='utf-8') for path in files] for owner, files in sources.items()}
    for owner in ('message_retry', 'reroll_button'):
        web = runpy.run_path(str(ROOT / 'plugins' / owner / '__init__.py'))['PLUGIN_META']['web']
        contents[owner] = [web['slots'][0]['script'], web['styles']]
    return {owner: [hashlib.sha256(text.encode()).hexdigest() for text in values] for owner, values in contents.items()}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    expected = json.dumps(hashes(), indent=2, sort_keys=True) + '\n'
    if parser.parse_args().check:
        if OUTPUT.read_text(encoding='utf-8') != expected:
            raise SystemExit('Review host script changes before updating hostAssets.json')
    else:
        OUTPUT.write_text(expected, encoding='utf-8')

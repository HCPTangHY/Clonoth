"""Default Table members get only coding, documentation and collaboration tools."""
from copy import copy
from pathlib import Path
from unittest.mock import Mock

from engine.builtin.agent_table.routes import _permitted
from engine.builtin.agent_table.tools import TOOLS
from engine.inference.message_assembly import assemble_messages_with_injections
from engine.inference.pseudo_tools import build_node_tool_specs
from engine.node import load_node
from engine.prompt import assemble_prompt
from providers.deepseek import DeepSeekProvider
from toolbox.registry import ToolRegistry


def test_default_member_profile(tmp_path):
    node = load_node(Path(__file__).resolve().parents[1], 'agent_table.member')
    assert node.persistent and node.tool_access.mode == 'allowlist'
    assert node.skill_access.mode == node.memory_access.mode == 'none'
    registry = ToolRegistry(workspace_root=tmp_path, tools_dir=tmp_path / 'tools')
    docs = {'mcp_context7_resolve-library-id', 'mcp_context7_query-docs', 'search_web'}
    for name in docs | {'unrelated_plugin'}:
        registry.register_builtin_tool(name, '', {'type': 'object'}, Mock())
    for spec in TOOLS:
        registry.register_builtin_tool(**spec)
    allowed, specs = build_node_tool_specs(node=node, registry=registry)
    coding = {'list_dir', 'grep', 'read_file', 'write_file', 'apply_diff', 'execute_command'}
    assert allowed == coding | docs | {spec['name'] for spec in TOOLS}
    visible = {spec['function']['name'] for spec in specs}
    assert {'spawn_worker', 'manage_workers', 'compact_context'} <= visible
    assert _permitted(node, 'spawn_table', {'objective': 'review'})


def test_member_cross_task_payload_appends_instructions_once():
    root = Path(__file__).resolve().parents[1]
    node = copy(load_node(root, 'agent_table.member'))
    provider = DeepSeekProvider(http=Mock(), api_key='offline')
    history = []
    previous = []
    for phase in ('discussion', 'work', 'review'):
        instruction = f'[Table A] {phase}: unique task'
        system = assemble_prompt(root, node, variables={'instruction': instruction})
        messages, _ = assemble_messages_with_injections(
            workspace_root=root, system_prompt=system, history=history, instruction=instruction)
        payload = provider.build_payload(messages, tool_mode='native')['messages']
        assert payload[:len(previous)] == previous
        assert [m['role'] for m in payload if instruction in str(m.get('content'))] == ['user']
        if previous:
            assert payload[-2]['role'] == 'tool'
            assert payload[-3]['reasoning_content'] == 'check'
        previous = payload
        history = [*messages[1:], {
            'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': phase, 'name': 'table_read', 'arguments': {}}],
            '_meta': {'provider': 'deepseek', 'metadata': {'deepseek': {'reasoning_content': 'check'}}},
        }, {'role': 'tool', 'tool_call_id': phase, 'name': 'table_read', 'content': '{"unread":0}'}]

    # A future dynamic section must stay after history, not in the cached system.
    assert '# %%DYNAMIC%%' in node.prompt
    node.prompt += '\nCurrent workspace: {{workspace_root}}'
    blocks = assemble_prompt(root, node, variables={'instruction': 'next'})
    assert blocks[0] == system[0] and str(root) in blocks[1]['content']
    messages, _ = assemble_messages_with_injections(
        workspace_root=root, system_prompt=blocks, history=history, instruction='next')
    assert messages[0] == system[0] and messages[-2]['content'] == 'next'
    assert str(root) in messages[-1]['content']

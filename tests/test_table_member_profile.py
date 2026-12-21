"""Default Table members get only coding, documentation and collaboration tools."""
from pathlib import Path
from unittest.mock import Mock

from engine.builtin.agent_table.routes import _permitted
from engine.builtin.agent_table.tools import TOOLS
from engine.inference.pseudo_tools import build_node_tool_specs
from engine.node import load_node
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

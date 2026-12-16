from __future__ import annotations

import fnmatch
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from clonoth_runtime import classify_path, parse_extra_roots
from toolbox.shells import PRIVILEGED_SHELLS, canonical_name as canonical_shell_name

from .types import SafetyLevel


logger = logging.getLogger(__name__)


# [AutoC 2026-06-30] Git push writes to a remote repository. It must keep a
# human approval step even when execute_command is otherwise configured as auto.
_GIT_REMOTE_PUSH_PATTERN = r"(?:^|[;&|()\n])\s*(?:(?:sudo|command|time)\s+)*(?:env\s+\S+\s+)*git(?:\s+(?:-[A-Za-z](?:\s+\S+)?|--[A-Za-z0-9][A-Za-z0-9-]*(?:=\S+)?))*\s+push(?:\s|$)"


@dataclass
class PolicyDecision:
    safety_level: SafetyLevel
    reason: str
    trust_level: str = ""  # 'workspace' | 'trusted' | 'external' | '' (non-path ops)


def _default_policy_dict() -> dict[str, Any]:
    """Built-in default policy.

    注意：在不引入 OS 沙盒的前提下，这套策略不是强安全边界；
    它是控制面约束和人类确认的执行规范。

    命令审核采用双层机制：
    1. cmd_reviewer 节点做 AI 前置审核；
    2. Supervisor 继续做人类审批与硬规则兜底。

    AI 审核不能替代人类审批。
    """

    return {
        "version": 1,
        "extra_roots": [],
        "read_file": {
            "default": "auto",
            "rules": [
                {"pattern": ".env", "decision": "deny", "reason": "do not allow reading dotenv secrets"},
                {"pattern": "**/.env", "decision": "deny", "reason": "do not allow reading dotenv secrets"},
                {"pattern": ".env.example", "decision": "auto", "reason": "dotenv template is safe to read"},
                {"pattern": "**/.env.example", "decision": "auto", "reason": "dotenv template is safe to read"},
                {"pattern": ".env.*", "decision": "approval_required", "reason": "reading dotenv variants requires approval"},
                {"pattern": "**/.env.*", "decision": "approval_required", "reason": "reading dotenv variants requires approval"},
                {"pattern": "data/.admin_token", "decision": "approval_required", "reason": "reading admin token requires approval"},
                {"pattern": "data/web_auth.json", "decision": "approval_required", "reason": "reading web auth credentials requires approval"},
                {"pattern": "data/config.yaml", "decision": "approval_required", "reason": "reading provider config requires approval"},
                {"pattern": "data/mcp_clients.yaml", "decision": "approval_required", "reason": "reading MCP client config requires approval"},
                {"pattern": "data/remote_workers.yaml", "decision": "approval_required", "reason": "reading remote worker credentials requires approval"},
                {"pattern": "data/keys*", "decision": "approval_required", "reason": "reading credential files requires approval"},
                {"pattern": "data/keys/**", "decision": "approval_required", "reason": "reading credential files requires approval"},
                {"pattern": "data/*key*", "decision": "approval_required", "reason": "reading credential files requires approval"},
            ],
        },
        "write_file": {
            "default": "auto",
            "rules": [
                {"pattern": "tools/**", "decision": "approval_required", "reason": "creating/updating tools requires approval"},
                {"pattern": "plugins/**", "decision": "approval_required", "reason": "plugin code changes require approval"},
                {"pattern": "config/runtime.yaml", "decision": "auto", "reason": "runtime tuning config"},
                {"pattern": "config/dynamic_context.yaml", "decision": "approval_required", "reason": "dynamic context expression changes require approval"},
                {"pattern": "config/nodes/**", "decision": "approval_required", "reason": "node definition changes affect execution, prompts, and model selection"},
                {"pattern": "data/config.yaml", "decision": "approval_required", "reason": "config changes require approval"},
                {"pattern": "data/policy.yaml", "decision": "deny", "reason": "policy is high-risk (human-only)"},
                {"pattern": "data/events.jsonl", "decision": "deny", "reason": "event log is append-only; never modify"},
                {"pattern": "data/schedules.yaml", "decision": "approval_required", "reason": "schedule changes require approval"},
                {"pattern": "data/mcp_clients.yaml", "decision": "approval_required", "reason": "MCP client changes require approval"},
                {"pattern": "data/.admin_token", "decision": "approval_required", "reason": "admin token changes require approval"},
                {"pattern": "data/web_auth.json", "decision": "approval_required", "reason": "web auth config changes require approval"},
                {"pattern": "data/remote_workers.yaml", "decision": "approval_required", "reason": "remote worker config changes require approval"},
                {"pattern": "data/keys*", "decision": "approval_required", "reason": "credential file changes require approval"},
                {"pattern": "data/keys/**", "decision": "approval_required", "reason": "credential file changes require approval"},
                {"pattern": "data/*key*", "decision": "approval_required", "reason": "credential file changes require approval"},
                {"pattern": "engine/**", "decision": "approval_required", "reason": "engine source changes require approval"},
                {"pattern": "supervisor/**", "decision": "approval_required", "reason": "supervisor source changes require approval"},
                {"pattern": "toolbox/**", "decision": "approval_required", "reason": "toolbox source changes require approval"},
                {"pattern": "providers/**", "decision": "approval_required", "reason": "provider source changes require approval"},
                {"pattern": "shell/**", "decision": "approval_required", "reason": "shell source changes require approval"},
                {"pattern": "clonoth_runtime.py", "decision": "approval_required", "reason": "runtime lib changes require approval"},
                {"pattern": "main.py", "decision": "approval_required", "reason": "entrypoint changes require approval"},
                {"pattern": ".env", "decision": "deny", "reason": "do not allow writing dotenv secrets"},
                {"pattern": "**/.env", "decision": "deny", "reason": "do not allow writing dotenv secrets"},
                {"pattern": ".env.example", "decision": "auto", "reason": "dotenv template is safe to edit"},
                {"pattern": "**/.env.example", "decision": "auto", "reason": "dotenv template is safe to edit"},
                {"pattern": ".env.*", "decision": "approval_required", "reason": "writing dotenv variants requires approval"},
                {"pattern": "**/.env.*", "decision": "approval_required", "reason": "writing dotenv variants requires approval"},
            ],
        },
        "execute_command": {
            "default": "approval_required",
            "approval_patterns": [
                _GIT_REMOTE_PUSH_PATTERN,
            ],
            "deny_patterns": [
                r"\brm\s+-rf\s+/",
                r"\brm\s+-rf\s+~",
                r"\brm\s+-rf\s+\*",
                r"\bformat\b",
                r"\bmkfs\b",
                r"\bfdisk\b",
                r"\bdd\s+if=/dev/zero\b",
                r"\bshutdown\b",
                r"\breboot\b",
            ],
        },
        "restart": {
            "default": "approval_required",
        },
        # [AutoC 2026-08-10] 工具级审批：所有真实工具调用先过 policy。
        # 伪工具（finish / intermediate_reply 等）不经过 registry，天然跳过。
        # 内部已有路径/命令级审批的工具配 auto，避免双重拦截；
        # 其余工具（生图、记忆、MCP 等）默认 approval_required，由前端/Discord
        # 按 trust_level（空 = 无路径）+ 用户偏好自动批准或弹人工审批。
        "tools": {
            "default": "approval_required",
            "rules": [
                {"name": "read_file", "decision": "auto", "reason": "路径级审批在工具内部处理"},
                {"name": "write_file", "decision": "auto", "reason": "路径级审批在工具内部处理"},
                {"name": "apply_diff", "decision": "auto", "reason": "路径级审批在工具内部处理"},
                {"name": "execute_command", "decision": "auto", "reason": "命令级审批在工具内部处理"},
                {"name": "request_restart", "decision": "auto", "reason": "restart 审批在工具内部处理（强制人工）"},
                {"name": "grep", "decision": "auto", "reason": "只读，replace 模式内部审批"},
                {"name": "list_dir", "decision": "auto", "reason": "只读目录"},
                {"name": "search_in_files", "decision": "auto", "reason": "只读搜索"},
                {"name": "create_schedule", "decision": "auto", "reason": "内部 write_file 审批 data/schedules.yaml"},
                {"name": "list_schedules", "decision": "auto", "reason": "只读定时任务列表"},
                {"name": "delete_schedule", "decision": "auto", "reason": "内部 write_file 审批 data/schedules.yaml"},
                {"name": "manage_schedule", "decision": "auto", "reason": "list只读，upsert/delete内部 write_file 审批 data/schedules.yaml"},
                {"name": "delete_skill", "decision": "auto", "reason": "内部 write_file 审批 skills/**"},
                {"name": "manage_memory", "decision": "auto", "reason": "记忆读写是高频操作，dream/extractor 无人值守"},
                {"name": "save_memory", "decision": "auto", "reason": "记忆读写是高频操作，dream/extractor 无人值守"},
                {"name": "delete_memory", "decision": "auto", "reason": "记忆读写是高频操作，dream/extractor 无人值守"},
                {"name": "list_memories", "decision": "auto", "reason": "只读记忆列表"},
                {"name": "list_skills", "decision": "auto", "reason": "只读技能列表"},
                {"name": "create_or_update_skill", "decision": "auto", "reason": "内部 write_file 审批 skills/**"},
                {"name": "manage_skill", "decision": "auto", "reason": "list只读，upsert/delete内部 write_file 审批 skills/**"},
                {"name": "list_mcp_clients", "decision": "auto", "reason": "只读 MCP 客户端列表"},
                {"name": "create_or_update_mcp_client", "decision": "auto", "reason": "内部 write_file 审批 data/mcp_clients.yaml"},
                {"name": "delete_mcp_client", "decision": "auto", "reason": "内部 write_file 审批 data/mcp_clients.yaml"},
                {"name": "manage_mcp_client", "decision": "auto", "reason": "list只读，upsert/delete内部 write_file 审批 data/mcp_clients.yaml"},
                {"name": "manage_tool", "decision": "auto", "reason": "reload只读，upsert内部 write_file 审批 tools/**"},
                {"name": "read_media", "decision": "auto", "reason": "只读媒体分析"},
                {"name": "read_image", "decision": "auto", "reason": "只读图像分析"},
                {"name": "read_video", "decision": "auto", "reason": "只读视频分析"},
                {"name": "create_agent", "decision": "auto", "reason": "内部 write_file 审批 config/nodes/**"},
            ],
        },
    }


def _to_safety_level(s: str) -> SafetyLevel:
    v = (s or "").strip()
    try:
        return SafetyLevel(v)
    except Exception:
        return SafetyLevel.deny


@dataclass(frozen=True)
class _CompiledPolicy:
    extra_roots: tuple[Path, ...]
    read_default: SafetyLevel
    write_default: SafetyLevel
    restart_default: SafetyLevel
    command_default: SafetyLevel
    tool_default: SafetyLevel
    read_rules: tuple[tuple[str, SafetyLevel, str], ...]
    write_rules: tuple[tuple[str, SafetyLevel, str], ...]
    tool_rules: tuple[tuple[str, SafetyLevel, str], ...]
    approval_command_patterns: tuple[re.Pattern[str], ...]
    deny_command_patterns: tuple[re.Pattern[str], ...]


class PolicyEngine:
    """策略引擎。

    - read_file / write_file: 用 glob 规则匹配。
    - execute_command: 先做硬拒绝，再做人类审批。

    命令的语义审核交给 cmd_reviewer 节点。
    是否真正放行，仍由 Supervisor 的审批流程决定。
    """

    def __init__(
        self,
        *,
        workspace_root: Path,
        policy_path: Path | None = None,
        create_if_missing: bool = True,
    ):
        self._root = workspace_root
        self._policy_path = policy_path or (workspace_root / "data" / "policy.yaml")
        self._lock = threading.RLock()
        self._cached_mtime: float | None = None
        self._has_loaded_valid_file: bool = False

        self._cfg: dict[str, Any] = _default_policy_dict()
        # [AutoC 2026-09-12] 先编译内置安全默认，再碰文件系统，保证文件缺失、
        # 不可读或首次启动即损坏时，敏感路径仍受内置规则保护。
        self._snapshot: _CompiledPolicy = self._build_snapshot(self._cfg)

        if create_if_missing:
            self._ensure_policy_file_exists()
        self._reload_if_needed(force=True, initial=True)

    @property
    def extra_roots(self) -> list[Path]:
        """Public read access for attachment trust resolution."""
        snap = self._get_snapshot()
        return list(snap.extra_roots)

    def _ensure_policy_file_exists(self) -> None:
        if self._policy_path.exists():
            return
        try:
            self._policy_path.parent.mkdir(parents=True, exist_ok=True)
            text = yaml.safe_dump(_default_policy_dict(), sort_keys=False, allow_unicode=True)
            self._policy_path.write_text(text, encoding="utf-8")
        except Exception:
            pass

    def _get_snapshot(self) -> _CompiledPolicy:
        self._reload_if_needed()
        return self._snapshot

    def _reload_if_needed(self, *, force: bool = False, initial: bool = False) -> None:
        try:
            st = self._policy_path.stat()
            if not self._policy_path.is_file():
                return
            mtime = float(st.st_mtime)
        except Exception:
            return

        if not force and self._cached_mtime is not None and mtime == self._cached_mtime:
            return

        with self._lock:
            if not force and self._cached_mtime is not None and mtime == self._cached_mtime:
                return

            try:
                raw_text = self._policy_path.read_text(encoding="utf-8")
                loaded = yaml.safe_load(raw_text)
            except Exception as exc:
                logger.warning("policy reload failed (keeping active policy): %s", exc)
                self._cached_mtime = mtime
                return

            if not isinstance(loaded, dict):
                if self._has_loaded_valid_file and not initial:
                    logger.warning(
                        "policy file %s is empty or not a YAML mapping; keeping last valid policy",
                        self._policy_path,
                    )
                    self._cached_mtime = mtime
                    return
                data = _default_policy_dict()
            else:
                # [AutoC 2026-08-31] 顶层节合并：文件只覆盖它声明的节，缺失的节
                # 回退到内置默认。
                merged = _default_policy_dict()
                for key, value in loaded.items():
                    # [AutoC 2026-09-12] 顶层节类型损坏（如 read_file: "oops"）不能被
                    # 当成"回退到 auto"：保留内置安全节，只让合法映射覆盖它。
                    if key in merged and isinstance(merged[key], dict) and not isinstance(value, dict):
                        continue
                    merged[key] = value
                data = merged

            try:
                snapshot = self._build_snapshot(data)
            except re.error as exc:
                logger.warning(
                    "policy regex compilation failed in %s (keeping active policy): %s",
                    self._policy_path, exc,
                )
                self._cached_mtime = mtime
                return

            self._cfg = data
            self._snapshot = snapshot
            self._cached_mtime = mtime
            if isinstance(loaded, dict):
                self._has_loaded_valid_file = True

    @staticmethod
    def _compile_rules(section: dict[str, Any]) -> tuple[SafetyLevel, tuple[tuple[str, SafetyLevel, str], ...]]:
        default_s = str(section.get("default", "deny"))
        default = _to_safety_level(default_s)

        rules: list[tuple[str, SafetyLevel, str]] = []
        raw_rules = section.get("rules")
        if isinstance(raw_rules, list):
            for r in raw_rules:
                if not isinstance(r, dict):
                    continue
                pat = str(r.get("pattern", "")).strip()
                dec = _to_safety_level(str(r.get("decision", "deny")))
                reason = str(r.get("reason", ""))
                if not pat:
                    continue
                rules.append((pat, dec, reason))
        return default, tuple(rules)

    def _build_snapshot(self, cfg: dict[str, Any]) -> _CompiledPolicy:
        extra_roots = tuple(parse_extra_roots(self._root, cfg.get("extra_roots")))

        read_sec = cfg.get("read_file")
        if isinstance(read_sec, dict):
            read_default, read_rules = self._compile_rules(read_sec)
        else:
            read_default, read_rules = SafetyLevel.auto, ()

        write_sec = cfg.get("write_file")
        if isinstance(write_sec, dict):
            write_default, write_rules = self._compile_rules(write_sec)
        else:
            write_default, write_rules = SafetyLevel.auto, ()

        cmd_sec = cfg.get("execute_command")
        if isinstance(cmd_sec, dict):
            command_default = _to_safety_level(str(cmd_sec.get("default", "approval_required")))
            approval_pats = cmd_sec.get("approval_patterns")
            deny_pats = cmd_sec.get("deny_patterns")
        else:
            command_default = SafetyLevel.approval_required
            approval_pats = None
            deny_pats = None

        approval_sources = [_GIT_REMOTE_PUSH_PATTERN]
        approval_sources.extend(
            p for p in (approval_pats if isinstance(approval_pats, list) else [])
            if isinstance(p, str) and p.strip()
        )
        approval_command_patterns = tuple(
            re.compile(p, re.IGNORECASE) for p in dict.fromkeys(approval_sources)
        )

        deny_command_patterns = tuple(
            re.compile(p, re.IGNORECASE)
            for p in (deny_pats if isinstance(deny_pats, list) else [])
            if isinstance(p, str) and p.strip()
        )

        restart_sec = cfg.get("restart")
        if isinstance(restart_sec, dict):
            restart_default = _to_safety_level(str(restart_sec.get("default", "approval_required")))
        else:
            restart_default = SafetyLevel.approval_required

        tool_sec = cfg.get("tools")
        if isinstance(tool_sec, dict):
            tool_default = _to_safety_level(str(tool_sec.get("default", "approval_required")))
            t_rules: list[tuple[str, SafetyLevel, str]] = []
            for r in (tool_sec.get("rules") if isinstance(tool_sec.get("rules"), list) else []):
                if not isinstance(r, dict):
                    continue
                pat = str(r.get("name", "")).strip()
                dec = _to_safety_level(str(r.get("decision", "deny")))
                if not pat:
                    continue
                t_rules.append((pat, dec, str(r.get("reason", ""))))
            tool_rules = tuple(t_rules)
        else:
            tool_default = SafetyLevel.approval_required
            tool_rules = ()

        return _CompiledPolicy(
            extra_roots=extra_roots,
            read_default=read_default,
            write_default=write_default,
            restart_default=restart_default,
            command_default=command_default,
            tool_default=tool_default,
            read_rules=read_rules,
            write_rules=write_rules,
            tool_rules=tool_rules,
            approval_command_patterns=approval_command_patterns,
            deny_command_patterns=deny_command_patterns,
        )

    def _resolve_relpath(
        self,
        path_str: str,
        extra_roots: tuple[Path, ...],
        *,
        workspace: Path | None = None,
    ) -> tuple[Path | None, str, str]:
        return classify_path(self._root, list(extra_roots), path_str, workspace=workspace)

    @staticmethod
    def _match_rules(
        rel: str,
        rules: tuple[tuple[str, SafetyLevel, str], ...] | list[tuple[str, SafetyLevel, str]],
        default: SafetyLevel,
    ) -> PolicyDecision:
        for pat, dec, reason in rules:
            if fnmatch.fnmatchcase(rel, pat):
                return PolicyDecision(dec, reason or f"matched rule: {pat}")
        return PolicyDecision(default, "default policy")

    _SEVERITY = {SafetyLevel.auto: 0, SafetyLevel.approval_required: 1, SafetyLevel.deny: 2}

    def _install_root_rel(self, resolved: Path) -> str | None:
        """Path relative to the installation root, or None when it is outside."""
        try:
            return resolved.relative_to(self._root.resolve()).as_posix()
        except (ValueError, OSError):
            return None

    def _with_install_root_rules(
        self,
        decision: PolicyDecision,
        resolved: Path,
        rel: str,
        rules: tuple[tuple[str, SafetyLevel, str], ...] | list[tuple[str, SafetyLevel, str]],
    ) -> PolicyDecision:
        """Re-apply the rules against the installation-root-relative path."""
        root_rel = self._install_root_rel(resolved)
        if root_rel is None or root_rel == rel:
            return decision
        # default=auto here means "no opinion": only an actual rule may escalate.
        guarded = self._match_rules(root_rel, rules, SafetyLevel.auto)
        if self._SEVERITY[guarded.safety_level] > self._SEVERITY[decision.safety_level]:
            return PolicyDecision(guarded.safety_level, guarded.reason, decision.trust_level)
        return decision

    def evaluate_read_file(self, *, path: str, workspace: Path | None = None) -> PolicyDecision:
        snap = self._get_snapshot()
        resolved, rel, trust_level = self._resolve_relpath(path, snap.extra_roots, workspace=workspace)
        if resolved is None:
            return PolicyDecision(SafetyLevel.deny, rel, trust_level="external")
        default = snap.read_default
        if trust_level == "external":
            default = SafetyLevel.approval_required
        decision = self._match_rules(rel, snap.read_rules, default)
        decision = self._with_install_root_rules(decision, resolved, rel, snap.read_rules)
        decision.trust_level = trust_level
        return decision

    def evaluate_write_file(self, *, path: str, workspace: Path | None = None) -> PolicyDecision:
        snap = self._get_snapshot()
        resolved, rel, trust_level = self._resolve_relpath(path, snap.extra_roots, workspace=workspace)
        if resolved is None:
            return PolicyDecision(SafetyLevel.deny, rel, trust_level="external")
        default = snap.write_default
        if trust_level == "external":
            default = SafetyLevel.approval_required
        decision = self._match_rules(rel, snap.write_rules, default)
        decision = self._with_install_root_rules(decision, resolved, rel, snap.write_rules)
        decision.trust_level = trust_level
        return decision

    def evaluate_execute_command(self, *, command: str, shell: Any = None) -> PolicyDecision:
        snap = self._get_snapshot()
        cmd = command.strip()
        if not cmd:
            return PolicyDecision(SafetyLevel.deny, "empty command")

        for pat in snap.deny_command_patterns:
            if pat.search(cmd):
                return PolicyDecision(SafetyLevel.deny, f"command denied by pattern: {pat.pattern}")

        # Privileged shells run under another identity (Shizuku = Android shell
        # user, which can reach Android/data and pm/am). command_default: auto
        # must not silently extend to them.
        shell_name = canonical_shell_name(shell)
        if shell_name in PRIVILEGED_SHELLS:
            return PolicyDecision(SafetyLevel.approval_required, f"{shell_name} shell runs with elevated identity and requires approval")

        for pat in snap.approval_command_patterns:
            if pat.search(cmd):
                return PolicyDecision(SafetyLevel.approval_required, "git push to remote requires approval")

        if snap.command_default == SafetyLevel.auto:
            return PolicyDecision(SafetyLevel.auto, "command auto-allowed by default")
        if snap.command_default == SafetyLevel.deny:
            return PolicyDecision(SafetyLevel.deny, "command denied by default")
        return PolicyDecision(SafetyLevel.approval_required, "command requires approval")

    def evaluate_restart(self, *, target: str) -> PolicyDecision:
        snap = self._get_snapshot()
        if target not in {"engine", "all"}:
            return PolicyDecision(SafetyLevel.deny, f"unknown restart target: {target}")
        if snap.restart_default == SafetyLevel.auto:
            return PolicyDecision(SafetyLevel.auto, f"restart {target} auto-allowed")
        if snap.restart_default == SafetyLevel.deny:
            return PolicyDecision(SafetyLevel.deny, f"restart {target} denied")
        return PolicyDecision(SafetyLevel.approval_required, f"restart {target} requires approval")

    def evaluate_tool(self, *, name: str, arguments: dict[str, Any] | None = None) -> PolicyDecision:
        """工具级审批：按工具名匹配 tools 配置段规则。"""
        snap = self._get_snapshot()
        name = str(name or "").strip()
        if not name:
            return PolicyDecision(SafetyLevel.deny, "empty tool name")
        for pat, dec, reason in snap.tool_rules:
            if fnmatch.fnmatchcase(name, pat):
                return PolicyDecision(dec, reason or f"matched tool rule: {pat}")
        return PolicyDecision(snap.tool_default, "default tool policy")

    def evaluate(self, *, op: str, parameters: dict[str, Any], workspace: Path | None = None) -> PolicyDecision:
        if op == "read_file":
            return self.evaluate_read_file(path=str(parameters.get("path", "")), workspace=workspace)
        if op == "write_file":
            return self.evaluate_write_file(path=str(parameters.get("path", "")), workspace=workspace)
        if op == "execute_command":
            return self.evaluate_execute_command(
                command=str(parameters.get("command", "")),
                shell=parameters.get("shell"),
            )
        if op == "restart":
            return self.evaluate_restart(target=str(parameters.get("target", "")))
        if op == "tool_call":
            return self.evaluate_tool(
                name=str(parameters.get("tool_name", "")),
                arguments=parameters.get("arguments") if isinstance(parameters.get("arguments"), dict) else None,
            )
        return PolicyDecision(SafetyLevel.deny, f"unknown op: {op}")

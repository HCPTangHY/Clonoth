"""Cross-platform command shells for ``execute_command``.

Why: the model may pick a different command interpreter per call. The choice
changes the command syntax and, for ``shizuku``, the security identity that
runs the command (the Android shell user instead of the Clonoth process). Tool
schema, approval identity and policy must therefore agree on one shell name.

How: profiles are static descriptors; availability is probed once per process
from the host (``shutil.which`` plus known install paths). A resolved profile
reduces to one of two launch shapes the runner understands: a shell string
(``create_subprocess_shell``) or an explicit argv (``create_subprocess_exec``).

Purpose: one extra tool argument, no per-platform branching in the tool body.
"""
from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

#: Shells whose commands run under a different (more privileged) identity.
PRIVILEGED_SHELLS = frozenset({"shizuku"})


class ShellUnavailable(ValueError):
    """Raised when the requested shell cannot run on this host."""


@dataclass(frozen=True)
class ResolvedShell:
    name: str
    label: str
    syntax: str
    #: None means "the platform default interpreter": /bin/sh on POSIX,
    #: %COMSPEC% /c on Windows.
    argv_prefix: tuple[str, ...] | None
    privileged: bool = False


_SYNTAX = {
    "sh": "POSIX sh syntax",
    "bash": "bash syntax",
    "cmd": "cmd.exe syntax",
    "powershell": "Windows PowerShell syntax",
    "pwsh": "PowerShell 7+ syntax",
    "gitbash": "bash syntax with MSYS paths such as /c/Users",
    "shizuku": "POSIX sh syntax executed as the Android shell user",
}

_LABELS = {
    "sh": "POSIX sh",
    "bash": "Bash",
    "cmd": "cmd.exe",
    "powershell": "Windows PowerShell",
    "pwsh": "PowerShell 7+",
    "gitbash": "Git Bash",
    "shizuku": "Shizuku shell",
}

#: Accepted spellings that are not profile names themselves.
_ALIASES = {
    "sh.exe": "sh",
    "dash": "sh",
    "mksh": "sh",
    "bash.exe": "bash",
    "git-bash": "gitbash",
    "git bash": "gitbash",
    "cmd.exe": "cmd",
    "powershell.exe": "powershell",
    "pwsh.exe": "pwsh",
    "rish": "shizuku",
}

_POWERSHELL_ARGS = ("-NoProfile", "-NonInteractive", "-Command")


def is_windows() -> bool:
    return os.name == "nt"


def is_android() -> bool:
    if os.name != "posix":
        return False
    if os.environ.get("ANDROID_ROOT") or os.environ.get("ANDROID_DATA"):
        return True
    if hasattr(sys, "getandroidapilevel"):
        return True
    return Path("/system/build.prop").exists()


@lru_cache(maxsize=1)
def git_bash_path() -> str:
    """Locate Git for Windows' bash without picking up the WSL launcher.

    Why: ``bash`` on PATH may be ``C:\\Windows\\System32\\bash.exe``, which starts
    WSL rather than Git Bash. How: derive candidate paths from the Git install
    directory. Purpose: the ``gitbash`` profile really means Git Bash.
    """
    if not is_windows():
        return ""
    candidates: list[Path] = []
    for env_name in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env_name)
        if not base:
            continue
        candidates.append(Path(base) / "Git" / "bin" / "bash.exe")
        candidates.append(Path(base) / "Programs" / "Git" / "bin" / "bash.exe")
    git = shutil.which("git")
    if git:
        exe = Path(git)
        for depth in (2, 3):
            root = exe
            for _ in range(depth):
                root = root.parent
            candidates.append(root / "bin" / "bash.exe")
            candidates.append(root / "usr" / "bin" / "bash.exe")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return ""


@lru_cache(maxsize=1)
def available() -> tuple[str, ...]:
    """Shell profile names usable on this host, platform default first."""
    names: list[str] = []
    if is_windows():
        names.append("cmd")
        if shutil.which("powershell"):
            names.append("powershell")
        if shutil.which("pwsh"):
            names.append("pwsh")
        if git_bash_path():
            names.append("gitbash")
    else:
        names.append("sh")
        if shutil.which("bash"):
            names.append("bash")
        if is_android() and shutil.which("rish"):
            names.append("shizuku")
    return tuple(names)


def platform_default() -> str:
    names = available()
    if names:
        return names[0]
    return "cmd" if is_windows() else "sh"


def canonical_name(requested: str | None) -> str:
    key = str(requested or "").strip().lower()
    return _ALIASES.get(key, key)


def _build(name: str, names: tuple[str, ...]) -> ResolvedShell:
    if name in ("sh", "cmd"):
        prefix: tuple[str, ...] | None = None
    elif name == "bash":
        prefix = (shutil.which("bash") or "bash", "-c")
    elif name == "gitbash":
        prefix = (git_bash_path() or "bash", "-c")
    elif name == "powershell":
        prefix = (shutil.which("powershell") or "powershell", *_POWERSHELL_ARGS)
    elif name == "pwsh":
        prefix = (shutil.which("pwsh") or "pwsh", *_POWERSHELL_ARGS)
    elif name == "shizuku":
        prefix = (shutil.which("rish") or "rish", "-c")
    else:
        raise ShellUnavailable(
            f"unknown shell '{name}'; available: {', '.join(names) or 'none'}"
        )
    return ResolvedShell(
        name=name,
        label=_LABELS.get(name, name),
        syntax=_SYNTAX.get(name, ""),
        argv_prefix=prefix,
        privileged=name in PRIVILEGED_SHELLS,
    )


def resolve(requested: str | None = None) -> ResolvedShell:
    """Resolve a requested shell name to a runnable profile.

    Empty input selects the platform default. A ``bash`` request falls back to
    ``gitbash`` on hosts where only Git Bash provides bash.
    """
    names = available()
    raw = str(requested or "").strip()
    if not raw:
        return _build(names[0] if names else platform_default(), names)
    key = canonical_name(raw)
    if key in names:
        return _build(key, names)
    if key == "bash" and "gitbash" in names:
        return _build("gitbash", names)
    raise ShellUnavailable(
        f"shell '{raw}' is not available on this host; available: {', '.join(names) or 'none'}"
    )


def build_launch(shell: ResolvedShell, command: str) -> tuple[str, Any]:
    """Return ``("shell", command)`` or ``("exec", argv)`` for the runner."""
    if shell.argv_prefix is None:
        return "shell", command
    return "exec", [*shell.argv_prefix, command]


def describe() -> str:
    """One-line model-facing description of the shell argument."""
    names = available()
    default = resolve(None)
    parts = [f"Command interpreter. Default: {default.name} ({default.syntax})"]
    others = [f"{n} ({_SYNTAX.get(n, '')})" for n in names if n != default.name]
    if others:
        parts.append("Also available: " + ", ".join(others))
    if "shizuku" in names:
        parts.append("shizuku runs as the Android shell user and always requires approval")
    return ". ".join(parts) + "."


def extend_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return *schema* with a host-specific ``shell`` property."""
    properties = dict(schema.get("properties") or {})
    properties["shell"] = {
        "type": "string",
        "enum": list(available()),
        "description": describe(),
    }
    return {**schema, "properties": properties}

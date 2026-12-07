"""Permission tiers: classify every tool call as ALLOW, ASK (needs the user) or DENY.

This is a pure function of (tool, input, roots) so it is easy to test. It runs from a
`PreToolUse` hook, which the Agent SDK calls for *every* tool call, including ones Claude Code
would otherwise auto-approve.

Limits: shell commands are classified by their text, like Claude Code's own Bash rules. That
stops accidents and obvious misuse; it is not an OS sandbox.
"""

from __future__ import annotations

import fnmatch
import re
import shlex
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePath
from typing import Any
from urllib.parse import urlparse


class Tier(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class Decision:
    tier: Tier
    reason: str
    label: str


SECRET_GLOBS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.pfx",
    "*.p12",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".netrc",
    ".pypirc",
    ".npmrc",
    "credentials",
    "credentials.*",
    ".credentials.json",
    "secrets.*",
    "*.kdbx",
)
SECRET_ALLOWED = ("*.example", "*.sample", "*.template")
SECRET_DIRS = (".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker", ".claude")

_SYSTEM_PREFIXES = (
    "c:/windows",
    "c:/program files",
    "c:/program files (x86)",
    "c:/programdata",
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/boot",
    "/sys",
    "/proc",
)

READ_TOOLS = frozenset({"Read", "Glob", "Grep", "LS", "NotebookRead"})
WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
SAFE_TOOLS = frozenset(
    {
        "TodoWrite",
        "Task",
        "Agent",
        "BashOutput",
        "KillShell",
        "KillBash",
        "TaskOutput",
        "TaskStop",
        "WebSearch",
        "ToolSearch",
        "StructuredOutput",
        "ExitPlanMode",
    }
)

# --- shell command patterns ----------------------------------------------------------

_DENY_SHELL = [
    (r"\b(shutdown|reboot|poweroff|halt)\b", "system power control"),
    (r"\b(diskpart|bcdedit|mkfs\S*|fdisk|format\s+[a-z]:)", "disk/boot administration"),
    (r"\breg(\.exe)?\s+(add|delete|import|load|restore)\b", "registry modification"),
    (r"\b(Set|New|Remove)-ItemProperty\b.*\bHK(LM|CU|EY_)", "registry modification"),
    (r"\bregedit\b", "registry modification"),
    (r"\b(sudo|runas|doas|su\s+-)\b", "privilege escalation"),
    (r"\bStart-Process\b.*-Verb\s+RunAs", "privilege escalation"),
    (r"\bSet-ExecutionPolicy\b", "system policy change"),
    (r"\b(takeown|icacls|cacls)\b", "ownership/ACL change"),
    (r"\bnet(\.exe)?\s+(user|localgroup|share)\b", "account administration"),
    (r"\b(sc(\.exe)?|Stop-Service|Set-Service|New-Service)\s", "service control"),
    (r"\b(schtasks|crontab)\b", "scheduled tasks"),
    (r"\bcmdkey\b|\bsecurity\s+find-\w+-password\b|\bGet-StoredCredential\b", "credential store"),
    (r"\brm\s+-[a-z]*r[a-z]*\s+(/|~|\$HOME|[a-z]:[\\/]?)\s*($|[;&|])", "recursive delete of root"),
    (r"\bRemove-Item\b.*-Recurse.*\s([a-z]:\\?|~|\$HOME)\s*($|[;&|])", "recursive delete of root"),
    (r"(\$env:|\$|%)\w*(API_?KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)\w*", "reads a secret variable"),
    (r"(^|[;&|]\s*)(printenv|env|set)\s*($|[;&|])", "dumps environment (may contain secrets)"),
    (r"\b(Get-ChildItem|gci|ls|dir)\s+env:", "dumps environment (may contain secrets)"),
    (r"(^|[\s'\"/\\])\.(ssh|aws|azure|gnupg|kube)([/\\]|\b)", "touches a credential directory"),
    (r"\.claude[/\\]\.credentials|\.crew[/\\]daemon\.json", "touches crew/Claude credentials"),
    (
        r"(^|[\s'\"/\\])\.env(?!\.(example|sample|template)\b)(\.[\w-]+)?(?![\w.-])",
        "touches a .env secrets file",
    ),
    (r"(^|[\s'\"/\\])(id_rsa|id_ed25519|id_ecdsa)", "touches a private key"),
]

_ASK_SHELL = [
    (r"\bgit\s+push\b", "git push"),
    (
        r"\bgit\s+(reset\s+--hard|clean\s+-\w*f|branch\s+-D|checkout\s+--\s|restore\b)",
        "discards git work",
    ),
    (r"(^|[;&|]\s*)(rm|del|erase|rmdir|rd|unlink|shred)\s", "deletes files"),
    (r"\bRemove-Item\b|\bri\s", "deletes files"),
    (r"\b(npm|pnpm|yarn)\s+(i|install|add)\b[^;&|]*\s(-g|--global)\b", "global package install"),
    (r"\byarn\s+global\s+add\b", "global package install"),
    (r"\b(pip|pip3)\s+install\b[^;&|]*--user\b", "user-wide pip install"),
    (r"\b(uv\s+tool|pipx)\s+install\b", "global tool install"),
    (
        r"\b(winget|choco|scoop|brew|apt(-get)?|dnf|yum|pacman)\s+(install|upgrade|remove)\b",
        "system package manager",
    ),
    (r"\bInstall-(Module|Package|Script)\b", "system package install"),
    (
        r"\b(npm|pnpm|yarn)\s+publish\b|\b(twine\s+upload|uv\s+publish|poetry\s+publish)\b",
        "publishes a package",
    ),
    (
        r"\b(aws|gcloud|az|doctl|heroku|flyctl|vercel|netlify|stripe|terraform)\s",
        "cloud/paid service CLI",
    ),
    (r"\bdocker\s+(push|login)\b", "pushes to a registry"),
    (r"\bgh\s+(pr|issue|release|repo|api|gist)\b", "acts on GitHub"),
    (r"\b(ssh|scp|sftp|ftp|telnet|nc|ncat|rsync)\s", "remote connection"),
]

_URL = re.compile(r"https?://[^\s'\"<>|;&)]+", re.IGNORECASE)
_NET_CMD = re.compile(
    r"\b(curl|wget|Invoke-WebRequest|iwr|Invoke-RestMethod|irm|httpie|http)\b", re.IGNORECASE
)
_ABS_WIN = re.compile(r"(?<![\w/])([a-zA-Z]:[\\/][^\s'\";&|]*)")
_ABS_POSIX_DRIVE = re.compile(r"(?<![\w.])(/[a-zA-Z]/[^\s'\";&|]*)")


def _norm(p: PurePath | str) -> str:
    return str(p).replace("\\", "/").rstrip("/").lower()


def _host_allowed(host: str, allowlist: list[str]) -> bool:
    host = host.lower().split(":")[0]
    return any(host == h.lower() or host.endswith("." + h.lower()) for h in allowlist)


@dataclass
class Policy:
    network_allowlist: list[str] = field(default_factory=list)
    extra_secret_globs: list[str] = field(default_factory=list)
    # crew's own state dir (daemon token, DB) is off limits, except the task worktrees in it.
    protected_dirs: list[Path] = field(default_factory=list)
    exempt_dirs: list[Path] = field(default_factory=list)

    # --- paths ----------------------------------------------------------------

    def is_secret(self, path: PurePath) -> bool:
        name = path.name.lower()
        if any(fnmatch.fnmatch(name, g) for g in SECRET_ALLOWED):
            return False
        if any(fnmatch.fnmatch(name, g) for g in (*SECRET_GLOBS, *self.extra_secret_globs)):
            return True
        parts = {p.lower() for p in path.parts}
        if any(d in parts for d in SECRET_DIRS):
            return True
        p = Path(path)
        return self.inside(p, self.protected_dirs) and not self.inside(p, self.exempt_dirs)

    @staticmethod
    def is_system(path: PurePath) -> bool:
        n = _norm(path)
        return any(n == p or n.startswith(p + "/") for p in _SYSTEM_PREFIXES)

    @staticmethod
    def resolve(raw: str, cwd: Path) -> Path:
        s = raw.strip().strip('"').strip("'")
        m = re.match(r"^/([a-zA-Z])/(.*)$", s)  # Git Bash style /c/Users/...
        if m:
            s = f"{m.group(1)}:/{m.group(2)}"
        p = Path(s).expanduser()
        if not p.is_absolute():
            p = cwd / p
        return Path(_resolve_lexically(p))

    @staticmethod
    def inside(path: Path, roots: list[Path]) -> bool:
        n = _norm(path)
        for r in roots:
            rn = _norm(_resolve_lexically(r))
            if n == rn or n.startswith(rn + "/"):
                return True
        return False

    # --- classification ---------------------------------------------------------

    def classify(
        self,
        tool: str,
        tool_input: dict[str, Any],
        *,
        cwd: Path,
        write_roots: list[Path] | None = None,
        read_roots: list[Path] | None = None,
    ) -> Decision:
        write_roots = write_roots or [cwd]
        read_roots = (read_roots or []) + write_roots
        label = describe(tool, tool_input, cwd)

        if tool in SAFE_TOOLS:
            return Decision(Tier.ALLOW, "safe tool", label)

        if tool in READ_TOOLS or tool in WRITE_TOOLS:
            raw = str(
                tool_input.get("file_path")
                or tool_input.get("notebook_path")
                or tool_input.get("path")
                or "."
            )
            path = self.resolve(raw, cwd)
            if self.is_secret(path):
                return Decision(Tier.DENY, "secret file", label)
            if tool in WRITE_TOOLS:
                if self.is_system(path):
                    return Decision(Tier.DENY, "system location", label)
                if self.inside(path, write_roots):
                    return Decision(Tier.ALLOW, "edit inside workspace", label)
                return Decision(Tier.ASK, "write outside workspace", label)
            if self.inside(path, read_roots):
                return Decision(Tier.ALLOW, "read inside workspace", label)
            if self.is_system(path):
                return Decision(Tier.DENY, "system location", label)
            return Decision(Tier.ASK, "read outside workspace", label)

        if tool in SHELL_TOOLS:
            return self._classify_shell(
                str(tool_input.get("command", "")), cwd, write_roots, read_roots, label
            )

        if tool == "WebFetch":
            host = urlparse(str(tool_input.get("url", ""))).hostname or ""
            if _host_allowed(host, self.network_allowlist):
                return Decision(Tier.ALLOW, "docs/registry host", label)
            return Decision(Tier.ASK, f"network call to {host or 'unknown host'}", label)

        if tool.startswith("mcp__"):
            return Decision(Tier.ASK, "external MCP tool", label)

        return Decision(Tier.ASK, f"unrecognized tool {tool}", label)

    def _classify_shell(
        self, cmd: str, cwd: Path, write_roots: list[Path], read_roots: list[Path], label: str
    ) -> Decision:
        if not cmd.strip():
            return Decision(Tier.ALLOW, "empty command", label)
        for pattern, why in _DENY_SHELL:
            if re.search(pattern, cmd, re.IGNORECASE):
                return Decision(Tier.DENY, why, label)
        for p in self._abs_paths(cmd):
            if self.is_secret(p):
                return Decision(Tier.DENY, "secret file", label)
            if self.is_system(p) and _looks_mutating(cmd):
                return Decision(Tier.DENY, "modifies a system location", label)
        for pattern, why in _ASK_SHELL:
            if re.search(pattern, cmd, re.IGNORECASE):
                return Decision(Tier.ASK, why, label)
        if _NET_CMD.search(cmd) or _URL.search(cmd):
            hosts = [urlparse(u).hostname or "" for u in _URL.findall(cmd)]
            if not hosts or not all(_host_allowed(h, self.network_allowlist) for h in hosts):
                shown = ", ".join(h for h in hosts if h) or "unknown host"
                return Decision(Tier.ASK, f"network call to {shown}", label)
        outside = [
            p
            for p in self._abs_paths(cmd)
            if not self.inside(p, read_roots) and not _is_tool_path(p)
        ]
        if outside:
            return Decision(Tier.ASK, f"command outside workspace ({outside[0]})", label)
        if re.search(r"(^|[\s;&|])cd\s+\.\.", cmd) and not _cd_stays_inside(cmd, cwd, write_roots):
            return Decision(Tier.ASK, "command outside workspace (cd ..)", label)
        return Decision(Tier.ALLOW, "command inside workspace", label)

    def _abs_paths(self, cmd: str) -> list[Path]:
        found = [m.group(1) for m in _ABS_WIN.finditer(cmd)]
        found += [m.group(1) for m in _ABS_POSIX_DRIVE.finditer(cmd)]
        for tok in _split(cmd):
            if tok.startswith("~"):
                found.append(tok)
        return [self.resolve(f, Path.cwd()) for f in found]


def _resolve_lexically(p: Path) -> str:
    """Normalize `..` and separators without touching the filesystem."""
    parts: list[str] = []
    for part in PurePath(p).parts:
        if part == "..":
            if len(parts) > 1:
                parts.pop()
        elif part != ".":
            parts.append(part)
    return str(PurePath(*parts)) if parts else str(p)


def _split(cmd: str) -> list[str]:
    try:
        return shlex.split(cmd, posix=True)
    except ValueError:
        return cmd.split()


def _looks_mutating(cmd: str) -> bool:
    return bool(
        re.search(
            r"\b(rm|del|mv|move|cp|copy|Set-Content|Out-File|Add-Content|New-Item|Remove-Item|"
            r"Copy-Item|Move-Item|tee|chmod|chown|mklink|ln)\b|>",
            cmd,
            re.IGNORECASE,
        )
    )


def _is_tool_path(p: Path) -> bool:
    """Absolute paths to interpreters/tools (e.g. C:/Python312/python.exe) are fine to run."""
    n = _norm(p)
    return n.endswith((".exe", ".cmd", ".bat")) or "/python" in n or "/node" in n


def _cd_stays_inside(cmd: str, cwd: Path, roots: list[Path]) -> bool:
    target = cwd
    for m in re.finditer(r"(?:^|[\s;&|])cd\s+([^\s;&|]+)", cmd):
        target = Path(_resolve_lexically(target / m.group(1)))
    return Policy.inside(target, roots)


def describe(tool: str, tool_input: dict[str, Any], cwd: Path | None = None) -> str:
    """Short human label for a tool call, e.g. `Edit src/api.py` or `Bash: pytest -q`."""

    def rel(raw: object) -> str:
        s = str(raw or "")
        if cwd is not None:
            try:
                return str(Path(s).resolve().relative_to(cwd.resolve())).replace("\\", "/")
            except (ValueError, OSError):
                pass
        return s.replace("\\", "/")

    if tool in SHELL_TOOLS:
        cmd = " ".join(str(tool_input.get("command", "")).split())
        return f"{tool}: {cmd[:90]}{'…' if len(cmd) > 90 else ''}"
    if tool in WRITE_TOOLS or tool in {"Read", "NotebookRead"}:
        return f"{tool} {rel(tool_input.get('file_path') or tool_input.get('notebook_path'))}"
    if tool in {"Glob", "Grep"}:
        return f"{tool} {tool_input.get('pattern', '')}"
    if tool == "WebFetch":
        return f"WebFetch {tool_input.get('url', '')}"
    if tool == "WebSearch":
        return f"WebSearch {tool_input.get('query', '')}"
    if tool.startswith("mcp__"):
        return tool.split("__", 2)[-1]
    return tool

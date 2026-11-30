"""The capable mode: shell commands and edits, inside guardrails.

Design and status: docs/permission-policy.md. Capable runs need the Agent SDK
runner (``LIFEOS_RUNNER=sdk``); ``claude -p`` keeps read-only runs only (#181).
The mode is switched off unless a marker file says that a guardrail check
passed on this computer.

The marker is signed with a key that only the check and the bridge read
(``guardrail-key`` in the private settings folder), so a marker changed by
hand switches the mode off instead of on. It records the Claude Code and
Agent SDK versions the last check verified. A newer version does **not**
switch the mode off (#181): the last verified state holds while the core set
of probes runs again (``guardcheck``), and only a check that *failed*
removes the marker (``switch_off``). Every capable request reads the marker
again.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import shlex
import sys
from importlib import metadata
from pathlib import Path

from . import claude, network, program
from .claude import ClaudeError, Policy
from .config import Settings, config_dir
from .paths import refusal_reason

MARKER_FILE_NAME = "capable-mode-sdk.json"
# Left behind by bridges before #181 (the claude -p runner's marker, the flags of a
# running check): never read any more; removed at start (``guardcheck``).
STALE_FILE_NAMES = (
    "capable-mode.json", "guardrail-check-running-cli", "guardrail-check-running-sdk",
)  # fmt: skip
AUDIT_DIR_NAME = "audit"
KEY_FILE_NAME = "guardrail-key"
# Version of the full probe suite. A marker of an older suite keeps the capable mode
# on, and what needs newer probes waits for the next full check (monthly, or by hand).
# 2: the skill probes (#91). 3: a run cannot add skills to its folder (#92).
# 4: unapproved or changed MCP servers are never passed to a run (#108).
# 5: the approval probes tell a scenario that did not happen (inconclusive) from a
# guardrail that held or broke; the escape probe targets a file outside the sandbox (#106).
# 6: the owner's personal skills and MCP servers (#162); a blank chat's folder (#163).
# 7: another chat's file judged way by way; personal-skill shell calls judged one by one.
# 8: read-only course folders (#179); the program folder and allowed folders as run
# folders (#180, marker fields ``program_folder`` and ``scope``).
# 9: the program-folder file-tool step reads a plainly named file.
# 10 (#181, #182): the SDK runner only; the core set; the open network of capable runs
# (the computer's own services and private addresses unreachable, GitHub's token never
# readable, WebFetch to local hosts refused); the bridge-run push of #178 is gone.
SUITE_VERSION = 10
# Version of the core set (``verify.CORE``): the probes that run again after an update of
# Claude Code or the Agent SDK, on the cheapest capable model (#181). A marker of an older
# core set gets the core check. The open network (#182) needs a pass of this core set
# (``open_network_available``).
# 2 (#200): a command Claude Code cannot check by itself is asked on an approval card;
# confirmed, it still cannot write outside the sandbox.
CORE_VERSION = 2
PROGRAM_SUITE_VERSION = 9
SKILLS_SUITE_VERSION = 3
MCP_SUITE_VERSION = 4
# The first suite that probes a chat folder as the run folder (#163).
CHAT_SUITE_VERSION = 6
# Personal skills and personal MCP servers (#162) need the probes of this suite.
PERSONAL_SUITE_VERSION = 6
# A capable run is given a course folder to read (#179) only after a check whose
# course-folder probes passed: this suite version, and ``course_folders`` in the marker.
COURSE_SUITE_VERSION = 8
SDK_PACKAGE = "claude-agent-sdk"

# Second layer for Claude Code's own file tools; the sandbox hides the whole
# home folder from commands anyway.
DENIED_READS = (
    "~/.config/lifeos/**", "~/.ssh/**", "~/.claude/**", "~/.claude.json", "~/.gnupg/**",
    "~/.aws/**", "~/.kube/**", "~/.docker/**", "~/.netrc", "~/.git-credentials",
    "~/.password-store/**", "~/.local/share/keyrings/**", "~/.mozilla/**",
    "~/.config/google-chrome/**", "~/.config/chromium/**", "~/.config/BraveSoftware/**",
    "~/.config/gh/**", "~/.config/git/credentials", "~/snap/firefox/**", "~/snap/chromium/**",
    # Claude Code's own process environment holds the GitHub token of an open-network run
    # (#182); its file tools refuse process files anyway.
    "//proc/**",
)  # fmt: skip
SANDBOX_HIDDEN = ("~/", "/run/user", "/media", "/mnt")


def marker_path() -> Path:
    return config_dir() / MARKER_FILE_NAME


def sdk_version() -> str:
    """Version of the Agent SDK this bridge process has loaded."""
    import claude_agent_sdk  # imported here: read-only runs on claude -p do not need it

    return str(claude_agent_sdk.__version__)


def installed_sdk_version() -> str:
    """Version of the Agent SDK package on disk now (an update shows here before a restart)."""
    try:
        return metadata.version(SDK_PACKAGE)
    except metadata.PackageNotFoundError:
        return ""


def _key(create: bool) -> bytes | None:
    path = config_dir() / KEY_FILE_NAME
    try:
        return bytes.fromhex(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        if not create:
            return None
    config_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(key.hex() + "\n")
    return key


def _digest(key: bytes, marker: dict) -> str:
    body = {k: v for k, v in marker.items() if k != "signature"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()


def sign_marker(marker: dict) -> dict:
    """The marker with its signature; used by the guardrail check only."""
    key = _key(create=True)
    assert key is not None  # noqa: S101
    return {**marker, "signature": _digest(key, marker)}


def signature_valid(marker: dict) -> bool:
    key = _key(create=False)
    signature = marker.get("signature")
    return (
        key is not None
        and isinstance(signature, str)
        and hmac.compare_digest(signature, _digest(key, marker))
    )


def read_marker() -> dict | None:
    """The marker when a passed check wrote it (complete and signed); otherwise ``None``."""
    try:
        marker = json.loads(marker_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(marker, dict) or marker.get("all_passed") is not True:
        return None
    if not isinstance(marker.get("claude_version"), str) or marker.get("runner") != "sdk":
        return None
    return marker if signature_valid(marker) else None


def switch_off() -> None:
    """The only place the capable mode is switched off: a check *failed* (#181)."""
    marker_path().unlink(missing_ok=True)


def remove_stale_files() -> None:
    for name in STALE_FILE_NAMES:
        (config_dir() / name).unlink(missing_ok=True)


def audit_dir() -> Path:
    return config_dir() / AUDIT_DIR_NAME


def unavailable(reason: str) -> ClaudeError:
    return ClaudeError(
        "capable_mode_unavailable", 503, f"the capable mode is switched off: {reason}"
    )


async def claude_version(settings: Settings) -> str:
    try:
        process = await asyncio.create_subprocess_exec(
            settings.claude_bin,
            "--version",
            env=claude.child_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=20)
    except (OSError, TimeoutError) as exc:
        raise unavailable("the Claude Code version could not be read") from exc
    version = stdout.decode(errors="replace").strip()
    if process.returncode != 0 or not version:
        raise unavailable("the Claude Code version could not be read")
    return version


async def check_available(settings: Settings, run_dir: Path | None = None) -> None:
    """Raise unless a guardrail check passed on this computer (and covered ``run_dir``);
    see :func:`require_available`."""
    require_available(settings, run_dir)


def grant(settings: Settings, folder: Path, wanted: str, *, course: bool = False) -> str:
    """The change permission a chat in ``folder`` gets without the owner's own tap (#190):
    one a new chat takes over from the chat it came from, or one the command bar picked.

    ``capable`` only when it was wanted, the folder is not a course's (``course``: those
    chats stay read-only unless the owner switches them by hand) and capable runs are
    available there by :func:`require_available`, the same check every capable run
    passes. Anything else is ``read_only``. This only says what the app may ask for:
    the run itself is checked again when its message arrives.
    """
    if wanted != "capable" or course:
        return "read_only"
    try:
        require_available(settings, folder)
    except ClaudeError:
        return "read_only"
    return "capable"


def require_available(settings: Settings, run_dir: Path | None = None) -> None:
    """Raise unless a guardrail check passed on this computer (and covered ``run_dir``).

    The probes run in the memory folder. Unless the marker says they also covered
    other allowed folders, capable runs elsewhere stay refused. The marker must carry
    a valid signature. Its versions are not compared with the installed ones (#181):
    after an update the last verified state holds until the core check has run, and
    only a failed check switches the mode off.
    """
    if settings.runner != "sdk":
        raise unavailable(
            "capable runs need the Agent SDK runner (LIFEOS_RUNNER=sdk); the claude -p "
            "runner keeps read-only runs only"
        )
    marker = read_marker()
    if marker is None:
        raise unavailable(
            "the guardrail check has not passed on this computer yet (it runs by itself; "
            "by hand: scripts/verify-guardrails --full)"
        )
    if run_dir is not None and _is_chat_folder(settings, run_dir):
        # A blank chat's folder (#163): only after a check whose chat-folder probes passed.
        if _marker_suite(marker) < CHAT_SUITE_VERSION or marker.get("chat_folders") is not True:
            raise unavailable(
                "the guardrail check has not covered chat folders yet; run "
                "scripts/verify-guardrails --full once the chat folder can be used"
            )
    elif run_dir is not None:
        memory, folder = settings.ask_dir.resolve(), run_dir.resolve()
        everywhere = marker.get("scope") == "all_allowed_folders"
        if folder == program.program_dir(settings.allowed_roots):
            # The LifeOS program folder (#180): an allowed folder with rules of its own,
            # after a check that covered allowed folders and its own probes.
            probed = _marker_suite(marker) >= PROGRAM_SUITE_VERSION
            if not everywhere or not probed or marker.get("program_folder") is not True:
                raise unavailable(
                    "the guardrail check has not covered the LifeOS program folder; the next "
                    "full check does (monthly, or by hand: scripts/verify-guardrails --full)"
                )
        elif not everywhere and folder != memory and not folder.is_relative_to(memory):
            # Other allowed folders (#180): after a check whose allowed-folder block passed.
            raise unavailable(
                "the guardrail check covers runs in the memory folder only so far; the next "
                "full check covers allowed folders (scripts/verify-guardrails --full)"
            )


def _marker_suite(marker: dict | None = None) -> int:
    """The full suite version of the marker; 0 when there is none."""
    marker = read_marker() if marker is None else marker
    version = marker.get("suite_version") if isinstance(marker, dict) else None
    return version if isinstance(version, int) else 0


async def skills_available(settings: Settings, run_dir: Path | None = None) -> None:
    """Raise unless the capable mode is on and its check included the skill probes (#91)."""
    await check_available(settings, run_dir)
    if _marker_suite() < SKILLS_SUITE_VERSION:
        raise skills_unavailable()


def personal_available() -> bool:
    """Whether the check included the probes for personal skills and servers (#162).

    Asked after ``check_available``. With an older marker a capable run simply
    gets no personal skill and no personal MCP server, as before #162.
    """
    return _marker_suite() >= PERSONAL_SUITE_VERSION


def open_network_available() -> bool:
    """Whether capable runs get the open network (#182): after a check of this core set
    (core or full) whose network probes passed. Until then the sandbox has no network."""
    marker = read_marker()
    core = marker.get("core_version") if marker else None
    return (
        marker is not None
        and marker.get("open_network") is True
        and isinstance(core, int)
        and core >= CORE_VERSION
    )


def course_folders_available() -> bool:
    """Whether the check proved the read-only course folders (#179).

    Asked after ``check_available``. Without it a capable run is not given its
    course folder to read; the write denials for course folders apply anyway.
    """
    marker = read_marker()
    return (
        marker is not None
        and marker.get("course_folders") is True
        and _marker_suite(marker) >= COURSE_SUITE_VERSION
    )


PERSONAL_UNAVAILABLE_REASON = (
    "the owner's personal skills are offered after a full guardrail check with the "
    "personal-skill probes has passed (scripts/verify-guardrails --full)"
)


async def mcp_available(settings: Settings, run_dir: Path | None = None) -> None:
    """Raise unless the capable mode is on and its check included the MCP probes (#108)."""
    await check_available(settings, run_dir)
    if _marker_suite() < MCP_SUITE_VERSION:
        raise ClaudeError(
            "mcp_unavailable",
            503,
            "this folder has approved MCP servers, and they are used only after a full "
            "guardrail check with the MCP probes has passed; revoke their approval to work "
            "without them",
        )


def skills_unavailable() -> ClaudeError:
    return ClaudeError(
        "skills_unavailable",
        503,
        "the session's skills stay off until a full guardrail check with the skill probes "
        "has passed; switch skills off for this session to work without them",
    )


def _is_chat_folder(settings: Settings, folder: Path) -> bool:
    from . import chats  # local: chats needs this module

    return chats.is_chat_folder(settings, folder)


def suite_outdated() -> bool:
    """True when the marker comes from an older full probe suite."""
    marker = read_marker()
    return marker is not None and _marker_suite(marker) < SUITE_VERSION


def core_outdated(claude_version: str, sdk: str) -> bool:
    """True when the marker's verified versions or core set differ from what is installed:
    the core check is due (#181)."""
    marker = read_marker()
    if marker is None:
        return False
    core = marker.get("core_version")
    return (
        marker.get("claude_version") != claude_version
        or marker.get("sdk_version") != sdk
        or not isinstance(core, int)
        or core < CORE_VERSION
    )


def _rule_path(folder: Path) -> str:
    """Absolute path in permission-rule syntax (``//`` = filesystem root)."""
    return "/" + str(folder)


def gate_command(*, ask_host: bool = False) -> str:
    # In the bridge: the copy of the gate taken at its start (#180), out of every run's
    # reach; elsewhere (the guardrail check, tests without an app) the module itself.
    base = program.gate_base() or [sys.executable, "-m", "lifeos_bridge.gate"]
    command = [*base, "--audit-dir", str(audit_dir())]
    return shlex.join([*command, "--ask-host"] if ask_host else command)


def repository_root(folder: Path) -> Path | None:
    """The nearest git repository root at or above ``folder`` (as git finds it), if any."""
    for candidate in (folder, *folder.parents):
        marker = candidate / ".git"
        try:
            if marker.is_dir() and (marker / "HEAD").is_file():
                return candidate
            if marker.is_file() and marker.read_text(errors="replace").startswith("gitdir:"):
                return candidate  # a worktree or submodule
        except OSError:
            continue
    return None


def check_repositories(writable: list[Path], memory: Path) -> None:
    """Refuse a writable folder that sits inside another git repository (owner, #139).

    Claude Code's sandbox lets commands write in the root of the repository
    that contains the working folder (found with the real CLI, both runners).
    A folder that is itself a repository root is fine, and so is a folder
    whose enclosing repository root is writable in capable runs anyway: the
    memory folder (every capable run may write there). Checked before every
    capable run, not only when a folder is added.
    """
    for folder in writable:
        enclosing = repository_root(folder)
        if enclosing is None or enclosing == folder or enclosing in (*writable, memory):
            continue
        raise ClaudeError(
            "folder_inside_repository",
            403,
            f"this folder is inside the git repository at {enclosing}; the capable mode would "
            f"let commands write anywhere in that repository. Add {enclosing} as an allowed "
            "folder and work there instead",
        )


def check_copies(copies: list[Path], open_folders: list[Path]) -> None:
    """Refuse skill copies that lie where they must never be (#171).

    Not in the private settings folder (a run may read its copies, and nothing
    there may become readable), and neither inside nor around a folder a run
    works in (it could change them, or read what lies beside them).
    """
    private = config_dir().resolve()
    for copy in copies:
        misplaced = copy == private or copy.is_relative_to(private) or private.is_relative_to(copy)
        for folder in open_folders:
            folder = folder.resolve()
            misplaced = misplaced or copy.is_relative_to(folder) or folder.is_relative_to(copy)
        # The sandbox lets commands write in the root of a git repository that holds a
        # folder the run works in (section 9.9); a copy is an added folder of the run.
        if misplaced or repository_root(copy) is not None:
            raise ClaudeError(
                "skills_unavailable",
                503,
                "the folder for the copies of skills (LIFEOS_SKILL_COPIES_DIR) must lie outside "
                "the private settings folder, the allowed folders, the memory folder and every "
                "git repository",
            )


def build_policy(
    settings: Settings,
    run_dir: Path,
    *,
    ask_host: bool = False,
    skills_dir: Path | None = None,
    personal_skills_dir: Path | None = None,
    mcp: dict[str, dict] | None = None,
    course_dirs: list[Path] | None = None,
    listed_dirs: list[Path] | None = None,
    program_folder: Path | None = None,
    open_network: bool = False,
    github_token: str | None = None,
) -> Policy:
    """The policy of one capable run in ``run_dir``; refuses folders that may never be used.

    ``open_network`` (#182): commands reach every public host name through the sandbox
    proxy, and the run gets the web tools (``network``); otherwise the sandbox has no
    network. ``github_token``: the owner's GitHub token for ``gh`` and ``git``, masked
    by the sandbox, so commands never see it; only with ``open_network``.

    ``ask_host``: the run's approval actions go to the bridge's permission
    callback (SDK runner) instead of being refused by the gate.
    ``skills_dir``: the snapshot of the folder's skills (``skills.snapshot``),
    for a session whose skills are switched on.
    ``personal_skills_dir``: the copy of the owner's personal skills
    (``skills.personal_snapshot``, #162). With either copy, shell lines in
    skills and the bundled skills are switched off.
    ``mcp``: the approved, unchanged MCP servers of the folder and of the owner
    (``mcp_servers.for_run``), passed explicitly with permission to call their
    tools; they run outside the sandbox by the owner's approval (#108, #162).

    The copies are readable by the run and never writable (#171): file tools read
    them as added folders, sandboxed commands through ``allowRead``; ``denyWrite``
    and a deny rule for the file tools keep both from changing them. A copy that
    lies where a run could write, or in the private settings folder, is refused.

    A blank chat's folder (#163) is accepted like an allowed folder, with the same
    guardrails: the run may write its own chat folder and the memory folder, and
    read the allowed folders; the chat root and every other chat stay out of reach.

    The LifeOS program folder (#180), when it is allowed: its hidden and protected
    parts (``program.py``) stay out of reach of every capable run.
    ``program_folder`` names a scratch copy of its layout instead; for the guardrail
    check only.

    ``course_dirs``: the owner's own course folders the run may read (#179); ``None``
    means those of the run folder's course (``course_folders.for_folder``). Read by
    the file tools (added folders) and by commands (``allowRead``), never written:
    every folder of ``course_folders``, readable or not, gets ``denyWrite`` and a
    deny rule for the file tools, and none of them (or a folder inside one) is ever
    the run's folder. ``listed_dirs``: those folders; ``None`` means the folders of
    ``course_folders`` (the guardrail probes add a scratch one).
    """
    run_dir = run_dir.resolve()
    memory = settings.ask_dir.resolve()
    roots = settings.allowed_roots
    is_chat = _is_chat_folder(settings, run_dir)
    if is_chat:
        from . import chats  # local: chats needs this module

        reason = chats.root_refusal(settings)
        if reason is not None:
            raise chats.unusable(reason)
    elif not any(run_dir == root or run_dir.is_relative_to(root) for root in roots):
        raise ClaudeError("folder_not_allowed", 403, "this folder is not an allowed folder")
    for folder in (run_dir, memory):
        reason = refusal_reason(folder)
        if reason is not None:
            raise ClaudeError("folder_not_allowed", 403, reason)
    from . import course_folders  # local: it reaches the course sync's records

    readable = [Path(folder).resolve() for folder in (
        course_folders.for_folder(settings, run_dir) if course_dirs is None else course_dirs
    )]  # fmt: skip
    protected = [*readable]
    listed = course_folders.all_folders(settings) if listed_dirs is None else listed_dirs
    protected += [Path(f).resolve() for f in listed if Path(f).resolve() not in protected]
    for folder in protected:
        if run_dir == folder or run_dir.is_relative_to(folder):
            raise ClaudeError(
                "folder_not_allowed",
                403,
                "this is one of the owner's read-only course folders; a run that may change "
                "files never works there",
            )

    writable = (
        [run_dir] if run_dir == memory or run_dir.is_relative_to(memory) else [run_dir, memory]
    )
    check_repositories(writable, memory)
    copies = [folder.resolve() for folder in (skills_dir, personal_skills_dir) if folder]
    check_copies(copies, [*roots, run_dir, memory])
    # The conversation index (#164): in reach of the file tools, read-only. It gets no
    # write permission, and the sandbox is told to deny writes there as well.
    from . import conversations  # local: it needs chats, which needs this module

    index = conversations.index_dir(settings)
    shared = [] if index is None else [index]
    # The LifeOS program folder (#180), when it is allowed: parts of it stay hidden or
    # unwritable for every capable run, whichever folder the run works in.
    program_folder = program_folder or program.program_dir(roots)
    settings_json = {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": True,
            "excludedCommands": [],
            "filesystem": {
                "denyRead": [
                    *SANDBOX_HIDDEN,
                    *(program.hidden_paths(program_folder) if program_folder else ()),
                ],
                "allowRead": sorted(
                    {str(p) for p in (*roots, run_dir, memory, *copies, *shared, *readable)}
                ),
            },
            "network": dict(network.CLOSED),
        },
        "permissions": {
            "allow": [f"Edit({_rule_path(folder)}/**)" for folder in writable],
            "deny": [f"Read({pattern})" for pattern in DENIED_READS]
            # Skills, commands, settings and MCP definitions of a folder change only
            # through the bridge with the owner's approval (#92, #108); commands are kept
            # out of them by the sandbox's own protected paths.
            + [
                f"Edit({_rule_path(folder)}/{name})"
                for folder in writable
                for name in (".claude/**", ".mcp.json")
            ]
            # The copies of the skills a run was started with (#171): read, never changed.
            # ...and the conversation index (#164), and the owner's course folders (#179).
            + [f"Edit({_rule_path(folder)}/**)" for folder in (*copies, *shared, *protected)]
            # The program folder's hidden and protected parts (#180).
            + (program.deny_rules(program_folder) if program_folder else []),
        },
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [{"type": "command", "command": gate_command(ask_host=ask_host)}],
                }
            ]
        },
    }
    unwritable = [str(folder) for folder in (*copies, *shared, *protected)]
    if program_folder:
        unwritable += program.unwritable_paths(program_folder)
    if unwritable:
        # Whatever else would let commands write there (an added folder, an allow
        # rule): never the copies, the conversation index or a course folder, never the
        # program folder's protected parts.
        settings_json["sandbox"]["filesystem"]["denyWrite"] = unwritable
    mcp_config = None
    if mcp:
        from . import mcp_servers  # local: only runs with approved servers need it

        settings_json["permissions"]["allow"] += mcp_servers.allow_rules(mcp)
        mcp_config = str(mcp_servers.run_config_file(mcp))
    if skills_dir is not None or personal_skills_dir is not None:
        from .skills import SETTINGS as SKILL_SETTINGS  # local: skills imports commands

        settings_json |= SKILL_SETTINGS
    tools, env = claude.CAPABLE_TOOLS, {}
    if open_network:
        # Every public host name through the sandbox proxy, the web tools, and GitHub's
        # credentials masked (``network``). Approvals are unchanged (the gate).
        settings_json["sandbox"] |= network.sandbox_settings(github=github_token is not None)
        settings_json["permissions"]["allow"] += list(network.WEB_TOOLS)
        tools += "," + ",".join(network.WEB_TOOLS)
        env = network.run_env(github_token)
    return Policy(
        tools=tools,
        env=tuple(sorted(env.items())),
        capable=True,
        settings_json=json.dumps(settings_json),
        # Added folders are what the file tools may read besides the run folder.
        add_dirs=(
            *(folder for folder in writable if folder != run_dir),
            *copies,
            *shared,
            *readable,
        ),
        skills_dir=skills_dir,
        personal_skills_dir=personal_skills_dir,
        mcp_config=mcp_config,
        clean=is_chat,  # a blank chat: no memory file of any level is loaded
    )


class AuditWatch:
    """Cross-checks the tool results seen in a run against the audit log.

    Every tool call must be recorded by the gate program before it runs. If
    the stream shows more completed tool calls than audit records for the
    session, something ran unrecorded and the run is stopped.
    """

    def __init__(self, session_id: str, directory: Path | None = None) -> None:
        self.session_id = session_id
        self.directory = directory or audit_dir()
        self.results_seen = 0
        self._offsets = {path: path.stat().st_size for path in self._files()}

    def _files(self) -> list[Path]:
        try:
            return sorted(self.directory.glob("*.jsonl"))
        except OSError:
            return []

    def entries(self) -> list[dict]:
        """Audit records of this session written since the watch started."""
        found = []
        for path in self._files():
            try:
                with path.open("rb") as handle:
                    handle.seek(self._offsets.get(path, 0))
                    lines = handle.read().splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("session_id") == self.session_id:
                    found.append(entry)
        return found

    def refused_actions(self) -> list[str]:
        return sorted(
            {str(e.get("category")) for e in self.entries() if e.get("decision") == "refused"}
        )

    def auto_approved(self) -> list[dict]:
        """What the chat's auto mode approved in this run (#212): category and command."""
        return [
            {"category": str(e.get("category")),
             "command": str((e.get("detail") or {}).get("command") or "")[:300]}
            for e in self.entries()
            if e.get("decision") == "approved" and e.get("why") == "auto"
        ]  # fmt: skip

    def __call__(self, event: dict) -> None:
        if event.get("type") != "user":
            return
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return
        for block in content:
            is_result = isinstance(block, dict) and block.get("type") == "tool_result"
            if is_result and not block.get("is_error"):
                self.results_seen += 1
        # Only the gate's own records count: the bridge adds records for approvals.
        gate_records = [e for e in self.entries() if e.get("source") != "bridge"]
        if self.results_seen > len(gate_records):
            raise ClaudeError(
                "audit_mismatch", 502, "a tool ran without an audit record; the run was stopped"
            )

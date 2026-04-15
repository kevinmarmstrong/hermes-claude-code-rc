"""Claude Code Remote Control Plugin for Hermes Agent.

Adds a /cc slash command to Hermes that lets you manage Claude Code
sessions from Telegram (or any Hermes-connected platform).

Commands:
  /cc start <name>   - Start a Claude Code remote control session
  /cc run <prompt>   - Run a headless Claude Code command
  /cc shell <cmd>    - Run a shell command on the host machine
  /cc status         - Show active sessions and system info
  /cc stop <name>    - Stop a running session
  /cc help           - List all subcommands

Configuration (environment variables):
  CC_CLAUDE_PATH     - Path to claude binary (default: claude on PATH)
  CC_WORK_DIR        - Working directory for sessions (default: $HOME)
  CC_SHELL_TIMEOUT   - Shell command timeout in seconds (default: 30)
  CC_RUN_TIMEOUT     - Claude run timeout in seconds (default: 120)
  CC_URL_TIMEOUT     - Timeout waiting for session URL (default: 30)
"""

import logging
import os
import re
import shutil
import subprocess
import threading
import time

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration — override via environment variables
# ---------------------------------------------------------------------------

CLAUDE_PATH = os.environ.get(
    "CC_CLAUDE_PATH",
    shutil.which("claude") or "claude",
)
WORK_DIR = os.environ.get("CC_WORK_DIR", os.path.expanduser("~"))
SHELL_TIMEOUT = int(os.environ.get("CC_SHELL_TIMEOUT", "30"))
RUN_TIMEOUT = int(os.environ.get("CC_RUN_TIMEOUT", "120"))
SESSION_URL_TIMEOUT = int(os.environ.get("CC_URL_TIMEOUT", "30"))

# ---------------------------------------------------------------------------
# Process registry — tracks spawned claude sessions
# ---------------------------------------------------------------------------

_sessions = {}
_sessions_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Safety patterns for /cc shell
# ---------------------------------------------------------------------------

DANGEROUS_PATTERNS = [
    re.compile(r"rm\s+(-[^\s]*\s+)*-[^\s]*r[^\s]*\s+[\/~*]"),
    re.compile(r"\bmkfs\b"),
    re.compile(r"\bdd\s+if="),
    re.compile(r":\(\)\s*\{"),  # fork bomb
    re.compile(r">\s*\/dev\/[sh]d"),
    re.compile(r"chmod\s+(-R\s+)?777\s+\/"),
    re.compile(r"\b(shutdown|reboot|halt)\b"),
    re.compile(r"launchctl\s+(unload|bootout)"),
    re.compile(r"\|\s*(curl|wget)\s"),
    re.compile(r"(curl|wget)\s.*\|\s*(ba)?sh"),
    re.compile(r"\bsudo\b"),
    re.compile(r"\bcrontab\b"),
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _clean_env():
    """Build a clean environment for claude subprocess.

    Strips desktop-app-specific variables that interfere with CLI
    auth when Claude Code is launched from a non-interactive context.
    """
    env = os.environ.copy()
    for key in [
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
        "CLAUDE_CODE_SDK_HAS_OAUTH_REFRESH",
    ]:
        env.pop(key, None)
    env["HOME"] = os.path.expanduser("~")
    return env


def _is_dangerous(cmd):
    """Check if a shell command matches dangerous patterns."""
    return any(p.search(cmd) for p in DANGEROUS_PATTERNS)


def _truncate(text, limit=3900):
    """Truncate text for Telegram's 4096 char limit."""
    if len(text) <= limit:
        return text
    return text[:limit] + "\n... (truncated)"


# ---------------------------------------------------------------------------
# Session management
# ---------------------------------------------------------------------------


def _register_session(name, process):
    _cleanup_dead_sessions()
    with _sessions_lock:
        _sessions[name] = {
            "pid": process.pid,
            "started_at": time.time(),
            "process": process,
        }


def _unregister_session(name):
    with _sessions_lock:
        return _sessions.pop(name, None)


def _list_sessions():
    with _sessions_lock:
        result = []
        for name, info in list(_sessions.items()):
            try:
                os.kill(info["pid"], 0)
                alive = True
            except OSError:
                alive = False
            result.append({
                "name": name,
                "pid": info["pid"],
                "started_at": info["started_at"],
                "alive": alive,
            })
        return result


def _cleanup_dead_sessions():
    """Remove sessions whose processes have exited."""
    with _sessions_lock:
        dead = [
            name for name, info in _sessions.items()
            if info["process"].poll() is not None
        ]
        for name in dead:
            del _sessions[name]


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def _handle_start(args):
    """Start a Claude Code remote control session."""
    name = args.strip() if args.strip() else f"telegram-{int(time.time())}"

    with _sessions_lock:
        if name in _sessions:
            try:
                os.kill(_sessions[name]["pid"], 0)
                return (
                    f"Session '{name}' is already running "
                    f"(PID {_sessions[name]['pid']})"
                )
            except OSError:
                del _sessions[name]

    env = _clean_env()

    try:
        proc = subprocess.Popen(
            [CLAUDE_PATH, "remote-control", "--name", name],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=WORK_DIR,
            start_new_session=True,
        )
    except FileNotFoundError:
        return f"Claude CLI not found at {CLAUDE_PATH}"
    except Exception as e:
        return f"Failed to start session: {e}"

    _register_session(name, proc)

    url_found = {"url": None}
    error_output = {"text": ""}

    def _scan_output():
        try:
            for raw_line in proc.stdout:
                line = raw_line.decode("utf-8", errors="replace").strip()
                match = re.search(r"https://claude\.ai/code/[^\s]+", line)
                if match:
                    url_found["url"] = match.group(0)
                    return
        except Exception:
            pass
        try:
            err = proc.stderr.read()
            if err:
                error_output["text"] = err.decode(
                    "utf-8", errors="replace"
                ).strip()
        except Exception:
            pass

    reader = threading.Thread(target=_scan_output, daemon=True)
    reader.start()
    reader.join(timeout=SESSION_URL_TIMEOUT)

    if url_found["url"]:
        return (
            f"Session '{name}' started (PID {proc.pid})\n\n"
            f"Open in Claude app:\n{url_found['url']}"
        )

    if proc.poll() is not None:
        _unregister_session(name)
        err_msg = error_output["text"] or "unknown error"
        return f"Session failed to start:\n{_truncate(err_msg)}"

    return (
        f"Session '{name}' started (PID {proc.pid}) but no URL captured "
        f"yet.\nIt may still be initializing. Check /cc status in a moment."
    )


def _handle_run(args):
    """Run a headless Claude Code command."""
    prompt = args.strip()
    if not prompt:
        return "Usage: /cc run <prompt>"

    env = _clean_env()

    try:
        result = subprocess.run(
            [CLAUDE_PATH, "-p", "--output-format", "text", "--", prompt],
            capture_output=True,
            text=True,
            timeout=RUN_TIMEOUT,
            env=env,
            cwd=WORK_DIR,
        )
    except subprocess.TimeoutExpired:
        return f"Command timed out after {RUN_TIMEOUT}s"
    except Exception as e:
        return f"Failed to run: {e}"

    output = result.stdout.strip()
    if result.returncode != 0 and result.stderr.strip():
        output += f"\n\nSTDERR:\n{result.stderr.strip()}"

    if not output:
        return "Command completed with no output"

    return _truncate(output)


def _handle_shell(args):
    """Run a shell command with safety guards."""
    raw = args.strip()
    if not raw:
        return "Usage: /cc shell <command>"

    force = raw.startswith("! ")
    cmd = raw[2:].strip() if force else raw

    if not force and _is_dangerous(cmd):
        return (
            f"This command matches a dangerous pattern.\n"
            f"To execute anyway: /cc shell ! {cmd}"
        )

    if force:
        logger.warning("Force-executing dangerous shell command: %s", cmd)

    try:
        result = subprocess.run(
            ["bash", "-c", cmd],
            capture_output=True,
            text=True,
            timeout=SHELL_TIMEOUT,
            cwd=WORK_DIR,
            env=_clean_env(),
        )
    except subprocess.TimeoutExpired:
        return f"Command timed out after {SHELL_TIMEOUT}s"
    except Exception as e:
        return f"Failed: {e}"

    parts = []
    if result.stdout.strip():
        parts.append(result.stdout.strip())
    if result.stderr.strip():
        parts.append(f"STDERR:\n{result.stderr.strip()}")
    if result.returncode != 0:
        parts.append(f"Exit code: {result.returncode}")

    output = "\n".join(parts) if parts else "(no output)"
    return _truncate(output)


def _handle_status(args):
    """Show system status and active sessions."""
    _cleanup_dead_sessions()
    lines = []

    sessions = _list_sessions()
    if sessions:
        lines.append("Active sessions:")
        for s in sessions:
            elapsed = time.time() - s["started_at"]
            mins = int(elapsed / 60)
            status = "alive" if s["alive"] else "dead"
            lines.append(
                f"  {s['name']} (PID {s['pid']}, {mins}m, {status})"
            )
    else:
        lines.append("No active sessions")

    try:
        uptime = subprocess.run(
            ["uptime"], capture_output=True, text=True, timeout=5
        ).stdout.strip()
        lines.append(f"\n{uptime}")
    except Exception:
        pass

    try:
        disk = subprocess.run(
            ["df", "-h", "/"],
            capture_output=True, text=True, timeout=5
        ).stdout.strip()
        lines.append(f"\n{disk}")
    except Exception:
        pass

    try:
        ps = subprocess.run(
            ["pgrep", "-af", "claude.*remote-control"],
            capture_output=True, text=True, timeout=5
        ).stdout.strip()
        if ps:
            known_pids = {s["pid"] for s in sessions}
            orphans = []
            for line in ps.split("\n"):
                if not line.strip():
                    continue
                try:
                    pid = int(line.split()[0])
                    if pid not in known_pids:
                        orphans.append(line)
                except (ValueError, IndexError):
                    continue
            if orphans:
                lines.append("\nOrphaned claude sessions:")
                for o in orphans:
                    lines.append(f"  {o}")
    except Exception:
        pass

    return "\n".join(lines)


def _handle_stop(args):
    """Stop a running session."""
    name = args.strip()
    if not name:
        sessions = _list_sessions()
        if not sessions:
            return "No active sessions. Usage: /cc stop <name>"
        listing = "\n".join(
            f"  {s['name']} (PID {s['pid']})" for s in sessions
        )
        return f"Active sessions:\n{listing}\n\nUsage: /cc stop <name>"

    with _sessions_lock:
        info = _sessions.get(name)
    if not info:
        return f"No session named '{name}' found"

    pid = info["pid"]
    proc = info["process"]
    try:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
    except OSError:
        pass

    _unregister_session(name)
    return f"Session '{name}' (PID {pid}) stopped"


def _handle_help(_args):
    """List all subcommands."""
    return (
        "Claude Code Remote Control\n\n"
        "/cc start <name>    Start a remote control session\n"
        "/cc run <prompt>    Run a headless Claude command\n"
        "/cc shell <cmd>     Run a shell command\n"
        "/cc status          Show active sessions & system info\n"
        "/cc stop <name>     Stop a running session\n"
        "/cc help            Show this help"
    )


# ---------------------------------------------------------------------------
# Subcommand routing — add new commands here
# ---------------------------------------------------------------------------

SUBCOMMANDS = {
    "start": _handle_start,
    "run": _handle_run,
    "shell": _handle_shell,
    "status": _handle_status,
    "stop": _handle_stop,
    "help": _handle_help,
}


def _cc_command_handler(args_str):
    """Route /cc <subcommand> <args> to the right handler."""
    parts = args_str.strip().split(None, 1)
    sub = parts[0] if parts else "help"
    sub_args = parts[1] if len(parts) > 1 else ""

    handler = SUBCOMMANDS.get(sub)
    if not handler:
        return f"Unknown subcommand: {sub}\n\n{_handle_help('')}"

    try:
        return handler(sub_args)
    except Exception as e:
        return f"Error in /cc {sub}: {e}"


# ---------------------------------------------------------------------------
# Plugin registration
# ---------------------------------------------------------------------------


def register(ctx):
    """Register the /cc command with Hermes."""
    try:
        ctx.register_command(
            name="cc",
            handler=_cc_command_handler,
            description="Claude Code remote control — /cc help for usage",
            args_hint="<start|run|shell|status|stop|help> [args]",
        )
        logger.info("claude-code-rc: registered /cc command")
    except AttributeError:
        logger.warning(
            "claude-code-rc: register_command not available. "
            "Apply the Hermes patch — see README.md."
        )

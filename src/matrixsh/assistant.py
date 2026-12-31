"""Small, local-only execution profile for interactive assistant responses."""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import time
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path
from threading import Lock


class Refused(ValueError):
    """Fixed diagnostics that never echo model arguments."""


@dataclass(frozen=True)
class Action:
    source: str
    argv: tuple[str, ...]
    cwd: str
    target: str
    effects: str
    resources: tuple[tuple[int, ...], ...]


@dataclass(frozen=True)
class Preview:
    action: Action
    challenge: str
    expires: float

    def render(self) -> str:
        # ASCII JSON escapes terminal controls, invisible characters and newlines.
        view = asdict(self.action)
        view.pop("resources")
        view["expires"] = "30 seconds after issue"
        return json.dumps(view, ensure_ascii=True, indent=2)


def _path(raw: str, *, program=False):
    path = Path(raw)
    if not path.is_absolute():
        raise Refused("An absolute, locally configured path is required.")
    path = path.resolve(strict=True)
    if program:
        if not path.is_file() or not os.access(path, os.X_OK):
            raise Refused("The paired CLI is unavailable.")
    elif not path.is_dir():
        raise Refused("Directory unavailable.")
    st = path.stat()
    stamp = (st.st_dev, st.st_ino)
    if program:
        stamp += (st.st_size, st.st_mtime_ns)
    return str(path), stamp


def _action(suggestion, cwd: str) -> Action:
    calls = getattr(suggestion, "tool_calls", [])
    use_tools = getattr(suggestion, "use_tools", False)
    command = suggestion.command
    source = "command"
    if use_tools is True:
        if command != "" or not isinstance(calls, list) or len(calls) != 1:
            raise Refused("Review one action at a time.")
        call = calls[0]
        if (call.namespace, call.tool_name, call.arguments) != ("core", "shell_list_files", {}):
            raise Refused("This tool is available for preview only.")
        source = "core.shell_list_files"
        command = "ls"
    elif use_tools is not False or calls:
        raise Refused("Ambiguous proposal.")
    if not isinstance(command, str) or command not in ("pwd", "ls", "matrix first-call"):
        raise Refused("This command is available for preview only.")

    base, folder = _path(cwd)
    if command == "matrix first-call":
        program, executable = _path(os.environ.get("MATRIXSH_MATRIX_BIN", ""), program=True)
        checkout, target = _path(os.environ.get("MATRIXSH_HELLO_ROOT", ""))
        return Action(
            source, (program, "first-call", "--checkout", checkout, "--yes", "--json"),
            base, "temporary-home/lm-hello",
            "Install the pinned hello fixture in a temporary home and remove it. No probe.",
            (folder, executable, target),
        )
    effect = "Read the working directory path." if command == "pwd" else "Read up to 200 names."
    return Action(source, (command,), base, base, effect, (folder,))


def _execute(action: Action) -> str:
    if action.argv == ("pwd",):
        return action.cwd
    if action.argv == ("ls",):
        with os.scandir(action.cwd) as rows:
            return "\n".join(sorted(row.name for row in islice(rows, 200)))
    # Only _action constructs this invocation. Never consult a shell or PATH.
    result = subprocess.run(
        action.argv, shell=False, cwd=action.cwd, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False,
        env={"PATH": os.defpath, "LANG": "C.UTF-8", "PYTHONNOUSERSITE": "1",
             "PYTHONDONTWRITEBYTECODE": "1"},
    )
    report = json.loads(result.stdout)
    if (result.returncode != 0 or not isinstance(report, dict)
            or report.get("alias") != "lm-hello" or report.get("target") != action.target
            or report.get("install") != "installed" or report.get("uninstall") != "removed"
            or report.get("probe") != "not_run"):
        raise Refused("The paired CLI did not confirm cleanup.")
    return "Temporary installation removed. No tool called."


class Review:
    """One outstanding decision per interactive shell. Consume before doing any work."""

    def __init__(self, *, clock=time.monotonic, execute=_execute):
        self._clock = clock
        self._execute = execute
        self._pending: Preview | None = None
        self._lock = Lock()

    def issue(self, suggestion, cwd: str) -> Preview:
        with self._lock:
            self._pending = None
            action = _action(suggestion, cwd)
            preview = Preview(action, secrets.token_hex(4), self._clock() + 30)
            self._pending = preview
            return preview

    def cancel(self):
        with self._lock:
            self._pending = None

    def confirm(self, preview: Preview, answer: str, suggestion, cwd: str) -> str:
        with self._lock:
            current, self._pending = self._pending, None
            if (current is None or current is not preview
                    or os.environ.get("MATRIXSH_ASSISTANT_EXECUTION") != "1"
                    or answer != "run " + current.challenge
                    or current.action != _action(suggestion, cwd)
                    or self._clock() >= current.expires):
                raise Refused("Approval missing, expired or changed. Request a new preview.")
            return self._execute(current.action)


def review_suggestion(console, review: Review, suggestion, get_cwd, *, ask=None):
    """No executable fallback for unsupported commands, batches or external plugins."""
    try:
        # Treat model prose as text, including anything resembling terminal markup.
        description = json.dumps(suggestion.explanation[:1800], ensure_ascii=True)
        console.print(description, markup=False, highlight=False)
        if suggestion.command:
            console.print(json.dumps(suggestion.command[:1000]), markup=False, highlight=False)
        for call in getattr(suggestion, "tool_calls", [])[:4]:
            console.print(json.dumps([call.namespace, call.tool_name])[:300], markup=False, highlight=False)
        preview = review.issue(suggestion, get_cwd())
        console.print(preview.render(), markup=False, highlight=False)
        if os.environ.get("MATRIXSH_ASSISTANT_EXECUTION") != "1":
            console.print("Assistant execution is disabled.")
            return
        if ask is None:
            # Use a fresh prompt with bracketed paste and no persisted command history.
            import sys
            from prompt_toolkit import prompt
            if not sys.stdin.isatty():
                raise Refused("Review requires an interactive terminal.")
            ask = prompt
        answer = ask(f"Type run {preview.challenge} within 30 seconds or Enter to cancel. ")
        output = review.confirm(preview, answer, suggestion, get_cwd())
        console.print(json.dumps(output), markup=False, highlight=False)
    except Refused as exc:
        console.print(str(exc))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, EOFError, KeyboardInterrupt):
        console.print("Review interrupted or result unavailable. Inspect local state before retrying.")
    finally:
        review.cancel()

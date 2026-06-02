#!/usr/bin/env python3
"""Coordinate LLM subagents in tmux panes with done-file signaling."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_TIMEOUT = 1200
DEFAULT_POLL = 5


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fail(message: str, code: int = 1) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(code)


def run_tmux(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["tmux", *args],
            check=check,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        fail("tmux is not installed or is not on PATH")
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() or exc.stdout.strip()
        fail(f"tmux {' '.join(args)!r} failed: {detail}", exc.returncode)


def state_dir(value: str | None) -> Path:
    root = Path(value or os.environ.get("TMUX_SUBAGENT_STATE_DIR", ".tmux-subagents"))
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def state_path(root: Path, name: str) -> Path:
    safe = name.replace("/", "_").replace(":", "_")
    return root / f"{safe}.json"


def load_state(root: Path, name: str) -> dict[str, Any]:
    path = state_path(root, name)
    if not path.exists():
        fail(f"no state found for subagent {name!r} in {root}")
    return json.loads(path.read_text())


def save_state(root: Path, name: str, state: dict[str, Any]) -> None:
    state_path(root, name).write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def current_target(session: str | None) -> str:
    if session:
        return session
    pane = os.environ.get("TMUX_PANE")
    if pane:
        return pane
    fail("not inside tmux; pass --session to target an existing session")


def make_runner(run_script: Path, done_file: Path, command: str) -> None:
    done_dir = shlex.quote(str(done_file.parent))
    done_q = shlex.quote(str(done_file))
    script = f"""#!/usr/bin/env bash
set +e
mkdir -p {done_dir}
rm -f {done_q}
export SUBAGENT_DONE_FILE={done_q}
export TMUX_SUBAGENT_DONE_FILE={done_q}

{command}
rc=$?

if [ ! -f {done_q} ]; then
  python3 - "$rc" {done_q} <<'PY'
import json
import sys
from datetime import datetime, timezone

rc = int(sys.argv[1])
path = sys.argv[2]
status = "complete" if rc == 0 else "failed"
payload = {{
    "status": status,
    "exit_code": rc,
    "summary": "subagent command exited before writing its own done file",
    "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
}}
with open(path, "w", encoding="utf-8") as f:
    json.dump(payload, f, indent=2, sort_keys=True)
    f.write("\\n")
PY
fi

exit "$rc"
"""
    run_script.write_text(script)
    run_script.chmod(0o755)


def command_start(args: argparse.Namespace) -> None:
    root = state_dir(args.state_dir)
    name_dir = root / args.name
    name_dir.mkdir(parents=True, exist_ok=True)
    done_file = Path(args.done_file).resolve() if args.done_file else (name_dir / "done.json").resolve()
    run_script = (name_dir / "run.sh").resolve()
    make_runner(run_script, done_file, args.command)

    target = current_target(args.session)
    cwd = str(Path(args.cwd).resolve()) if args.cwd else os.getcwd()
    split_args = ["split-window", "-P", "-F", "#{pane_id}", "-t", target, "-c", cwd]
    if args.horizontal:
        split_args.insert(1, "-h")
    split_args.append(f"bash {shlex.quote(str(run_script))}")
    pane_id = run_tmux(split_args).stdout.strip()

    state = {
        "name": args.name,
        "pane_id": pane_id,
        "done_file": str(done_file),
        "run_script": str(run_script),
        "command": args.command,
        "cwd": cwd,
        "started_at": utc_now(),
        "timeout": args.timeout,
    }
    save_state(root, args.name, state)
    print(json.dumps(state, indent=2, sort_keys=True))


def done_payload(done_file: Path) -> dict[str, Any] | None:
    if not done_file.exists():
        return None
    text = done_file.read_text(errors="replace")
    try:
        payload = json.loads(text)
        if isinstance(payload, dict):
            return payload
    except json.JSONDecodeError:
        pass
    return {"status": "complete", "summary": text.strip()}


def pane_exists(pane_id: str) -> bool:
    result = run_tmux(["display-message", "-p", "-t", pane_id, "#{pane_id}"], check=False)
    return result.returncode == 0


def build_status(root: Path, name: str) -> dict[str, Any]:
    state = load_state(root, name)
    done_file = Path(state["done_file"])
    payload = done_payload(done_file)
    return {
        **state,
        "done": payload is not None,
        "done_payload": payload,
        "pane_exists": pane_exists(state["pane_id"]),
        "checked_at": utc_now(),
    }


def command_status(args: argparse.Namespace) -> None:
    root = state_dir(args.state_dir)
    print(json.dumps(build_status(root, args.name), indent=2, sort_keys=True))


def wait_one(root: Path, name: str, timeout: int, poll: int) -> dict[str, Any]:
    start = time.monotonic()
    while True:
        status = build_status(root, name)
        if status["done"]:
            status["wait_result"] = "completed"
            return status
        if time.monotonic() - start >= timeout:
            status["wait_result"] = "timeout"
            return status
        time.sleep(max(1, poll))


def command_wait(args: argparse.Namespace) -> None:
    root = state_dir(args.state_dir)
    status = wait_one(root, args.name, args.timeout, args.poll)
    print(json.dumps(status, indent=2, sort_keys=True))
    if status["wait_result"] != "completed":
        raise SystemExit(124)


def known_names(root: Path) -> list[str]:
    names: list[str] = []
    for path in sorted(root.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError:
            continue
        if "name" in data:
            names.append(str(data["name"]))
    return names


def command_wait_all(args: argparse.Namespace) -> None:
    root = state_dir(args.state_dir)
    names = args.names or known_names(root)
    if not names:
        fail(f"no subagent state files found in {root}")
    deadline = time.monotonic() + args.timeout
    results = []
    exit_code = 0
    for name in names:
        remaining = max(0, int(deadline - time.monotonic()))
        result = wait_one(root, name, remaining, args.poll)
        results.append(result)
        if result["wait_result"] != "completed":
            exit_code = 124
    print(json.dumps(results, indent=2, sort_keys=True))
    raise SystemExit(exit_code)


def command_capture(args: argparse.Namespace) -> None:
    root = state_dir(args.state_dir)
    state = load_state(root, args.name)
    result = run_tmux(["capture-pane", "-p", "-t", state["pane_id"], "-S", f"-{args.lines}"])
    print(result.stdout.rstrip())


def command_send(args: argparse.Namespace) -> None:
    root = state_dir(args.state_dir)
    state = load_state(root, args.name)
    run_tmux(["send-keys", "-t", state["pane_id"], args.text, "Enter"])
    print(json.dumps({"name": args.name, "pane_id": state["pane_id"], "sent_at": utc_now()}, indent=2))


def command_stop(args: argparse.Namespace) -> None:
    root = state_dir(args.state_dir)
    state = load_state(root, args.name)
    run_tmux(["kill-pane", "-t", state["pane_id"]])
    print(json.dumps({"name": args.name, "pane_id": state["pane_id"], "stopped_at": utc_now()}, indent=2))


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state-dir", help="State directory. Defaults to .tmux-subagents")
    sub = p.add_subparsers(dest="action", required=True)

    start = sub.add_parser("start", help="Start a subagent in a new tmux pane")
    start.add_argument("--name", required=True)
    start.add_argument("--command", required=True, help="Shell command to run in the pane")
    start.add_argument("--done-file", help="Completion signal file. Defaults under state dir")
    start.add_argument("--cwd", help="Working directory for the pane")
    start.add_argument("--session", help="tmux session/window/pane target when not running inside tmux")
    start.add_argument("--horizontal", action="store_true", help="Split horizontally")
    start.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    start.set_defaults(func=command_start)

    status = sub.add_parser("status", help="Print subagent state")
    status.add_argument("--name", required=True)
    status.set_defaults(func=command_status)

    wait = sub.add_parser("wait", help="Wait for one subagent's done file")
    wait.add_argument("--name", required=True)
    wait.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    wait.add_argument("--poll", type=int, default=DEFAULT_POLL)
    wait.set_defaults(func=command_wait)

    wait_all = sub.add_parser("wait-all", help="Wait for all known or named subagents")
    wait_all.add_argument("names", nargs="*")
    wait_all.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    wait_all.add_argument("--poll", type=int, default=DEFAULT_POLL)
    wait_all.set_defaults(func=command_wait_all)

    capture = sub.add_parser("capture", help="Capture recent pane output")
    capture.add_argument("--name", required=True)
    capture.add_argument("--lines", type=int, default=120)
    capture.set_defaults(func=command_capture)

    send = sub.add_parser("send", help="Send one line of text to a subagent pane")
    send.add_argument("--name", required=True)
    send.add_argument("--text", required=True)
    send.set_defaults(func=command_send)

    stop = sub.add_parser("stop", help="Kill a subagent pane")
    stop.add_argument("--name", required=True)
    stop.set_defaults(func=command_stop)

    return p


def main() -> None:
    args = parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

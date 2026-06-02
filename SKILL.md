---
name: tmux-subagents
description: Coordinate long-running LLM subagents from a main agent using tmux panes, done-file signaling, and bounded waits. Use when Codex needs to launch, supervise, prompt, inspect, or collect results from one or more subagents without repeatedly polling them in chat; especially useful for parallel code review, research, validation, testing, or implementation tasks where each subagent should run in its own tmux pane and the main agent should wait up to a timeout such as 1200 seconds or until a completion file appears.
---

# Tmux Subagents

## Overview

Use tmux panes as durable subagent slots. Launch each subagent with a clear prompt, give it a unique done file, then wait on that file with a timeout instead of sending frequent status requests.

Use `scripts/tmux_subagent.py` for all tmux orchestration unless the user explicitly requests manual tmux commands.

## Core Workflow

1. Check that `tmux` is installed and that you are inside a tmux session, or pass `--session` to target an existing tmux session.
2. Create a task prompt that includes:
   - the subagent objective,
   - relevant file paths or commands,
   - the exact done file path from `SUBAGENT_DONE_FILE`,
   - the expected final artifact or summary.
3. Start the subagent in a new pane:

```bash
python3 /path/to/tmux-subagents/scripts/tmux_subagent.py start \
  --name reviewer-a \
  --command 'codex "Review the repository for concurrency bugs. When finished, write a JSON summary to $SUBAGENT_DONE_FILE."' \
  --timeout 1200
```

4. Wait for completion without interactive polling:

```bash
python3 /path/to/tmux-subagents/scripts/tmux_subagent.py wait --name reviewer-a --timeout 1200
```

5. If the wait times out, inspect the pane once, then decide whether to extend the wait, send one concise unblock message, or stop the subagent:

```bash
python3 /path/to/tmux-subagents/scripts/tmux_subagent.py capture --name reviewer-a --lines 120
python3 /path/to/tmux-subagents/scripts/tmux_subagent.py send --name reviewer-a --text 'Please finish with a concise summary and write $SUBAGENT_DONE_FILE.'
```

## Completion Contract

Every subagent must receive this instruction:

```text
When your work is complete, write a short JSON object to the path in SUBAGENT_DONE_FILE. Include status, summary, and any important paths or commands. Do not wait for further prompting after writing it.
```

The wrapper also writes the done file when the pane command exits. This covers non-interactive commands and failed commands. For interactive LLM agents that remain open after answering, the explicit `SUBAGENT_DONE_FILE` instruction is required.

Prefer JSON for the done file:

```json
{"status":"complete","summary":"Reviewed auth flow; no blocking issues found.","artifacts":["/abs/path/report.md"]}
```

Use `status: blocked` when the subagent cannot continue without input. Include the blocking reason and the smallest useful next question.

## Timeout Discipline

Default to `--timeout 1200` unless the user gives a different duration. Do not ask the subagent for status during the wait window. Use one of these outcomes:

- `completed`: read the done file and integrate the result.
- `timeout`: capture the pane once and decide whether a single extension is warranted.
- `missing pane`: treat as crashed or closed; inspect the captured output if available.

Use multiple subagents only when their tasks are independent. Give each one a unique name and done file.

## Useful Commands

Start a subagent in the current tmux pane's session:

```bash
python3 /path/to/tmux-subagents/scripts/tmux_subagent.py start --name implementer --command 'codex "Implement the parser fix. Write completion JSON to $SUBAGENT_DONE_FILE."' --timeout 1200
```

Show state and completion:

```bash
python3 /path/to/tmux-subagents/scripts/tmux_subagent.py status --name implementer
```

Wait for all known subagents:

```bash
python3 /path/to/tmux-subagents/scripts/tmux_subagent.py wait-all --timeout 1200
```

Capture recent pane output:

```bash
python3 /path/to/tmux-subagents/scripts/tmux_subagent.py capture --name implementer --lines 200
```

Send a single follow-up:

```bash
python3 /path/to/tmux-subagents/scripts/tmux_subagent.py send --name implementer --text 'Please stop after summarizing and write $SUBAGENT_DONE_FILE.'
```

## Guardrails

- Keep subagent prompts self-contained; do not rely on hidden main-agent context.
- Pass absolute file paths when possible.
- Do not leak the main agent's intended answer when using subagents for validation.
- Avoid frequent `capture` or `send` calls. The done file is the synchronization primitive.
- Record important subagent outputs in the main response; users usually cannot see the pane content.
- Stop or archive stale panes when the task is finished if they are no longer useful.

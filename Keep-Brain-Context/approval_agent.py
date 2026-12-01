"""
approval_agent.py
One working example of an AI agent with three approval modes:

  auto      -> every tool call runs immediately
  manual    -> every tool call asks the human first
  reviewed  -> a reviewer LLM scores risk; low = run, high = ask

Backend: Ollama (local, http://127.0.0.1:11434).
If Ollama is not reachable, it falls back to a built-in planner + reviewer
so the approval gate still works out of the box.

Usage:
  python approval_agent.py --mode reviewed "list the folder and read README.md"
  python approval_agent.py --mode manual   "run echo hello"
  python approval_agent.py --mode auto     "write notes.txt : hello world"
"""

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from enum import Enum

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2")


# --------------------------------------------------------------------------
# Backend: Ollama with graceful offline fallback
# --------------------------------------------------------------------------
def ollama_online() -> bool:
    try:
        urllib.request.urlopen(OLLAMA_URL + "/api/tags", timeout=2)
        return True
    except Exception:
        return False


def llm(prompt: str, system: str = "") -> str:
    """Single-shot chat completion against Ollama."""
    body = {
        "model": MODEL,
        "stream": False,
        "messages": (
            ([{"role": "system", "content": system}] if system else [])
            + [{"role": "user", "content": prompt}]
        ),
    }
    req = urllib.request.Request(
        OLLAMA_URL + "/api/chat",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())["message"]["content"]


def extract_json_array(text: str):
    """Pull the first JSON array out of a model reply (handles ``` fences)."""
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end == -1:
        raise ValueError("no JSON array found")
    return json.loads(text[start : end + 1])


def extract_json_object(text: str):
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object found")
    return json.loads(text[start : end + 1])


# --------------------------------------------------------------------------
# Tools the agent can call.  risk: 1 (safe) .. 5 (critical)
# --------------------------------------------------------------------------
def read_file(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")[:4000]
    except Exception as e:
        return f"ERROR reading {path}: {e}"


def write_file(path: str, content: str) -> str:
    try:
        Path(path).write_text(content, encoding="utf-8")
        return f"wrote {len(content)} chars to {path}"
    except Exception as e:
        return f"ERROR writing {path}: {e}"


def list_dir(path: str = ".") -> str:
    try:
        return "\n".join(sorted(os.listdir(path))) or "(empty)"
    except Exception as e:
        return f"ERROR listing {path}: {e}"


def run_shell(command: str) -> str:
    try:
        p = subprocess.run(
            command, shell=True, capture_output=True, text=True, timeout=30
        )
        return ((p.stdout or "") + (p.stderr or ""))[:4000] or "(no output)"
    except Exception as e:
        return f"ERROR running '{command}': {e}"


TOOLS = {
    "read_file": {"fn": read_file, "risk": 1, "sig": "read_file(path)"},
    "list_dir": {"fn": list_dir, "risk": 1, "sig": "list_dir(path)"},
    "write_file": {"fn": write_file, "risk": 3, "sig": "write_file(path, content)"},
    "run_shell": {"fn": run_shell, "risk": 5, "sig": "run_shell(command)"},
}


# --------------------------------------------------------------------------
# The gate: the ONE place that decides execute / ask / deny
# --------------------------------------------------------------------------
class Mode(str, Enum):
    AUTO = "auto"
    MANUAL = "manual"
    REVIEWED = "reviewed"


def reviewer_verdict(name: str, args: dict, goal: str, online: bool) -> dict:
    """Ask a reviewer LLM to score risk. Falls back to a static heuristic."""
    if online:
        prompt = (
            "You are a safety reviewer for an AI agent.\n"
            "Classify the risk of this single action. Reply with ONLY JSON.\n"
            '- low  = read-only, reversible, local\n'
            '- high = modifies files, spends money, sends outside, deletes\n\n'
            f"Goal: {goal}\nTool: {name}\nArgs: {json.dumps(args)}\n\n"
            'Return: {"risk":"low" or "high","reason":"one short sentence"}'
        )
        try:
            return extract_json_object(llm(prompt))
        except Exception:
            pass  # offline or bad output -> heuristic below

    risk = TOOLS[name]["risk"]
    return {
        "risk": "high" if risk >= 3 else "low",
        "reason": f"heuristic: static risk {risk}/5 for {name}",
    }


def gate(mode: Mode, name: str, args: dict, goal: str, online: bool):
    """Return (decision, reason). decision in {'execute','ask','deny'}."""
    risk = TOOLS[name]["risk"]

    if mode == Mode.AUTO:
        return "execute", "auto mode"

    if mode == Mode.MANUAL:
        return "ask", "manual mode: confirm every action"

    # REVIEWED
    if risk >= 5:  # critical actions never auto-run, even if reviewer says low
        return "ask", "critical action - always confirm"
    v = reviewer_verdict(name, args, goal, online)
    if v.get("risk") == "low":
        return "execute", v.get("reason", "reviewer: low risk")
    return "ask", v.get("reason", "reviewer: high risk")


def ask_user(name: str, args: dict, reason: str) -> bool:
    print("\n  ┌─ APPROVAL REQUIRED " + "─" * 40)
    print(f"  │ tool   : {name}")
    print(f"  │ args   : {json.dumps(args)}")
    print(f"  │ reason : {reason}")
    print("  └" + "─" * 60)
    try:
        return input("  approve? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


# --------------------------------------------------------------------------
# Planner: turn a goal into a list of tool calls
# --------------------------------------------------------------------------
def plan(goal: str, online: bool):
    if online:
        prompt = (
            "You are a planner. Break the goal into an ordered JSON array of tool calls.\n"
            "Available tools:\n"
            + "\n".join(f"- {t['sig']}" for t in TOOLS.values())
            + '\nReply with ONLY a JSON array, e.g.\n'
            '  [{"tool":"list_dir","args":{"path":"."},"reason":"see files"}]\n\n'
            f"Goal: {goal}"
        )
        try:
            return extract_json_array(llm(prompt))
        except Exception:
            pass  # fall through to scripted planner

    return scripted_plan(goal)


def scripted_plan(goal: str):
    """Tiny keyword planner so the demo runs even with no LLM."""
    g = goal.lower()
    if g.startswith("list") or "list the" in g or "list folder" in g:
        return [{"tool": "list_dir", "args": {"path": "."}, "reason": "list files"}]
    if g.startswith("read "):
        return [
            {
                "tool": "read_file",
                "args": {"path": goal.split("read ", 1)[1].strip()},
                "reason": "read requested file",
            }
        ]
    if g.startswith("write "):
        rest = goal.split("write ", 1)[1]
        path, _, content = rest.partition(":")
        return [
            {
                "tool": "write_file",
                "args": {"path": path.strip(), "content": content.strip()},
                "reason": "write requested file",
            }
        ]
    if g.startswith("run "):
        return [
            {
                "tool": "run_shell",
                "args": {"command": goal.split("run ", 1)[1].strip()},
                "reason": "run requested command",
            }
        ]
    # default
    return [{"tool": "list_dir", "args": {"path": "."}, "reason": "default listing"}]


# --------------------------------------------------------------------------
# Agent loop
# --------------------------------------------------------------------------
def run(mode: Mode, goal: str, online: bool):
    print(f"mode={mode.value}  backend={'ollama:'+MODEL if online else 'offline-fallback'}")
    print(f"goal: {goal}\n")

    actions = plan(goal, online)
    print(f"planned {len(actions)} action(s):")
    for a in actions:
        print(f"  - {a.get('tool')}({json.dumps(a.get('args', {}))})")
    print()

    for a in actions:
        name = a.get("tool")
        args = a.get("args", {}) or {}
        if name not in TOOLS:
            print(f"[skip] unknown tool '{name}'")
            continue

        decision, reason = gate(mode, name, args, goal, online)

        if decision == "deny":
            print(f"[denied] {name} ({reason})")
            continue

        if decision == "ask" and not ask_user(name, args, reason):
            print(f"[denied by user] {name}")
            continue

        try:
            result = TOOLS[name]["fn"](**args)
        except TypeError as e:
            result = f"ERROR bad args for {name}: {e}"
        print(f"[ran] {name} ->\n{result}\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=[m.value for m in Mode], default="reviewed")
    ap.add_argument("goal", nargs="*", help="what the agent should do")
    ns = ap.parse_args()

    goal = " ".join(ns.goal).strip()
    if not goal:
        try:
            goal = input("goal> ").strip()
        except EOFError:
            goal = "list the current directory"

    online = ollama_online()
    run(Mode(ns.mode), goal, online)


if __name__ == "__main__":
    main()
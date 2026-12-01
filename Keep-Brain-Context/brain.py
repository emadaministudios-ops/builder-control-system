"""
BRAIN - a multi-agent core (chat + reasoning) that runs many agents as one.

Flow per message:  Planner -> specialist agents (parallel) -> Critic -> Synthesizer
Memory:            shared "blackboard" + per-session history, saved to brain_state.json

Backends (pick with BRAIN_BACKEND):
  local      no external AI at all (rule-based, always works, default)
  anthropic  Claude via cloud API    (needs ANTHROPIC_API_KEY, optional BRAIN_MODEL)
  openai     any OpenAI-compatible endpoint, incl. self-hosted Ollama/vLLM
             (needs OPENAI_BASE_URL, OPENAI_API_KEY, BRAIN_MODEL)

Install:  pip install fastapi uvicorn httpx
Run:      uvicorn brain:app --host 0.0.0.0 --port 8000
Cloud:    deploy as-is on Render / Fly.io / Cloud Run (start cmd above, $PORT).
Secure:   set BRAIN_API_KEY and send it as header  X-API-Key.
"""
import asyncio
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

STATE_FILE = Path(os.getenv("BRAIN_STATE", "brain_state.json"))


# ───────────────────────── LLM BACKENDS ─────────────────────────
class LocalBackend:
    """No external AI. Keyword planning + memory recall so the core runs alone."""
    name = "local"

    async def complete(self, role: str, system: str, prompt: str) -> str:
        if role == "planner":
            parts = [p.strip() for p in re.split(r"\band\b|;|\?|\. ", prompt) if len(p.strip()) > 3]
            steps = []
            for p in parts[:4] or [prompt]:
                agent = "coder" if re.search(r"\b(code|function|script|bug|api|class)\b", p, re.I) else "researcher"
                steps.append({"agent": agent, "task": p})
            return json.dumps({"steps": steps})
        if role == "critic":
            return "APPROVE" if len(prompt.strip()) > 20 else "REVISE: answer too thin"
        if role == "synthesizer":
            return prompt
        # specialist: report what memory knows, honestly
        return f"[{role}] Working note on: {prompt.splitlines()[0][:200]}"


class AnthropicBackend:
    name = "anthropic"

    def __init__(self):
        self.key = os.environ["ANTHROPIC_API_KEY"]
        self.model = os.getenv("BRAIN_MODEL", "claude-sonnet-4-6")

    async def complete(self, role: str, system: str, prompt: str) -> str:
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": self.key, "anthropic-version": "2023-06-01"},
                json={"model": self.model, "max_tokens": 1500, "system": system,
                      "messages": [{"role": "user", "content": prompt}]},
            )
            r.raise_for_status()
            return "".join(b.get("text", "") for b in r.json()["content"])


class OpenAICompatBackend:
    name = "openai"

    def __init__(self):
        self.base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.key = os.getenv("OPENAI_API_KEY", "none")
        self.model = os.environ["BRAIN_MODEL"]

    async def complete(self, role: str, system: str, prompt: str) -> str:
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post(
                f"{self.base}/chat/completions",
                headers={"Authorization": f"Bearer {self.key}"},
                json={"model": self.model,
                      "messages": [{"role": "system", "content": system},
                                   {"role": "user", "content": prompt}]},
            )
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"]


def make_backend():
    kind = os.getenv("BRAIN_BACKEND", "local").lower()
    return {"local": LocalBackend, "anthropic": AnthropicBackend,
            "openai": OpenAICompatBackend}[kind]()


# ───────────────────────── MEMORY ─────────────────────────
class Memory:
    """Shared blackboard (facts all agents can read) + per-session chat history."""

    def __init__(self):
        self.notes: list[dict] = []
        self.sessions: dict[str, list[dict]] = {}
        if STATE_FILE.exists():
            d = json.loads(STATE_FILE.read_text())
            self.notes, self.sessions = d.get("notes", []), d.get("sessions", {})

    def save(self):
        STATE_FILE.write_text(json.dumps({"notes": self.notes, "sessions": self.sessions}))

    def remember(self, agent: str, text: str):
        self.notes.append({"t": time.time(), "agent": agent, "text": text})
        self.notes = self.notes[-500:]

    def recall(self, query: str, k: int = 5) -> list[str]:
        words = set(re.findall(r"\w{4,}", query.lower()))
        scored = [(len(words & set(re.findall(r"\w{4,}", n["text"].lower()))), n["text"])
                  for n in self.notes]
        return [t for s, t in sorted(scored, reverse=True)[:k] if s > 0]

    def history(self, sid: str, n: int = 6) -> str:
        return "\n".join(f"{m['role']}: {m['text']}" for m in self.sessions.get(sid, [])[-n:])


# ───────────────────────── AGENTS ─────────────────────────
class Agent:
    def __init__(self, name: str, system: str):
        self.name, self.system = name, system

    async def run(self, brain: "Brain", task: str, context: str = "") -> str:
        prompt = f"{task}\n\nContext:\n{context}" if context else task
        return await brain.backend.complete(self.name, f"{self.name}: {self.system}", prompt)


DEFAULT_AGENTS = {
    "planner": "Break the user's request into at most 4 steps. Reply ONLY JSON: "
               '{"steps":[{"agent":"<researcher|coder|name>","task":"..."}]}',
    "researcher": "Gather and reason over facts. Be precise, flag uncertainty.",
    "coder": "Write correct, minimal, working code with brief explanation.",
    "critic": "Review the draft. Reply APPROVE or 'REVISE: <what to fix>'.",
    "synthesizer": "Merge the agents' results into one clear answer for the user.",
}


# ───────────────────────── THE BRAIN ─────────────────────────
class Brain:
    def __init__(self):
        self.backend = make_backend()
        self.memory = Memory()
        self.agents = {n: Agent(n, s) for n, s in DEFAULT_AGENTS.items()}

    def add_agent(self, name: str, system: str):
        self.agents[name] = Agent(name, system)

    async def _plan(self, message: str, ctx: str) -> list[dict]:
        raw = await self.agents["planner"].run(self, message, ctx)
        try:
            steps = json.loads(re.search(r"\{.*\}", raw, re.S).group())["steps"]
            return [s for s in steps if s.get("agent") in self.agents
                    and s["agent"] not in ("planner", "critic", "synthesizer")][:4]
        except Exception:  # bad plan -> fall back to one researcher step
            return [{"agent": "researcher", "task": message}]

    async def think(self, sid: str, message: str) -> dict:
        trace, t0 = [], time.time()
        hist = self.memory.history(sid)
        recalled = "\n".join(self.memory.recall(message))
        ctx = f"History:\n{hist}\n\nKnown facts:\n{recalled}".strip()

        steps = await self._plan(message, ctx)
        trace.append({"stage": "plan", "steps": steps})

        # specialists run in parallel
        results = await asyncio.gather(*[
            self.agents[s["agent"]].run(self, s["task"], ctx) for s in steps])
        for s, r in zip(steps, results):
            self.memory.remember(s["agent"], r)
            trace.append({"stage": "work", "agent": s["agent"], "task": s["task"], "result": r})

        draft = "\n\n".join(f"[{s['agent']}] {r}" for s, r in zip(steps, results))
        answer = await self.agents["synthesizer"].run(self, f"Question: {message}\n\n{draft}")

        # one critique/revision loop
        verdict = await self.agents["critic"].run(self, f"Question: {message}\n\nDraft:\n{answer}")
        trace.append({"stage": "critic", "verdict": verdict})
        if verdict.upper().startswith("REVISE"):
            answer = await self.agents["synthesizer"].run(
                self, f"Question: {message}\n\nDraft:\n{answer}\n\nFix this: {verdict}")

        h = self.memory.sessions.setdefault(sid, [])
        h += [{"role": "user", "text": message}, {"role": "brain", "text": answer}]
        self.memory.save()
        return {"session_id": sid, "answer": answer, "backend": self.backend.name,
                "seconds": round(time.time() - t0, 2), "trace": trace}


# ───────────────────────── OWN API ─────────────────────────
brain = Brain()
app = FastAPI(title="Brain", version="1.0")


def auth(x_api_key: Optional[str] = Header(None)):
    need = os.getenv("BRAIN_API_KEY")
    if need and x_api_key != need:
        raise HTTPException(401, "Bad or missing X-API-Key")


class ChatIn(BaseModel):
    message: str
    session_id: Optional[str] = None


class AgentIn(BaseModel):
    name: str
    system: str


@app.get("/health")
def health():
    return {"ok": True, "backend": brain.backend.name, "agents": list(brain.agents)}


@app.post("/chat", dependencies=[Depends(auth)])
async def chat(body: ChatIn):
    return await brain.think(body.session_id or uuid.uuid4().hex[:8], body.message)


@app.get("/agents", dependencies=[Depends(auth)])
def list_agents():
    return {n: a.system for n, a in brain.agents.items()}


@app.post("/agents", dependencies=[Depends(auth)])
def add_agent(body: AgentIn):
    brain.add_agent(body.name, body.system)
    return {"added": body.name}


@app.get("/memory", dependencies=[Depends(auth)])
def memory(session_id: Optional[str] = None):
    if session_id:
        return brain.memory.sessions.get(session_id, [])
    return brain.memory.notes[-50:]
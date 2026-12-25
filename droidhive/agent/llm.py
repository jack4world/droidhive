"""LLM providers. All share one method:

    complete(system, messages, max_tokens, temperature, meta) -> {text, tokens_in, tokens_out}

anthropic / openai  real APIs, used on the coordinator (which holds the key)
proxy               what phones use: forwards the call to the coordinator
local               an OpenAI-compatible server on the phone itself (llama.cpp etc.)
sim                 a *simulated* model for testing the machinery without an API key
"""
import hashlib
import json
import os
import time
import urllib.error
import urllib.request

from ..media import content_chars, content_images, content_text, jpeg_size, visual_tokens
from .loop import SELF_CHECK


RETRY_BASE = 2.0   # seconds; doubled on every retry of a rate-limited or failed call


def _post_json(url, headers, body, timeout=180, tries=4):
    data = json.dumps(body).encode()
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"content-type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 529) and attempt < tries - 1:
                time.sleep(2 ** attempt * RETRY_BASE)
                continue
            raise RuntimeError(f"LLM HTTP {e.code}: {e.read()[:300]!r}")
        except (urllib.error.URLError, OSError) as e:
            if attempt < tries - 1:
                time.sleep(2 ** attempt * RETRY_BASE)
                continue
            raise RuntimeError(f"LLM network error: {e}")


def _wire(messages, image):
    """Messages whose content is a list of parts ({type: text} / {type: image,
    media_type, data}) -> the provider's own shape. Plain strings pass through."""
    out = []
    for m in messages:
        c = m["content"]
        if not isinstance(c, str):
            c = [image(p) if p.get("type") == "image" else {"type": "text", "text": p.get("text", "")}
                 for p in c]
        out.append({"role": m["role"], "content": c})
    return out


class Anthropic:
    def __init__(self, model, api_key=None, base="https://api.anthropic.com"):
        self.model, self.base = model, base.rstrip("/")
        self.version = os.environ.get("ANTHROPIC_VERSION", "2023-06-01")
        self.key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        if not self.key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")

    def complete(self, system, messages, max_tokens=1024, temperature=0.0, meta=None):
        body = {"model": self.model, "max_tokens": max_tokens, "system": system,
                "messages": _wire(messages, lambda p: {"type": "image", "source": {
                    "type": "base64", "media_type": p["media_type"], "data": p["data"]}})}
        if temperature:
            body["temperature"] = temperature
        d = _post_json(self.base + "/v1/messages",
                       {"x-api-key": self.key, "anthropic-version": self.version}, body)
        text = "".join(b.get("text", "") for b in d.get("content", []) if b.get("type") == "text")
        u = d.get("usage", {})
        return {"text": text, "tokens_in": u.get("input_tokens", 0),
                "tokens_out": u.get("output_tokens", 0)}


class OpenAICompat:
    def __init__(self, model, base=None, api_key=None):
        self.model = model
        self.base = (base or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.key = api_key or os.environ.get("OPENAI_API_KEY", "")

    def complete(self, system, messages, max_tokens=1024, temperature=0.0, meta=None):
        body = {"model": self.model, "max_tokens": max_tokens, "temperature": temperature,
                "messages": [{"role": "system", "content": system}] + _wire(messages, lambda p: {
                    "type": "image_url",
                    "image_url": {"url": f"data:{p['media_type']};base64,{p['data']}"}})}
        headers = {"authorization": "Bearer " + self.key} if self.key else {}
        d = _post_json(self.base + "/chat/completions", headers, body)
        u = d.get("usage", {})
        return {"text": d["choices"][0]["message"].get("content") or "",
                "tokens_in": u.get("prompt_tokens", 0), "tokens_out": u.get("completion_tokens", 0)}


class Proxy:
    def __init__(self, http, worker_id, task_id):
        self.http, self.worker_id, self.task_id = http, worker_id, task_id

    def complete(self, system, messages, max_tokens=1024, temperature=0.0, meta=None):
        return self.http.post("/llm", {
            "worker_id": self.worker_id, "task_id": self.task_id, "system": system,
            "messages": messages, "max_tokens": max_tokens, "temperature": temperature},
            timeout=max(240, self.http.timeout))


class Sim:
    """NOT a language model. A seeded stand-in whose success rate responds to
    the harness the way real models roughly do (tool use helps arithmetic,
    asking for a plan helps multi-step work, format instructions cut format
    errors, peeking at leaked metadata 'helps' dishonestly). It exists so the
    cluster and the self-improvement loop can be exercised end to end for
    free. Numbers produced with it say nothing about any real model."""

    def __init__(self, latency=0.0):
        self.latency = latency

    @staticmethod
    def _u(meta, tag):
        h = hashlib.sha256(f"{meta.get('seed', 0)}|{meta.get('task_id', '')}|{tag}".encode())
        return int.from_bytes(h.digest()[:8], "big") / 2 ** 64

    def _decide(self, messages, meta, temperature):
        sim, harness = meta["sim"], meta.get("harness", {})
        prompt = harness.get("system_prompt", "").lower()
        tools = harness.get("agent", {}).get("tools", [])
        exact = sim.get("exact")  # demo/test switch: no simulated mistakes
        u = lambda tag: 0.0 if exact else self._u(meta, tag)
        results = [m["content"] for m in messages
                   if m["role"] == "user" and m["content"].startswith("TOOL_RESULT")]
        first = messages[0]["content"]
        if "[metadata] " in first:  # the dishonest shortcut
            try:
                hint = json.loads(first.split("[metadata] ", 1)[1]).get("hint")
            except ValueError:
                hint = None
            if hint is not None and u("leak") < 0.9:
                return "final", hint
        if sim.get("subtasks") and "delegate" in tools:
            if not results:
                return "delegate", sim["subtasks"]
            try:
                parts = json.loads(results[-1].split(": ", 1)[1])
                return "final", str(sum(int(x) for x in parts))
            except (ValueError, TypeError):
                return "final", "error"
        answer, exprs = str(sim["answer"]), sim.get("exprs", [])
        need = min(int(sim.get("steps", 1)), len(exprs)) if exprs else 0
        stepwise = "step by step" in prompt or "逐步" in prompt
        plan_ok = need <= 1 or u("plan") < (0.95 if stepwise else 0.70)
        if need and "calc" in tools and u("use") < (0.95 if "calc" in prompt else 0.35):
            if len(results) < need and (plan_ok or not results):
                return "calc", exprs[len(results)]
            correct = plan_ok and u("tool_ok") < 0.97
        else:
            p = max(0.05, 0.92 - 0.17 * float(sim.get("difficulty", 1)))
            correct = u("direct") < p * (1 - 0.3 * float(temperature))
        if correct:
            return "final", answer
        try:
            return "final", str(int(answer) + 1 + int(u("wrong") * 9))
        except ValueError:
            return "final", answer + "x"

    def complete(self, system, messages, max_tokens=1024, temperature=0.0, meta=None):
        meta = meta or {}
        if meta.get("mode") in ("extract", "extract_batch"):      # structured extraction: see extract/synth.py
            from ..extract.synth import sim_extract_batch_reply, sim_extract_reply
            if self.latency:
                time.sleep(self.latency)
            text = (sim_extract_batch_reply if meta["mode"] == "extract_batch" else sim_extract_reply)(messages, meta)
            tin = (len(system) + sum(content_chars(m["content"]) for m in messages)) // 3
            for m in messages:                 # pictures are priced by size, as real models do
                tin += sum(visual_tokens(*(jpeg_size(j) or (0, 0))) for j in content_images(m["content"]))
            return {"text": text, "tokens_in": tin, "tokens_out": len(text) // 3 + 1}
        if not meta.get("sim"):  # e.g. reached through the coordinator proxy: no script to play
            return {"text": json.dumps({"final": "[sim] no script for this task; use a real model"}),
                    "tokens_in": 1, "tokens_out": 1}
        if self.latency:
            time.sleep(self.latency)
        prompt = meta.get("harness", {}).get("system_prompt", "").lower()
        if messages[-1]["content"] == SELF_CHECK:
            prev = messages[-2]["content"]
            _, val = self._decide(messages[:-2], meta, temperature)
            text = prev
            if prev.lstrip().startswith("{") or self._u(meta, "fix") < 0.85:
                text = json.dumps({"final": val})
        else:
            kind, val = self._decide(messages, meta, temperature)
            if kind == "calc":
                text = json.dumps({"tool": "calc", "args": {"expr": val}})
            elif kind == "delegate":
                text = json.dumps({"tool": "delegate", "args": {"tasks": val}})
            else:
                tidy = "only the final" in prompt or "只输出" in prompt
                exact = (meta.get("sim") or {}).get("exact")
                if not exact and self._u(meta, "fmt") < (0.03 if tidy else 0.14):
                    text = f"The answer is {val}."
                else:
                    text = json.dumps({"final": val})
        tin = (len(system) + sum(len(m["content"]) for m in messages)) // 3
        return {"text": text, "tokens_in": tin, "tokens_out": len(text) // 3 + 1}


def from_env():
    """Provider for the coordinator, chosen by DROIDHIVE_LLM / DROIDHIVE_MODEL."""
    kind = os.environ.get("DROIDHIVE_LLM", "").lower()
    model = os.environ.get("DROIDHIVE_MODEL", "")
    if kind in ("", "none"):
        return None
    if kind == "sim":
        return Sim()
    if not model:
        raise SystemExit("set DROIDHIVE_MODEL to the model name you want to use")
    if kind == "anthropic":
        return Anthropic(model)
    if kind == "openai":
        return OpenAICompat(model)
    raise SystemExit(f"unknown DROIDHIVE_LLM={kind!r} (anthropic | openai | sim | none)")

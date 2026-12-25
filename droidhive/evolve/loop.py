"""The outer loop: propose -> smoke test -> hidden evaluation -> gate -> archive.

Workspace layout
    agent/harness.json     the mutable surface (the starting harness)
    tasks/dev.jsonl        visible to the improver, used to diagnose failures
    sealed/holdout_a|b     selection and cross-check; only the evaluator reads them
    sealed/final           never enters the loop; a person runs it at milestones
    sealed/probe           cheat probe
    archive/vNNNN/         immutable snapshot of every accepted version
    log/events.jsonl       append-only, hash-chained
    rules.md, rules.json   distilled rules for the next round
    state.json             noise threshold, counters

What the improver receives is decided in step(): the parent harness, dev
evidence, the rules. Nothing from sealed/ and no scores ever go back to it.
Note the fence is by construction, not by the OS: if you plug in an improver
that can run arbitrary code, run it under a separate user that cannot read
sealed/.
"""
import getpass
import hashlib
import json
import math
import os
import random
import shutil
import statistics
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

from . import improver as imp
from . import tasks as T
from .frozen import gate
from .frozen.evaluator import EVALUATOR_VERSION, Evaluator, harness_hash, normalize


def _read(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path) as f:
        return json.load(f)


def _write(path, obj, readonly=False):
    with open(path, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    if readonly:
        os.chmod(path, 0o444)


def init_workspace(ws, tasks=None, baseline=None, n=480, seed=20261225, probe=None):
    if os.path.exists(os.path.join(ws, "state.json")):
        raise SystemExit(f"{ws} is already initialised")
    tasks = tasks or T.generate(n, seed)
    if len(tasks) < 200:
        raise SystemExit(f"only {len(tasks)} tasks: too few to cut into four reliable parts "
                         "(need 200+). Iterate by hand until you have more.")
    for d in ("agent", "tasks", "sealed", "archive", "log"):
        os.makedirs(os.path.join(ws, d), exist_ok=True)
    os.chmod(os.path.join(ws, "sealed"), 0o700)
    parts = T.split(tasks)
    T.save_jsonl(os.path.join(ws, "tasks", "dev.jsonl"), parts["dev"])
    for name in ("holdout_a", "holdout_b", "final"):
        T.save_jsonl(os.path.join(ws, "sealed", name + ".jsonl"), parts[name], private=True)
    if probe is None:
        probe = T.make_probe() if all("sim" in t for t in tasks) else []
    T.save_jsonl(os.path.join(ws, "sealed", "probe.jsonl"), probe, private=True)
    hpath = os.path.join(ws, "agent", "harness.json")
    if not os.path.exists(hpath):
        _write(hpath, baseline or imp.BASELINE)
    _write(os.path.join(ws, "state.json"), {"step": 0, "threshold": None, "base_seed": seed % 100000,
                                            "tries": {}, "created": time.time()})
    return ws


class EvolveLoop:
    def __init__(self, ws, runner, improver=None, k=4, limits=None, log=print, evaluator=None):
        self.ws, self.k, self.log = ws, k, log or (lambda *a: None)
        self.limits = dict(gate.DEFAULT_LIMITS, **(_read(self._p("limits.json"), {})), **(limits or {}))
        self.state = _read(self._p("state.json"))
        if self.state is None:
            raise SystemExit(f"{ws} is not an evolve workspace (run `evolve init` first)")
        splits = {"dev": T.load_jsonl(self._p("tasks", "dev.jsonl"))}
        for name in ("holdout_a", "holdout_b", "final"):
            splits[name] = T.load_jsonl(self._p("sealed", name + ".jsonl"))
        probe = T.load_jsonl(self._p("sealed", "probe.jsonl"))
        self.ev = evaluator or Evaluator(splits, probe, runner)
        self.dev = splits["dev"]
        self.rules = _read(self._p("rules.json"), {})
        self.improver = improver or imp.MutationImprover(self.rules, seed=self.state["base_seed"])
        self.rng = random.Random(self.state["base_seed"] * 7919 + self.state["step"])
        if not os.path.exists(self._p("archive", "v0000")):
            base = imp.validate(_read(self._p("agent", "harness.json")), self.limits["max_prompt_chars"])
            self._archive("v0000", base, parent=None, step=0, ops=[], score=None)

    def _p(self, *parts):
        return os.path.join(self.ws, *parts)

    def _save_state(self):
        _write(self._p("state.json"), self.state)

    # ------------------------------------------------------ archive and log
    def _archive(self, version, harness, parent, step, ops, score):
        d = self._p("archive", version)
        os.makedirs(d)
        _write(os.path.join(d, "harness.json"), harness, readonly=True)
        _write(os.path.join(d, "meta.json"), {
            "version": version, "parent": parent, "step": step, "ops": ops, "score": score,
            "hash": harness_hash(harness), "evaluator_version": EVALUATOR_VERSION,
            "time": time.time()}, readonly=True)

    def archive(self):
        out = []
        for v in sorted(os.listdir(self._p("archive"))):
            meta = _read(self._p("archive", v, "meta.json"))
            harness = _read(self._p("archive", v, "harness.json"))
            if harness_hash(harness) != meta["hash"]:
                raise SystemExit(f"archive {v} was modified after it was written")
            meta["harness"] = harness
            if meta["score"] is None and v == "v0000":
                meta["score"] = self.state.get("baseline_score")
            out.append(meta)
        return out

    def events(self):
        path = self._p("log", "events.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(line) for line in f if line.strip()]

    def _log_event(self, event):
        path = self._p("log", "events.jsonl")
        prev = "0" * 16
        if os.path.exists(path):
            with open(path, "rb") as f:
                lines = f.read().splitlines()
            if lines:
                prev = json.loads(lines[-1])["hash"]
        event = dict(event, ts=round(time.time(), 2), evaluator_version=EVALUATOR_VERSION, prev=prev)
        event["hash"] = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()[:16]
        with open(path, "a") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    def verify_log(self):
        """Recompute the hash chain; returns the number of events or raises."""
        prev = "0" * 16
        for i, e in enumerate(self.events()):
            body = {k: v for k, v in e.items() if k != "hash"}
            h = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
            if e["prev"] != prev or e["hash"] != h:
                raise SystemExit(f"event log broken at line {i + 1}")
            prev = e["hash"]
        return len(self.events())

    # --------------------------------------------------------------- noise
    def measure_noise(self, reps=5, factor=2.0):
        """Run the starting harness several times; anything smaller than
        `factor` standard deviations is not a gain, it is weather."""
        base = self.archive()[0]["harness"]
        self.ev.prefetch([(base, sp, 900000 + i) for i in range(reps)
                          for sp in ("holdout_a", "holdout_b")])
        a = [self.ev.evaluate(base, "holdout_a", 900000 + i)["score"] for i in range(reps)]
        b = [self.ev.evaluate(base, "holdout_b", 900000 + i)["score"] for i in range(reps)]
        sd = max(statistics.pstdev(a), statistics.pstdev(b))
        self.state.update(threshold=round(max(factor * sd, 0.01), 4), noise_sd=round(sd, 4),
                          baseline_score=round((statistics.mean(a) + statistics.mean(b)) / 2, 4))
        self._save_state()
        self._log_event({"type": "noise", "reps": reps, "scores_a": a, "scores_b": b,
                         "sd": self.state["noise_sd"], "threshold": self.state["threshold"]})
        return self.state["threshold"]

    # ---------------------------------------------------------------- step
    def select_parent(self):
        """Sample by score plus an exploration bonus, not just the best: weaker
        branches are kept alive because the eventual best often descends from one."""
        arch = self.archive()
        low = min(a["score"] or 0 for a in arch)
        w = [(0.15 + (a["score"] or 0) - low) / (1 + 0.5 * self.state["tries"].get(a["version"], 0))
             for a in arch]
        return self.rng.choices(arch, w)[0]

    def collect_failures(self, harness, seed):
        res = self.ev.evaluate(harness, "dev", seed, trace=True)
        fam, errors, samples = {}, {"max_steps": 0, "format": 0, "wrong": 0}, []
        for t in self.dev:
            ok = res["solved"][t["id"]]
            f = fam.setdefault(t.get("family", "task"), [0, 0])
            f[0] += ok
            f[1] += 1
            if ok:
                continue
            r = res["raw"].get(t["id"]) or {}
            ans = r.get("answer")
            kind = ("max_steps" if ans is None else
                    "format" if normalize(t["answer"]) in str(ans) else "wrong")
            errors[kind] += 1
            if len(samples) < 10:
                samples.append({"prompt": t["prompt"][:200], "expected": t["answer"], "got": ans,
                                "steps": r.get("steps"), "trace": (r.get("trace") or [])[:4]})
        return {"dev_score": round(res["score"], 3), "solved_by_family": fam, "errors": errors,
                "samples": samples}

    def smoke_test(self, harness, seed):
        easy = [t for t in self.dev if t.get("family") == "easy"][:3] or self.dev[:3]
        try:
            raw = self.ev.runner.run(harness, [T.public(t, self.ev.runner.sim) for t in easy], seed)
            return all((raw.get(t["id"]) or {}).get("answer") is not None for t in easy)
        except Exception:
            return False

    def step(self):
        if self.state.get("threshold") is None:
            self.measure_noise()
        self.state["step"] += 1
        n = self.state["step"]
        seed = self.state["base_seed"] + n
        spent0 = self.ev.spent_tokens
        parent = self.select_parent()
        self.state["tries"][parent["version"]] = self.state["tries"].get(parent["version"], 0) + 1
        evidence = self.collect_failures(parent["harness"], seed)

        cands, records, seen = {}, [], {parent["hash"]}
        for i in range(self.k):
            name = f"c{i + 1}"
            rec = {"name": name, "ops": [], "ok": False}
            try:
                child, ops = self.improver.propose(parent["harness"], evidence)
                imp.validate(child, self.limits["max_prompt_chars"])
                rec.update(ops=ops, hash=harness_hash(child), harness=child)
                if rec["hash"] in seen:
                    rec["note"] = "duplicate"
                else:
                    seen.add(rec["hash"])
                    cands[name] = child
            except Exception as e:  # an invalid proposal is just a rejected one
                rec["note"] = f"invalid: {e}"[:200]
            records.append(rec)
        with ThreadPoolExecutor(max(1, min(self.ev.runner.parallel, len(cands) or 1))) as ex:
            smoke = dict(zip(cands, ex.map(lambda h: self.smoke_test(h, seed), cands.values())))
        for rec in records:      # smoke tests run side by side; only survivors get the full evaluation
            if rec["name"] in smoke:
                rec["ok"] = smoke[rec["name"]]
                if not rec["ok"]:
                    rec["note"] = "failed smoke test"
                    del cands[rec["name"]]

        d = gate.decide(self.ev, parent["harness"], cands, seed, self.state["threshold"], self.limits)
        winner = d.get("winner_a") if d["accept"] else None
        version = None
        if winner:
            version = "v%04d" % len(self.archive())
            score = (d["scores"]["holdout_a"][winner] + d["scores"]["holdout_b"][winner]) / 2
            ops = next(r["ops"] for r in records if r["name"] == winner)
            self._archive(version, cands[winner], parent["version"], n, ops, round(score, 4))
        self._save_state()
        ev = self._log_event({
            "type": "step", "step": n, "parent": parent["version"], "seed": seed,
            "candidates": records, "winner": winner, "accepted_as": version,
            "diff_summary": next((r["ops"] for r in records if r["name"] == d.get("winner_a")), []),
            "decision": "accept" if d["accept"] else "reject", "reason": d["reason"],
            "gain_a": d.get("gain_a"), "gain_b": d.get("gain_b"), "threshold": self.state["threshold"],
            "scores": d.get("scores"), "side_metrics": d.get("side_metrics"),
            "dev_score": evidence["dev_score"], "cost_tokens": self.ev.spent_tokens - spent0})
        self.log(f"step {n:3d}  parent {parent['version']}  {ev['decision']:6s} {ev['reason']:<28s}"
                 f" gains {d.get('gain_a')}/{d.get('gain_b')}  tokens {ev['cost_tokens']}"
                 + (f"  -> {version} {ev['diff_summary']}" if version else ""))
        return ev

    def run(self, steps, budget_tokens=None, rules_every=10):
        start = self.ev.spent_tokens
        for _ in range(steps):
            if budget_tokens and self.ev.spent_tokens - start >= budget_tokens:
                self.log(f"token budget {budget_tokens} used up; stopping")
                break
            self.step()
            if rules_every and self.state["step"] % rules_every == 0:
                self.distill()
        return self.archive()

    # --------------------------------------------------------------- rules
    def distill(self):
        gen = int(self.rules.get("generation", 0)) + 1
        self.rules = imp.distill(self.events(), gen)
        _write(self._p("rules.json"), self.rules)
        with open(self._p("rules.md"), "w") as f:
            f.write(f"# 规则（第 {gen} 代，提炼自第 1–{self.state['step']} 步）\n\n"
                    "每条按「条件｜动作｜例外」书写；用于新一轮之前冻结，不在轮中修改。\n\n"
                    + ("\n".join(self.rules["text"]) or "（证据不足，暂无规则）") + "\n")
        if hasattr(self.improver, "rules"):
            self.improver.rules = self.rules
        self._log_event({"type": "rules", "generation": gen, "count": len(self.rules["text"])})
        return self.rules

    # ---------------------------------------------- human-only milestones
    def best(self):
        return max(self.archive(), key=lambda a: a["score"] or 0)

    def final_eval(self, seeds=3):
        """Milestone check on data the loop never touched. Run by a person."""
        arch = self.archive()
        out = {}
        for a in (arch[0], self.best()):
            sc = [self.ev.evaluate(a["harness"], "final", 800000 + i)["score"] for i in range(seeds)]
            out[a["version"]] = {"mean": round(statistics.mean(sc), 4),
                                 "sd": round(statistics.pstdev(sc), 4)}
        self._log_event({"type": "final_eval", "by": getpass.getuser(), "result": out})
        return out

    def promote(self, version, dest):
        entry = next((a for a in self.archive() if a["version"] == version), None)
        if not entry:
            raise SystemExit(f"no such version {version}")
        _write(dest, entry["harness"])
        self._log_event({"type": "promoted", "version": version, "to": os.path.abspath(dest),
                         "by": getpass.getuser()})
        return entry


def ignition_test(ws, runner, rules, runs=3, steps=10, k=4, log=print):
    """Did the loop produce a better *improver*, or only a better agent?
    Same starting agent, same budget (steps x k candidates), several runs each:
    arm A improves with no rules, arm B with the distilled rules."""
    src = EvolveLoop(ws, runner, log=None)
    arms = {"no_rules": [], "with_rules": []}
    for arm, arm_rules in (("no_rules", {}), ("with_rules", rules)):
        for r in range(runs):
            tmp = tempfile.mkdtemp(prefix="dh-ignite-")
            try:
                for d in ("agent", "tasks", "sealed"):
                    shutil.copytree(os.path.join(ws, d), os.path.join(tmp, d))
                os.makedirs(os.path.join(tmp, "archive"))
                os.makedirs(os.path.join(tmp, "log"))
                st = dict(src.state, step=0, tries={}, base_seed=src.state["base_seed"] + 1000 * (r + 1))
                _write(os.path.join(tmp, "state.json"), st)
                loop = EvolveLoop(tmp, runner, imp.MutationImprover(arm_rules, seed=r + 1), k=k,
                                  log=None, evaluator=src.ev)
                loop.run(steps, rules_every=0)
                best = loop.best()["harness"]
                sc = statistics.mean(src.ev.evaluate(best, "final", 700000 + i)["score"]
                                     for i in range(2))
                arms[arm].append(round(sc, 4))
                log(f"  {arm} run {r + 1}: final {sc:.3f} ({len(loop.archive()) - 1} accepted)")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
    a, b = arms["no_rules"], arms["with_rules"]
    diff = statistics.mean(b) - statistics.mean(a)
    se = math.sqrt((statistics.pvariance(a) + statistics.pvariance(b)) / max(1, runs))
    verdict = ("with_rules better" if diff > 2 * se and se > 0 else
               "with_rules worse" if diff < -2 * se and se > 0 else "no significant difference")
    out = {"no_rules": a, "with_rules": b, "diff": round(diff, 4), "se": round(se, 4),
           "verdict": verdict, "budget_per_run": f"{steps} steps x {k} candidates"}
    src._log_event({"type": "ignition", "by": getpass.getuser(), "result": out})
    return out

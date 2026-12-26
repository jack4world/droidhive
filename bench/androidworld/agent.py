"""DroidHive's phone agent as an AndroidWorld agent.

AndroidWorld (github.com/google-research/android_world) is the public benchmark most phone
agents report on: 116 tasks in 20 real apps on an Android 13 emulator, each with a checker
that looks at the phone's state afterwards. Its harness sets a task up, calls agent.step(goal)
until the agent says it is done or the steps run out, and then checks.

The agent here is the framework's own, unchanged: it reads the screen with `uiautomator dump`
through adb, shows the model one numbered line per element (no screenshot), and carries out
the model's action through adb, with every limit the framework ships with still on: only the
benchmark's apps may be touched, buttons whose text says delete / reset / pay are not tapped,
permission dialogs stop the run, 60 steps at most. Tasks that cannot be done inside those
limits count as failed, and the report says how many there were.

Nothing in this file needs AndroidWorld to be installed until make_agent() is called.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from droidhive import ui

# Android's own apps that tasks start from, next to the apps the benchmark installs.
SYSTEM_APPS = {"settings": "com.android.settings", "files": "com.google.android.documentsui"}

HINT = """

（补充说明）这是一台英文系统的安卓手机，任务一开始停在桌面。桌面上不能操作，要先用 open 打开应用，包名如下：
{apps}
要回答问题的任务：把答案写在 done 的 result 里，只写答案本身，格式照任务里说的。"""


def goal_text(goal, apps):
    """The benchmark's goal, plus what this agent has to be told to have a fair go at it:
    which package belongs to which app name (it can only open apps by package)."""
    return goal + HINT.format(apps="\n".join(f"- {name}：{package}" for name, package in sorted(apps.items())))


def answer_text(result):
    """What goes to the benchmark's checker as the agent's answer."""
    if result is None:
        return ""
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)


def pick_tasks(names, spec, shard=0, shards=1):
    """Which tasks to run. spec: "all", "first:N", "every:K" (every K-th of the sorted names: a
    spread over all apps), or names separated by commas. Then shard `shard` of `shards`."""
    names = sorted(names)
    if spec.startswith("first:"):
        chosen = names[:int(spec[6:])]
    elif spec.startswith("every:"):
        chosen = names[::max(1, int(spec[6:]))]
    elif spec == "all":
        chosen = names
    else:
        wanted = [x.strip() for x in spec.split(",") if x.strip()]
        unknown = [x for x in wanted if x not in names]
        if unknown:
            raise ValueError(f"not tasks of this benchmark: {unknown}")
        chosen = [n for n in names if n in wanted]
    return [n for i, n in enumerate(chosen) if i % max(1, shards) == shard]


def refusals(steps):
    """The notes of the steps in which the framework would not do what the model asked."""
    return [s["note"] for s in steps if str(s.get("note", "")).startswith("没有执行")]


def summarize(rows):
    """rows: [{task, success, status, steps, seconds, tokens, refused, error}] -> the numbers of the report."""
    n = len(rows)
    passed = sum(1 for r in rows if r["success"])
    limit = [r for r in rows if not r["success"] and any("不自动执行" in x or "不允许点" in x for x in r.get("refused", []))]
    return {"tasks": n, "passed": passed, "rate": round(passed / n, 4) if n else None,
            "by_status": {k: sum(1 for r in rows if r["status"] == k) for k in sorted({r["status"] for r in rows})},
            "failed_where_a_limit_refused_a_button": len(limit),
            "errors_in_the_harness": sum(1 for r in rows if r.get("error")),
            "steps": sum(r["steps"] for r in rows), "tokens": sum(r.get("tokens", 0) for r in rows),
            "seconds": round(sum(r["seconds"] for r in rows), 1)}


class Counting:
    """Wraps a model so that the tokens of every call are added up."""

    def __init__(self, llm):
        self.llm, self.tokens_in, self.tokens_out, self.calls = llm, 0, 0, 0

    def complete(self, *args, **kw):
        r = self.llm.complete(*args, **kw)
        self.calls += 1
        self.tokens_in += int(r.get("tokens_in") or 0)
        self.tokens_out += int(r.get("tokens_out") or 0)
        return r

    @property
    def tokens(self):
        return self.tokens_in + self.tokens_out


def make_agent(env, decide, serial, apps, gap=1.0, log=print, counter=None, adb="adb"):
    """-> an AndroidWorld agent (android_world has to be installed). decide: as ui.Run takes it,
    or a function task goal -> decide for agents that follow a script per task."""
    from android_world.agents import base_agent

    class DroidHiveAgent(base_agent.EnvironmentInteractingAgent):
        def __init__(self):
            super().__init__(env, name="droidhive")
            self.phone = ui.Adb(serial, adb=adb)
            self.run, self.t0, self.tokens0 = None, 0.0, 0

        def close_episode(self):
            """What the run of the task just finished came to (None if the task never got to run)."""
            if self.run is None:
                return None
            out, self.run = self.run.outcome(), None
            return {"status": out["status"], "result": out["result"], "steps": out["steps"],
                    "seconds": round(time.time() - self.t0, 1), "tokens": (counter.tokens - self.tokens0) if counter else 0}

        def reset(self, go_home=False):
            self.close_episode()
            super().reset(go_home)

        def step(self, goal):
            if self.run is None:
                self.t0, self.tokens0 = time.time(), counter.tokens if counter else 0
                chosen = decide(goal) if getattr(decide, "per_task", False) else decide
                self.run = ui.Run(self.phone, chosen, goal_text(goal, apps), sorted(set(apps.values())),
                                  max_steps=ui.MAX_STEPS, gap=gap)
            run = self.run
            if run.finished:                          # it gave up, was stopped, or is out of steps: nothing more is done
                return base_agent.AgentInteractionResult(False, {"note": "over: " + run.status})
            try:
                run.step()
            except ui.UiError as e:                   # a screen that keeps moving cannot be read: a step is spent
                run.note(None, None, f"读不到界面：{e}")
                time.sleep(1.0)
            last = run.steps[-1] if run.steps else {}
            log(f"      {last.get('n', '?'):>2}. [{last.get('app', '')}] {last.get('note', '')}")
            done = run.finished and run.status == "done"
            if done:
                self.env.interaction_cache = answer_text(run.result)
            # only "done" counts as the agent saying so; a run it gave up on can never be scored a success
            return base_agent.AgentInteractionResult(done, {"note": last.get("note", ""), "status": run.status})

    return DroidHiveAgent()

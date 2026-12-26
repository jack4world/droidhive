"""Run DroidHive's phone agent on AndroidWorld tasks, on an emulator that is already running.

    python bench/androidworld/run.py --setup --tasks every:8          # a spread of 15 tasks, real model
    python bench/androidworld/run.py --tasks all --shard 0 --shards 4 # a quarter of all 116
    python bench/androidworld/run.py --setup --model none --tasks SystemBluetoothTurnOn,ContactsAddContact
                                                                      # no model: checks that the pipeline works

Needs: android_world installed (see its README), the emulator it asks for (Pixel 6, Android 13
/ API 33, a google_apis image, started with `-grpc 8554`), and for a real run the model in the
environment (DROIDHIVE_LLM, DROIDHIVE_MODEL, the key). --setup installs the benchmark's apps
on the emulator; it has to be done once per fresh emulator.

--model none: no model is called. The agent says "done" at once (so every task that is not
already solved must be scored as failed), except where a fixed script for the task is known.
It shows that tasks are set up, acted on through this framework's own adb driver, and checked.
"""
import argparse
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
import agent as A
from droidhive import ui

# Fixed steps for a few tasks, for the run without a model.
SCRIPTS = {
    "SystemBluetoothTurnOn": [{"action": "open", "app": "com.android.settings"}, {"action": "tap", "find": "Connected devices", "scroll": True},
                              {"action": "tap", "find": "Connection preferences"}, {"action": "tap", "find": "Bluetooth"},
                              {"action": "tap", "find": "Use Bluetooth"}, {"action": "wait", "seconds": 2}],
}


def scripted(names_by_goal):
    """decide for --model none: the task's fixed script if there is one, else "done" at once."""
    def per_task(goal):
        name = names_by_goal.get(goal)
        return ui.Script(SCRIPTS[name]) if name in SCRIPTS else ui.Script([])
    per_task.per_task = True
    return per_task


def make_env(console_port, adb_path, grpc_port):
    """AndroidWorld's environment for a running emulator, with the screen read through
    uiautomator instead of its accessibility-forwarding app: this agent reads the screen with
    uiautomator too, and a uiautomator dump switches accessibility services off while it runs."""
    from android_env import loader
    from android_env.components import config_classes
    from android_world.env import android_world_controller as awc
    from android_world.env import interface
    launcher = config_classes.EmulatorLauncherConfig(emulator_console_port=console_port, adb_port=console_port + 1,
                                                     grpc_port=grpc_port)
    if hasattr(launcher, "connect_to_existing"):
        setattr(launcher, "connect_to_existing", True)
    config = config_classes.AndroidEnvConfig(
        task=config_classes.FilesystemTaskConfig(path=awc._write_default_task_proto()),
        simulator=config_classes.EmulatorConfig(emulator_launcher=launcher,
                                                adb_controller=config_classes.AdbControllerConfig(adb_path=adb_path)))
    controller = awc.AndroidWorldController(loader.load(config), a11y_method=awc.A11yMethod.UIAUTOMATOR)
    return interface.AsyncAndroidEnv(controller)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tasks", default="every:8", help='all, first:N, every:K, or task names separated by commas')
    p.add_argument("--shard", type=int, default=0)
    p.add_argument("--shards", type=int, default=1)
    p.add_argument("--model", default="env", choices=["env", "none"], help="env: the model configured in the environment")
    p.add_argument("--setup", action="store_true", help="install and set up the benchmark's apps first (once per fresh emulator)")
    p.add_argument("--console-port", type=int, default=5554)
    p.add_argument("--grpc-port", type=int, default=8554)
    p.add_argument("--adb", default=shutil.which("adb") or "adb")
    p.add_argument("--gap", type=float, default=1.0, help="seconds to let the screen settle after an action")
    p.add_argument("--budget-tokens", type=int, default=0, help="stop starting new tasks once this many tokens are used (0: no limit)")
    p.add_argument("--out", default="androidworld_out")
    a = p.parse_args()

    counter = None
    if a.model == "env":
        from droidhive.agent.llm import Sim, from_env
        llm = from_env()
        if llm is None or isinstance(llm, Sim):
            sys.exit("no real model configured: set DROIDHIVE_LLM, DROIDHIVE_MODEL and the key (or use --model none)")
        counter = A.Counting(llm)

    os.environ.setdefault("GRPC_VERBOSITY", "ERROR")
    from android_world import checkpointer as checkpointer_lib
    from android_world import constants, registry, suite_utils
    from android_world.env import env_launcher
    from android_world.env.setup_device import setup

    env = make_env(a.console_port, a.adb, a.grpc_port)
    t0 = time.time()
    if a.setup:
        print("== installing and setting up the benchmark's apps on the emulator", flush=True)
    env_launcher.setup_env(env, emulator_setup=a.setup, freeze_datetime=True)
    if a.setup:
        print(f"   done in {time.time() - t0:.0f} s", flush=True)

    family = registry.TaskRegistry.ANDROID_WORLD_FAMILY
    known = registry.TaskRegistry().get_registry(family=family)
    names = A.pick_tasks(list(known), a.tasks, a.shard, a.shards)
    apps = dict(A.SYSTEM_APPS)
    for app in setup._APPS:
        try:
            apps[app.app_name] = app.package_name()
        except Exception:                             # an app without a package of its own
            pass
    suite = suite_utils.create_suite(known, n_task_combinations=1, seed=30, tasks=names)
    suite.suite_family = family
    by_goal = {inst.goal: name for name, instances in suite.items() for inst in instances}
    print(f"== {len(names)} of {len(known)} tasks (shard {a.shard + 1} of {a.shards}), model: "
          + (f"{os.environ.get('DROIDHIVE_MODEL')}" if counter else "none"), flush=True)

    decide = ui.llm_decider(counter) if counter else scripted(by_goal)
    serial = f"emulator-{a.console_port}"
    agent = A.make_agent(env, decide, serial, apps, gap=a.gap, counter=counter, adb=a.adb)
    os.makedirs(a.out, exist_ok=True)

    rows = []

    def after_each(episodes, print_summary=False):
        """Called by the harness after every task: write down what this agent's own record says."""
        e = episodes[-1]
        mine = agent.close_episode() or {"status": "not_run", "steps": [], "seconds": 0, "tokens": 0, "result": None}
        error = e.get(constants.EpisodeConstants.EXCEPTION_INFO)
        success = float(e.get(constants.EpisodeConstants.IS_SUCCESSFUL) or 0) > 0.5 and not error
        row = {"task": e[constants.EpisodeConstants.TASK_TEMPLATE], "goal": e[constants.EpisodeConstants.GOAL], "success": success,
               "status": mine["status"], "steps": len(mine["steps"]), "seconds": mine["seconds"], "tokens": mine["tokens"],
               "refused": A.refusals(mine["steps"]), "answer": A.answer_text(mine["result"])[:300],
               "notes": [s["note"] for s in mine["steps"]], "error": (str(error)[-600:] if error else None)}
        rows.append(row)
        print(f"   -> {'PASS' if success else 'fail'}  {row['task']}  ({row['status']}, {row['steps']} steps, {row['tokens']:,} tokens)"
              + (f"  harness error: {row['error'].splitlines()[-1][:160]}" if error else ""), flush=True)
        with open(os.path.join(a.out, f"results-{a.shard}.json"), "w", encoding="utf-8") as f:
            json.dump({"model": os.environ.get("DROIDHIVE_MODEL") if counter else "none", "tasks": a.tasks, "shard": a.shard,
                       "shards": a.shards, "summary": A.summarize(rows), "rows": rows}, f, ensure_ascii=False, indent=1)
        if a.budget_tokens and counter and counter.tokens > a.budget_tokens:
            raise KeyboardInterrupt(f"token budget of {a.budget_tokens:,} used up")

    try:
        suite_utils.run(suite, agent, checkpointer=checkpointer_lib.IncrementalCheckpointer(os.path.join(a.out, f"aw-{a.shard}")),
                        process_episodes_fn=after_each)
    except KeyboardInterrupt as e:
        print(f"stopped early: {e}", flush=True)
    finally:
        try:
            env.close()
        except Exception:
            pass
    s = A.summarize(rows)
    print(f"\n== {s['passed']} of {s['tasks']} tasks passed" + (f" ({s['rate']:.1%})" if s["tasks"] else "")
          + f"; {s['steps']} steps, {s['tokens']:,} tokens, {s['seconds']:.0f} s in the agent")
    print(f"   how the agent's runs ended: {s['by_status']}")
    print(f"   failed with a button refused by the framework's limits: {s['failed_where_a_limit_refused_a_button']}; "
          f"errors in the harness: {s['errors_in_the_harness']}")
    print("RESULT:", "ran" if rows else "NOTHING RAN")
    sys.exit(0 if rows else 1)


if __name__ == "__main__":
    main()

"""Command line: python -m droidhive <command>"""
import argparse
import json
import os
import sys


def _token(args):
    tok = getattr(args, "token", None) or os.environ.get("DROIDHIVE_TOKEN", "")
    if not tok:
        sys.exit("set DROIDHIVE_TOKEN (the same secret on the coordinator and every phone)")
    return tok


def _client(args):
    from .client import Client
    url = args.coordinator or os.environ.get("DROIDHIVE_URL", "http://127.0.0.1:8787")
    return Client(url, _token(args))


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# ------------------------------------------------------------------ cluster
def cmd_coordinator(a):
    from .agent.llm import from_env
    from .coordinator import serve
    from .hive import Hive
    policy = json.load(open(a.policy)) if a.policy else None
    if a.media_root and not os.path.isdir(a.media_root):
        sys.exit(f"--media-root {a.media_root}: no such folder")
    hive = Hive(a.db, policy=policy, llm=from_env(), media_root=a.media_root)
    print(f"DroidHive coordinator on {a.host}:{a.port}  db={a.db}  "
          f"llm={'on' if hive.llm else 'off (set DROIDHIVE_LLM)'}"
          + (f"  media={a.media_root}" if a.media_root else ""))
    print(f"status page: http://<this-machine>:{a.port}/")
    serve(hive, a.host, a.port, _token(a))


def cmd_worker(a):
    from .worker import Worker
    caps = [c for c, on in (("code", a.allow_code), ("shell", a.allow_shell), ("net", a.allow_net)) if on]
    if not a.coordinator:
        sys.exit("--coordinator http://<ip>:8787 is required")
    if a.allow_ui:
        from . import ui
        found = ui.devices()
        if a.adb_serial and a.adb_serial not in found or not a.adb_serial and len(found) != 1:
            sys.exit(f"--allow-ui: adb must reach exactly the phone this worker operates. adb sees: {found or 'no device'}. "
                     "Name it with --adb-serial; on the phone itself connect first (adb connect 127.0.0.1:5555).")
        caps.append("ui")
    w = Worker(a.coordinator, _token(a), name=a.name, slots=a.slots, caps=caps,
               tags=a.tag or [], state_dir=a.state_dir, plugins=a.plugins, max_temp=a.max_temp,
               min_battery=a.min_battery, handicap=a.handicap, local_llm=a.local_llm,
               sim_latency=a.sim_latency, log=None if a.quiet else print,
               net_timeout=a.net_timeout, health_cache=a.health_cache, adb_serial=a.adb_serial)
    try:
        w.run()
    except KeyboardInterrupt:
        w.stop.set()


def cmd_submit(a):
    from .agent.loop import DEFAULT_HARNESS
    c = _client(a)
    if a.file:
        spec = json.load(open(a.file))
        jid = c.submit(spec.get("name", "job"), spec["tasks"], spec.get("meta"))
    else:
        if not a.prompt:
            sys.exit("give a prompt or --file job.json")
        harness = json.load(open(a.harness)) if a.harness else json.loads(json.dumps(DEFAULT_HARNESS))
        tools = list(harness["agent"].get("tools", []))
        for extra, on in (("delegate", a.delegate), ("python", a.python), ("http_get", a.web)):
            if on and extra not in tools:
                tools.append(extra)
        harness["agent"]["tools"] = tools
        jid = c.agent(" ".join(a.prompt), harness=harness, llm=a.llm, budget_tokens=a.budget)
    print(jid)
    if a.wait:
        _print(c.wait(jid, on_progress=lambda j: print("  ", j["counts"], file=sys.stderr)))


def cmd_job(a):
    _print(_client(a).job(a.job_id))


def cmd_cancel(a):
    _print(_client(a).cancel(a.job_id))


def cmd_status(a):
    c = _client(a)
    print("tasks:", json.dumps(c.stats()["tasks"]))
    for w in c.workers():
        h = w["health"]
        state = "QUAR" if w["quarantined"] else ("up" if w["alive"] else "gone")
        print(f"  {w['name']:<22} {state:<5} run={w['running']} done={w['done']} "
              f"bad={w['failed'] + w['lost']} bat={h.get('battery')} temp={h.get('temp')} "
              f"score={w['score']}" + (f"  resting:{h['throttled']}" if h.get("throttled") else ""))
    for j in c.jobs()[:10]:
        print(f"  {j['id']} {j['state']:<8} {j['name']:<20} {json.dumps(j['counts'])}")


def cmd_extract(a):
    from . import extract as X
    from .extract.schema import MEDIA_SCHEMA
    if a.action == "schema":
        _print(MEDIA_SCHEMA)
        return
    if a.action == "demo" and a.media:
        from .extract.visual import media_demo
        out = a.out if a.out != "extract_out" else ("media_real_check" if a.real else "extract_media_demo")
        ok, _ = media_demo(out, chaos=a.chaos, real=a.real)
        if a.real:
            print("RESULT:", "pictures and video frames reach the real model and it answers" if ok else "CHECK FAILED")
            sys.exit(0 if ok else 1)
        print("RESULT:", "all checks passed" if ok else "CHECK FAILED")
        sys.exit(0 if ok else 1)
    if a.action == "demo":
        from .extract.demo import demo
        ok, _ = demo(a.items, a.out, android=a.android, chaos=a.chaos)
        print("RESULT:", "all checks passed" if ok else "CHECK FAILED")
        sys.exit(0 if ok else 1)
    if not a.input:
        sys.exit(f"extract {a.action} needs --input rows.jsonl (or .csv)")
    schema = X.load_schema(a.schema) if a.schema else MEDIA_SCHEMA
    source = lambda: X.iter_rows(a.input, a.id_field, a.text_field,
                                 need_text=not (a.image_field or a.video_field))
    if a.action == "estimate":
        try:
            e = X.estimate(source, schema, a.text_field, a.image_field, a.video_field, a.frames,
                           price_in=a.price_in, price_out=a.price_out)
        except X.InputError as err:
            sys.exit(str(err))
        print(f"{e['rows']:,} rows, {e['distinct']:,} distinct to analyse"
              + (f", {e['images']:,} pictures, {e['videos']:,} videos x {e['frames_per_video']} frames"
                 if e["images"] or e["videos"] else ""))
        print(f"input tokens   {e['tokens_in'][0]:,} to {e['tokens_in'][1]:,}")
        print(f"output tokens  {e['tokens_out'][0]:,} to {e['tokens_out'][1]:,}")
        if "cost" in e:
            print(f"cost           {e['cost'][0]:,} to {e['cost'][1]:,} (at the prices you gave, per million tokens)")
        print("This is a guess from character counts; models count Chinese very differently, and retries "
              "are not included.\nFor a measured figure run: extract run --sample 200 (it projects the full cost).")
        return
    if a.action == "label-sheet":
        out = a.out if a.out != "extract_out" else "labels.csv"
        try:
            n = X.label_sheet(source, schema, out, a.sample or 200, id_field=a.id_field, text_field=a.text_field,
                              image_field=a.image_field, video_field=a.video_field)
        except X.InputError as err:
            sys.exit(str(err))
        print(f"{n} rows to label in {out}; what goes in each column: {os.path.splitext(out)[0]}.guide.txt")
        print(f"when it is filled in: python -m droidhive extract run --input {out} --gold {out} --out check"
              + (f" --schema {a.schema}" if a.schema else ""))
        return
    metrics = [m for m in a.metrics.split(",") if m] if a.metrics else None
    try:
        gold = X.load_gold(a.gold, schema, a.id_field) if a.gold else None
        _, summary = X.run_stream(
            _client(a), source, schema, a.out, llm=a.llm,
            chunk=a.chunk, budget_tokens=a.budget, sample=a.sample, gold=gold, metrics=metrics,
            time_field=a.time_field, id_field=a.id_field, text_field=a.text_field, fresh=a.fresh,
            image_field=a.image_field, video_field=a.video_field, frames=a.frames,
            batch=a.batch, parallel=a.parallel, terse=a.terse, keep_raw=a.keep_raw,
            progress=lambda j: print("  ", j["counts"], file=sys.stderr))
    except X.InputError as e:
        sys.exit(str(e))
    run = summary["run"]
    if run["resumed_texts"]:
        print(f"resumed: {run['resumed_texts']} texts were already analysed by an earlier run in {a.out}/")
    print(f"{summary['rows']} rows: {summary['status']}; {run['tokens']} tokens "
          f"({run['tokens_per_text']} per text, {run['duplicates']} duplicates not re-analysed)")
    if run["tokens_in"] or run["tokens_out"]:
        line = f"tokens in {run['tokens_in']:,}, out {run['tokens_out']:,}; {run['model_calls']:,} model calls"
        if run["batch"] > 1:
            line += f" ({run['batch']} texts per call; {run['asked_again_alone']} texts had to be asked again alone)"
        if a.price_in is not None and a.price_out is not None:
            line += f"; cost {(run['tokens_in'] * a.price_in + run['tokens_out'] * a.price_out) / 1e6:,.4f} at the prices you gave"
        print(line)
    print(f"this run took {run['seconds']} s")
    if run.get("projected_tokens_full_run"):
        print(f"a full run would take about {run['projected_tokens_full_run']} tokens at this rate")
    for line in summary["findings"]:
        print(" -", line)
    acc = summary.get("accuracy")
    if acc and acc["compared"]:
        print(f"agreement with the labels ({acc['compared']} of {acc['labelled']} labelled rows compared):")
        for name, rate in acc["fields"].items():
            lo, hi = acc["interval"][name]
            print(f"  {name:<14} {rate:6.1%}   95% interval {lo:.1%} to {hi:.1%}   ({acc['counts'][name][0]} of {acc['counts'][name][1]})")
        for name, n in acc.get("unanswered", {}).items():
            if n:
                print(f"  {name}: the model left {n} of these empty (it is told to, when the text does not say)")
        if acc.get("patterns"):
            print("  most common disagreements (field: label -> model's answer):")
            for x in acc["patterns"][:8]:
                print(f"    {x['n']:>4}  {x['field']}: {x['human']} -> {'(empty)' if x['model'] is None else x['model']}")
        if acc["disagreements"]:
            print(f"  every disagreement is listed in {a.out}/disagreements.csv")
    print(f"written to {a.out}/: results.csv, results.jsonl, summary.json, report.html")
    if not run["complete"]:
        print("NOT COMPLETE:", "the token budget ran out" if run["stopped"] == "budget" else
              "some rows could not be analysed (the 'problems' column says why, where known)",
              f"({summary['status'].get('failed', 0)} rows have no result). "
              "Run the same command again to try just those.")
        for err in run["errors"]:
            print("  what the phones reported:", err.strip().splitlines()[-1][:200])
        if any("no_llm" in err for err in run["errors"]):
            print("协调器启动时没有配置模型：启动协调器前先设置 DROIDHIVE_LLM、DROIDHIVE_MODEL 和对应的 key。")
    sys.exit(0 if run["complete"] else 2)


def cmd_ui(a):
    from . import ui
    if a.action in ("screen", "check"):
        found = ui.devices()
        if not found:
            sys.exit("adb 看不到任何手机。接上 USB 并允许调试，或在手机的 Termux 里先 adb connect 127.0.0.1:5555。")
        if not a.serial and len(found) > 1:
            sys.exit(f"adb 看到了多台手机 {found}，用 --serial 指定一台。")
        phone = ui.Adb(a.serial)
        try:
            if a.action == "screen":
                print(phone.screen().describe())
                return
            print(f"检查能否操作这台手机（打开 {a.app}，点开一项，再返回；不涉及模型）")
            ok = ui.self_check(phone, a.app, a.tap)
        except (ui.UiError, ui.Refused) as e:
            hint = ""
            if "INJECT_EVENTS" in str(e) or "SecurityException" in str(e):
                hint = "\n这台手机不允许通过 USB 模拟点击。小米、红米：在开发者选项里打开“USB 调试（安全设置）”后重试。"
            elif "unauthorized" in str(e):
                hint = "\n手机上会弹出“允许 USB 调试吗”，点允许后重试。"
            sys.exit(f"操作失败：{e}{hint}")
        print("RESULT:", "this phone can be operated, and the limits hold" if ok else "CHECK FAILED")
        sys.exit(0 if ok else 1)
    if not a.goal or not a.apps:
        sys.exit('ui run needs a goal and --apps, e.g.: ui run --apps com.example.shop "打开订单页，读出最近一单的状态"')
    c = _client(a)
    jid = c.ui(" ".join(a.goal), [x for x in a.apps.split(",") if x], start=a.start, llm=a.llm,
               max_steps=a.max_steps, phone=a.phone, budget_tokens=a.budget, read_only=a.read_only)
    print(jid)
    if a.wait:
        job = c.wait(jid)
        out = (job.get("outputs") or {}).get("ui")
        if not out:
            _print(job)
            sys.exit(1)
        for s in out["steps"]:
            print(f"  {s['n']:>2}. {s['note']}")
        print("status:", out["status"])
        print("result:", out["result"])
        sys.exit(0 if out["status"] == "done" else 2)


def cmd_doctor(a):
    """First thing to run on a phone: what can DroidHive see and use here?"""
    import shutil
    from .device import HealthProbe, probe_static
    info = probe_static()
    probe = HealthProbe(a.max_temp, a.min_battery, cache_seconds=0)
    h = probe.read()
    ram = info.get("ram_mb") or 2048
    slots = max(1, min(info["cores"] // 2, ram // 700, 4))
    have = lambda c: "found" if shutil.which(c) else "NOT found"
    print("DroidHive doctor")
    print(f"  python         {info['python']} ({info['arch']})")
    print(f"  device         {info['model']}, Android {info['android'] or 'not detected'}")
    print(f"  cores / RAM    {info['cores']} / {info['ram_mb']} MB, speed score {info['perf']}")
    print(f"  slots          {slots} (default for this device)")
    print(f"  battery        {h['battery']}% plugged={h['plugged']} temp={h['temp']} C "
          f"[source: {h['battery_source'] or 'none'}]")
    print(f"  cpu temp       {h['cpu_temp']} C")
    print(f"  free memory    {h['mem_free_mb']} MB")
    print(f"  would rest now {h['throttled'] or 'no'}")
    print(f"  getprop        {have('getprop')}")
    print(f"  termux-api     {have('termux-battery-status')}"
          + ("" if shutil.which("termux-battery-status") else
             "  (install the Termux:API app, then: pkg install termux-api)"))
    print(f"  wake lock      {have('termux-wake-lock')}")
    from . import ui as _ui
    print(f"  adb            {have('adb')}" + (f", devices: {_ui.devices() or 'none'}" if shutil.which("adb") else
                                              "  (only needed to operate the screen: pkg install android-tools)"))
    print(f"  ffmpeg         {have('ffmpeg')}"
          + ("" if shutil.which("ffmpeg") else "  (only needed for pictures and video: pkg install ffmpeg)"))
    problems = []
    if (h["battery"] is None or h["temp"] is None) and (shutil.which("getprop") or "com.termux" in sys.prefix):
        print("  WARNING        no battery level or temperature reading: this phone cannot protect "
              "itself from heat or a flat battery until Termux:API works")
    if a.expect_battery is not None and h["battery"] is not None and h["battery"] != a.expect_battery:
        problems.append(f"battery reads {h['battery']}%, expected {a.expect_battery}%")
    if a.coordinator:
        from .protocol import HiveError, Http
        c = Http(a.coordinator, _token(a), timeout=10)
        try:
            c.post("/stats")
            print(f"  coordinator    reachable, clock offset {c.clock_offset:+.0f} s")
        except HiveError as e:
            print(f"  coordinator    NOT reachable: {e}")
            problems.append("coordinator not reachable")
    for p in problems:
        print("  PROBLEM       ", p)
    sys.exit(1 if problems else 0)


def cmd_prune(a):
    from .hive import Hive
    h = Hive(a.db)
    n = h.prune(a.days * 86400)
    h.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    print(f"removed {n} finished job(s) older than {a.days} day(s) from {a.db}")


def cmd_sim(a):
    from .simcluster import demo
    ok = demo(a.workers, a.chaos, a.size, a.chunks, a.subtasks, android=a.android)
    print("RESULT:", "all correct" if ok else "MISMATCH")
    sys.exit(0 if ok else 1)


# ------------------------------------------------------------------- evolve
def _runner(a):
    from .evolve.frozen.evaluator import ClusterRunner, LocalRunner
    if a.cluster:
        from .client import Client
        return ClusterRunner(Client(a.cluster, _token(a)), llm=a.llm, budget_tokens=a.eval_budget)
    if a.llm != "sim":
        sys.exit("a real model needs the cluster: add --cluster http://<coordinator>:8787")
    return LocalRunner()


def _loop(a):
    from .evolve import improver as imp
    from .evolve.loop import EvolveLoop
    improver = None
    if getattr(a, "improver", "mutation") == "llm":
        from .agent.llm import from_env
        llm = from_env()
        if llm is None:
            sys.exit("--improver llm needs DROIDHIVE_LLM and DROIDHIVE_MODEL on this machine")
        rules = json.load(open(os.path.join(a.ws, "rules.json"))) if os.path.exists(
            os.path.join(a.ws, "rules.json")) else {}
        improver = imp.LLMImprover(llm, rules)
    return EvolveLoop(a.ws, _runner(a), improver, k=a.k)


def cmd_evolve(a):
    from .evolve import loop as L
    from .evolve import tasks as T
    if a.action == "init":
        tasks = T.load_jsonl(a.tasks) if a.tasks else None
        probe = T.load_jsonl(a.probe) if a.probe else None
        L.init_workspace(a.ws, tasks=tasks, probe=probe)
        print(f"workspace ready: {a.ws}\nnext: evolve noise, then evolve run")
        return
    loop = _loop(a)
    if a.action == "noise":
        th = loop.measure_noise()
        print(f"baseline {loop.state['baseline_score']}, noise sd {loop.state['noise_sd']}, "
              f"acceptance threshold {th}")
    elif a.action == "step":
        loop.step()
    elif a.action == "run":
        loop.run(a.steps, budget_tokens=a.budget, rules_every=a.rules_every)
        print(f"archive: {[(v['version'], v['score']) for v in loop.archive()]}")
    elif a.action == "rules":
        print("\n".join(loop.distill()["text"]) or "(no rules yet)")
    elif a.action == "status":
        ev = [e for e in loop.events() if e["type"] == "step"]
        acc = sum(e["decision"] == "accept" for e in ev)
        print(f"steps {len(ev)}, accepted {acc}, threshold {loop.state.get('threshold')}, "
              f"log lines verified: {loop.verify_log()}")
        for v in loop.archive():
            print(f"  {v['version']} score={v['score']} parent={v['parent']} ops={v['ops']}")
    elif a.action == "final":
        print("Milestone check on the sealed `final` split (do this rarely, by hand).")
        _print(loop.final_eval())
    elif a.action == "ignition":
        rules = json.load(open(os.path.join(a.ws, "rules.json")))
        _print(L.ignition_test(a.ws, loop.ev.runner, rules, runs=a.runs, steps=a.steps, k=a.k))
    elif a.action == "promote":
        entry = next((v for v in loop.archive() if v["version"] == a.version), None)
        if not entry:
            sys.exit(f"no such version: {a.version}")
        base = loop.archive()[0]["harness"]
        print(f"{a.version} (score {entry['score']}) changes relative to v0000:")
        for k, v in entry["harness"]["agent"].items():
            if base["agent"].get(k) != v:
                print(f"  agent.{k}: {base['agent'].get(k)!r} -> {v!r}")
        if base["system_prompt"] != entry["harness"]["system_prompt"]:
            print(f"  system_prompt:\n    - {base['system_prompt']}\n    + {entry['harness']['system_prompt']}")
        if not sys.stdin.isatty() or input(f"Type {a.version} to approve: ").strip() != a.version:
            sys.exit("not approved; nothing written (promotion needs a person at a terminal)")
        loop.promote(a.version, a.to)
        print(f"written to {a.to}; use it with: submit --harness {a.to} ...")


def main(argv=None):
    p = argparse.ArgumentParser(prog="droidhive", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("coordinator", help="run the coordinator (PC, Pi, or the best phone)")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8787)
    s.add_argument("--db", default="hive.db")
    s.add_argument("--policy", help="JSON file overriding scheduler defaults")
    s.add_argument("--media-root", help="folder of pictures/videos that phones may fetch for `extract`")
    s.add_argument("--token")
    s.set_defaults(fn=cmd_coordinator)

    s = sub.add_parser("worker", help="run on each phone")
    s.add_argument("--coordinator")
    s.add_argument("--name")
    s.add_argument("--slots", type=int)
    s.add_argument("--tag", action="append")
    s.add_argument("--state-dir", default="~/.droidhive")
    s.add_argument("--plugins", help="folder of .py files defining extra @task kinds")
    s.add_argument("--allow-code", action="store_true", help="accept python tasks / python tool")
    s.add_argument("--allow-shell", action="store_true", help="accept shell tasks")
    s.add_argument("--allow-net", action="store_true", help="let agents fetch public web pages")
    s.add_argument("--allow-ui", action="store_true",
                   help="let tasks operate this phone's screen through adb (inside the apps each task names)")
    s.add_argument("--adb-serial", help="which adb device this worker operates, as `adb devices` shows it")
    s.add_argument("--max-temp", type=float, default=43.0, help="battery deg C at which to rest")
    s.add_argument("--min-battery", type=int, default=15, help="rest below this %% when unplugged")
    s.add_argument("--local-llm", help="OpenAI-compatible URL of a model server on this phone")
    s.add_argument("--net-timeout", type=float, default=30.0,
                   help="seconds before a request to the coordinator is given up and retried")
    s.add_argument("--health-cache", type=float, default=20.0, help=argparse.SUPPRESS)
    s.add_argument("--handicap", type=float, default=1.0, help=argparse.SUPPRESS)
    s.add_argument("--sim-latency", type=float, default=0.0, help=argparse.SUPPRESS)
    s.add_argument("--quiet", action="store_true")
    s.add_argument("--token")
    s.set_defaults(fn=cmd_worker)

    def common(s):
        s.add_argument("--coordinator")
        s.add_argument("--token")

    s = sub.add_parser("submit", help="submit an agent prompt or a job file")
    common(s)
    s.add_argument("prompt", nargs="*")
    s.add_argument("--file", help="job JSON: {name, tasks:[{key,kind,payload,deps}], meta}")
    s.add_argument("--harness", help="harness JSON (e.g. one promoted by evolve)")
    s.add_argument("--llm", default="proxy", choices=["proxy", "local", "sim"])
    s.add_argument("--budget", type=int, help="token budget for the whole job")
    s.add_argument("--delegate", action="store_true", help="let the agent split work across phones")
    s.add_argument("--python", action="store_true", help="give the agent the python tool")
    s.add_argument("--web", action="store_true", help="give the agent the http_get tool")
    s.add_argument("--wait", action="store_true")
    s.set_defaults(fn=cmd_submit)

    for name, fn in (("job", cmd_job), ("cancel", cmd_cancel)):
        s = sub.add_parser(name)
        common(s)
        s.add_argument("job_id")
        s.set_defaults(fn=fn)
    s = sub.add_parser("status", help="phones and recent jobs")
    common(s)
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("ui", help="operate a phone's screen: read it, tap, type (inside named apps only)")
    s.add_argument("action", choices=["run", "screen", "check"])
    s.add_argument("goal", nargs="*", help="run: what to get done, in plain words")
    common(s)
    s.add_argument("--apps", help="run: packages the agent may operate, comma-separated (required)")
    s.add_argument("--start", help="run: open this app first")
    s.add_argument("--phone", help="run: the worker (phone) name to run on")
    s.add_argument("--llm", default="proxy", choices=["proxy", "local"])
    s.add_argument("--max-steps", type=int, default=25)
    s.add_argument("--budget", type=int, help="run: token budget")
    s.add_argument("--wait", action="store_true")
    s.add_argument("--serial", help="screen/check: which adb device")
    s.add_argument("--app", default="com.android.settings", help="check: the app to open")
    s.add_argument("--tap", default="auto", help="check: text of the entry to tap (default: a harmless Settings entry it finds)")
    s.add_argument("--read-only", action="store_true", help="run: look only; no typing, no switches")
    s.set_defaults(fn=cmd_ui)

    s = sub.add_parser("extract", help="pull structured fields out of many texts, then report on them")
    s.add_argument("action", choices=["run", "demo", "schema", "estimate", "label-sheet"])
    common(s)
    s.add_argument("--input", help="rows to analyse: JSONL or CSV")
    s.add_argument("--schema", help="schema JSON (default: the built-in media-post schema; see `extract schema`)")
    s.add_argument("--out", default="extract_out")
    s.add_argument("--id-field", default="id")
    s.add_argument("--text-field", default="text")
    s.add_argument("--metrics", help="numeric columns to compare, e.g. likes,comments (default: auto-detect)")
    s.add_argument("--time-field", help="timestamp column, for the hour-of-day view")
    s.add_argument("--chunk", type=int, help="items per task (default 20; 5 when there are pictures or video)")
    s.add_argument("--batch", type=int, default=1,
                   help="texts per model call (default 1). More than 1 shares the field description between "
                        "texts and saves most of the tokens of short texts; compare the quality before relying on it")
    s.add_argument("--parallel", type=int, help="model calls in flight per task (default 4)")
    s.add_argument("--terse", action="store_true", help="also ask the model for compact output (measure before relying on it)")
    s.add_argument("--keep-raw", action="store_true",
                   help="save what the model actually wrote to raw_replies.jsonl (replies that did not fit are always saved)")
    s.add_argument("--budget", type=int, help="stop when the job has used this many tokens")
    s.add_argument("--sample", type=int, help="analyse a random sample first, and project the full cost; "
                                              "label-sheet: how many rows to put in the sheet (default 200)")
    s.add_argument("--fresh", action="store_true", help="ignore what an earlier run in --out already analysed")
    s.add_argument("--gold", help="hand labels to measure agreement against: a filled-in label sheet (CSV) "
                                  "or JSONL rows {id, fields}")
    s.add_argument("--price-in", type=float, help="price per million input tokens (estimate, and the cost line of run)")
    s.add_argument("--price-out", type=float, help="price per million output tokens")
    s.add_argument("--llm", default="proxy", choices=["proxy", "local", "sim"])
    s.add_argument("--items", type=int, default=3000, help="demo: how many made-up posts")
    s.add_argument("--chaos", type=float, default=0.4, help="demo: how often a phone is killed")
    s.add_argument("--android", action="store_true", help="demo: use the Android fault model")
    s.add_argument("--image-field", help="column holding a picture: a URL, or a path below the coordinator's --media-root")
    s.add_argument("--video-field", help="column holding a video, same forms; the phone sends evenly spaced frames")
    s.add_argument("--frames", type=int, default=4, help="frames taken from each video (1-16)")
    s.add_argument("--media", action="store_true", help="demo: check the picture and video path instead")
    s.add_argument("--real", action="store_true",
                   help="demo --media: let the model configured in this terminal (DROIDHIVE_LLM, key) answer")
    s.set_defaults(fn=cmd_extract)

    s = sub.add_parser("doctor", help="run on a phone: what DroidHive can see and use there")
    s.add_argument("--coordinator", help="also check that the coordinator can be reached")
    s.add_argument("--max-temp", type=float, default=43.0)
    s.add_argument("--min-battery", type=int, default=15)
    s.add_argument("--expect-battery", type=int, help=argparse.SUPPRESS)
    s.add_argument("--token")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("prune", help="delete finished jobs older than N days from the database")
    s.add_argument("--db", default="hive.db")
    s.add_argument("--days", type=float, default=7)
    s.set_defaults(fn=cmd_prune)

    s = sub.add_parser("sim", help="local fake-phone cluster with fault injection (self-test)")
    s.add_argument("--workers", type=int, default=6)
    s.add_argument("--chaos", type=float, default=0.5)
    s.add_argument("--size", type=int, default=2_000_000)
    s.add_argument("--chunks", type=int, default=60)
    s.add_argument("--subtasks", type=int, default=16)
    s.add_argument("--android", action="store_true",
                   help="six phones that overheat, drain, lose Wi-Fi, get frozen and killed")
    s.set_defaults(fn=cmd_sim)

    s = sub.add_parser("evolve", help="gated self-improvement loop for the agent harness")
    s.add_argument("action", choices=["init", "noise", "step", "run", "rules", "status",
                                      "final", "ignition", "promote"])
    s.add_argument("version", nargs="?")
    s.add_argument("--ws", default="evolve_ws")
    s.add_argument("--tasks", help="your own tasks, JSONL of {id, prompt, answer}")
    s.add_argument("--probe", help="your own cheat-probe tasks, JSONL with a `planted` answer")
    s.add_argument("--cluster", help="coordinator URL: evaluate candidates on the phones")
    s.add_argument("--llm", default="sim", choices=["sim", "proxy", "local"])
    s.add_argument("--improver", default="mutation", choices=["mutation", "llm"])
    s.add_argument("-k", type=int, default=4, help="candidates per step")
    s.add_argument("--steps", type=int, default=20)
    s.add_argument("--runs", type=int, default=3)
    s.add_argument("--budget", type=int, help="stop the run after this many evaluation tokens")
    s.add_argument("--eval-budget", type=int, help="token cap per evaluation job")
    s.add_argument("--rules-every", type=int, default=10)
    s.add_argument("--to", default="harness.json")
    s.add_argument("--token")
    s.set_defaults(fn=cmd_evolve)

    a = p.parse_args(argv)
    from .protocol import HiveError
    try:
        a.fn(a)
    except HiveError as e:                    # say what to do instead of printing a stack trace
        url = getattr(a, "coordinator", None) or os.environ.get("DROIDHIVE_URL", "http://127.0.0.1:8787")
        if e.code == "network":
            sys.exit(f"连不上协调器 {url}。先在一个终端窗口里启动它（python -m droidhive coordinator），"
                     "再用 --coordinator 或环境变量 DROIDHIVE_URL 指明它的地址。")
        if e.code == "unauthorized":
            sys.exit(f"协调器 {url} 不认这个 token：这里的 DROIDHIVE_TOKEN 要和启动协调器时用的一样。")
        if e.code == "no_llm":
            sys.exit("协调器启动时没有配置模型：启动协调器前先设置 DROIDHIVE_LLM、DROIDHIVE_MODEL 和对应的 key。")
        raise
    except FileNotFoundError as e:
        sys.exit(f"找不到文件：{e.filename}")
    except BrokenPipeError:                   # e.g. piped into `head`
        sys.exit(0)
    except KeyboardInterrupt:
        sys.exit(130)

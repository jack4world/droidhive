"""Real phones plugged into this computer, each one a worker in a real cluster.

    python bench/ui_phones.py            # every phone adb sees: fixed steps, no model
    python bench/ui_phones.py --model    # then one read-only goal decided by the model
                                         # configured in this terminal (DROIDHIVE_LLM, key)

Fixed steps, on all phones at the same time: open the system Settings app, open a harmless
entry, come back. With --model the goal is "find the Android version in Settings and report
it", and the answer is compared with what the phone says about itself. Both parts are
read-only: no typing, no switches, nothing outside the Settings app.
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from droidhive import ui
from droidhive.simcluster import SimCluster

SETTINGS = "com.android.settings"
GOAL = ("在系统设置里找到“关于手机”（也可能叫“我的设备”“关于本机”或 About phone），读出 Android 版本号。"
        "找到后用 done 结束，result 写成 {\"android_version\": \"读到的版本号\"}。只看不改，不要动任何开关。")


def describe(phone):
    get = lambda prop: phone.shell("getprop " + prop).strip()
    return {"brand": get("ro.product.brand"), "model": get("ro.product.model"), "android": get("ro.build.version.release"),
            "sdk": get("ro.build.version.sdk"), "locale": get("persist.sys.locale") or get("ro.product.locale")}


def pick_entry(phone):
    """Check this phone by hand first (no cluster, no model) and return a harmless Settings
    entry that works on it: one whose page belongs to Settings itself, whatever the phone's
    language or maker. -> (entry or None, why not)"""
    said, found = [], {}
    ok = ui.self_check(phone, SETTINGS, log=said.append, found=found)
    if ok:
        return found["entry"], None
    return None, "体检没有通过：\n" + "\n".join(said)


def show(name, out):
    for s in out.get("steps", []):
        print(f"    {s['n']:>2}. {s['note']}" + (f"  ← 模型写的是：{s['reply'][:160]!r}" if s.get("reply") else ""))
    print(f"    状态：{out['status']}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", action="store_true", help="also run one read-only goal with the configured model")
    a = p.parse_args()
    serials = ui.devices()
    if not serials:
        sys.exit("adb 看不到已授权的手机。插上 USB，打开“USB 调试”，并在手机上点“允许”。")
    llm = None
    if a.model:
        from droidhive.agent.llm import Sim, from_env
        llm = from_env()
        if llm is None or isinstance(llm, Sim):
            sys.exit("没有配置真实模型：先设置 DROIDHIVE_LLM、DROIDHIVE_MODEL 和对应的 key。")
    phones, entries = {}, {}
    for i, serial in enumerate(serials):
        phone = ui.Adb(serial)
        info, entry = {}, None
        try:
            info = describe(phone)                     # known even when the phone cannot be touched
            entry, why = pick_entry(phone)
        except (ui.UiError, ui.Refused) as e:
            why = str(e)
        name = f"phone{i:02d}"
        phones[name] = (serial, info)
        print(f"{name} = {serial}：{info.get('brand', '?')} {info.get('model', '?')}，Android {info.get('android', '?')}，语言 {info.get('locale', '?')}"
              + (f"；用“{entry}”这一项来试" if entry else f"；跳过：{why}"))
        if entry:
            entries[name] = entry
    if not entries:
        print("没有一台手机可以操作。")
        sys.exit(2)
    ok = True
    policy = {"quarantine_streak": 10 ** 6}
    with SimCluster(len(serials), llm=llm, slots=1, policy=policy,
                    worker_args={i: ["--allow-ui", "--adb-serial", s] for i, s in enumerate(serials)}) as c:
        caps = {w["name"]: w["info"]["caps"] for w in c.client.workers()}
        print(f"\n集群里的工人：{json.dumps(caps, ensure_ascii=False)}")
        print(f"\n固定步骤（{len(entries)} 台手机同时进行）：打开设置 → 点开一项 → 返回")
        jobs = {}
        t0 = time.time()
        for name, entry in entries.items():
            script = [{"action": "tap", "find": entry, "scroll": True, "tries": 6}, {"action": "wait", "seconds": 2},
                      {"action": "back"}, {"expect": entry, "tries": 8}]
            jobs[name] = c.client.ui("open Settings, open one entry, come back", [SETTINGS], start=SETTINGS, script=script,
                                     phone=name, read_only=True, max_steps=30)
        for name, jid in jobs.items():
            job = c.client.wait(jid, timeout=300)
            out = (job.get("outputs") or {}).get("ui") or {"status": job["state"], "steps": [], "result": job.get("errors")}
            steps = out.get("steps") or [{}]
            good = (out["status"] == "done" and entries[name].casefold() in str(out["result"]).casefold()
                    and steps[-1].get("app") == SETTINGS                       # it ended inside Settings
                    and not any(str(s.get("note", "")).startswith("没有执行") for s in steps))
            ok &= good
            print(f"  {name}（{phones[name][1].get('model', phones[name][0])}）：{'通过' if good else '失败'}")
            show(name, out)
            if not good:
                print(f"    结果：{str(out['result'])[:300]}")
        print(f"  用时 {time.time() - t0:.1f} 秒")
        if a.model:
            print("\n由模型决定每一步（只读）：在设置里找出 Android 版本")
            for name in entries:
                t0 = time.time()
                job = c.client.wait(c.client.ui(GOAL, [SETTINGS], start=SETTINGS, phone=name, read_only=True, max_steps=20,
                                                budget_tokens=150000, trace=True), timeout=600)
                out = (job.get("outputs") or {}).get("ui") or {"status": job["state"], "steps": [], "result": job.get("errors")}
                with open(f"phone-ui-trace-{name}.json", "w", encoding="utf-8") as f:   # what the model saw at every step
                    json.dump(out, f, ensure_ascii=False, indent=1)
                truth = phones[name][1].get("android", "")
                said = json.dumps(out["result"], ensure_ascii=False) if not isinstance(out["result"], str) else out["result"]
                right = out["status"] == "done" and bool(truth) and truth in str(said)
                ok &= right
                print(f"  {name}（{phones[name][1].get('model', phones[name][0])}）：模型报告 {said}；手机自己的系统属性是 Android {truth} → "
                      f"{'一致' if right else '不一致或没有完成'}")
                show(name, out)
                print(f"    {len(out.get('steps', []))} 步，{time.time() - t0:.0f} 秒，{job['tokens_in'] + job['tokens_out']:,} token")
    print("\nRESULT:", "the phones were operated through the cluster" if ok else "FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

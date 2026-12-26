"""A real model shops for a list on the phones plugged into this computer: for every item it
searches Taobao and Xianyu, picks a listing that fits, and puts it in the cart (on Xianyu, where
a listing has no cart button, it favourites it). It never orders, pays, or messages anyone:
those buttons are refused by the framework itself, whatever the model decides.

    python bench/shop_cart.py --list shop_list.json              # the items the list marks to try first
    python bench/shop_cart.py --list shop_list.json --items all  # everything; or ids: --items A1,B2

Needs: the two apps installed and signed in on at least one phone (by their owner, by hand); a
real model configured in this terminal (DROIDHIVE_LLM, DROIDHIVE_MODEL, the key); and, to type
Chinese, the ADBKeyboard input method, which this script installs from its GitHub repository
when it is missing, switches to for the run, and switches away from at the end.

The list is a file on its owner's computer (format: examples/shop_list.example.json). The
model only gets, per run, one item and one app.
"""
import argparse
import json
import os
import shutil
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from droidhive import ui
from droidhive.simcluster import SimCluster

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TAOBAO, XIANYU, KEYBOARD = "com.taobao.taobao", "com.taobao.idlefish", "com.android.adbkeyboard"
IME = KEYBOARD + "/.AdbIME"
APPS = {"淘宝": TAOBAO, "闲鱼": XIANYU}
KEYBOARD_API = "https://api.github.com/repos/senzhk/ADBKeyBoard/releases/latest"
KEYBOARD_FILE = "https://github.com/senzhk/ADBKeyBoard/raw/master/ADBKeyboard.apk"
# Nobody is to be messaged: these open a chat with the seller or with customer service.
DENY = ["我想要", "聊一聊", "联系卖家", "联系商家", "发消息", "发送", "客服", "留言", "咨询"]

def load_list(path):
    """The shopping list: a JSON file {"pilot": [ids to try first], "items": [{"id", "name", "query",
    "spec", "min", "max"}]} -- what it is, what to type into the search box, what a listing must
    say, and the price range of one piece in yuan. It stays on its owner's computer."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        items = [(str(i["id"]), str(i["name"]), str(i["query"]), str(i.get("spec", "")), float(i["min"]), float(i["max"]))
                 for i in data["items"]]
    except FileNotFoundError:
        sys.exit(f"找不到清单文件 {path}。照 examples/shop_list.example.json 的格式写一份，用 --list 指给它。")
    except (ValueError, KeyError, TypeError) as e:
        sys.exit(f"清单文件 {path} 读不懂（{e}）。格式见 examples/shop_list.example.json。")
    if len({i[0] for i in items}) != len(items) or any(lo >= hi for *_, lo, hi in items):
        sys.exit(f"清单文件 {path} 里有重复的编号，或者有的价格下限不小于上限。")
    return items, [str(x) for x in data.get("pilot", [])] or [i[0] for i in items[:2]]


GOAL = """在{app}里找一件符合下面要求的商品，{how}。

要找的东西：{name}
要求：{spec}
价格：单件 {lo:g} 到 {hi:g} 元之间。

做法：点首页顶部的搜索框，在输入框里输入“{query}”，再点“搜索”；在结果里找标题和价格都符合要求的一件，点进它的详情页核对。
{then}
规则：不要点“立即购买”，不要下单、结算、付款；不要点“我想要”，不要联系卖家或客服，不要发任何消息；弹出广告、升级提示、领券这类窗口就关掉或返回。出现登录、验证码、滑块验证时用 give_up 结束。
完成后用 done 结束，result 写成一个 JSON：{{"title": "商品标题", "price": "看到的价格", "seller": "店铺或卖家名（看不到就留空）", "action": "{verb}"}}。
搜索结果往下翻了三屏还没有符合要求的，用 give_up 结束，reason 里写看到的最接近的两三件（标题和价格）。"""
HOW = {"淘宝": ("把它加入购物车", "在详情页点“加入购物车”；如果弹出规格选择，选符合要求的规格，再点“确定”。看到“已加入购物车”一类的提示或购物车数量变了，就是成功。", "已加入购物车"),
       "闲鱼": ("有“加入购物车”就加入购物车，没有就点“收藏”", "在详情页：有“加入购物车”就点它；没有就点“收藏”（一般在页面底部或右上角）。看到“收藏成功”或按钮变成“已收藏”，就是成功。", "已加入购物车 或 已收藏")}
CHECK = {"淘宝": "打开淘宝的“购物车”页面（底部导航里），把里面所有商品的标题和价格读出来。只看不点别的东西。用 done 结束，result 写成 JSON：{\"items\": [{\"title\": \"…\", \"price\": \"…\"}]}。购物车是空的就写 {\"items\": []}。",
         "闲鱼": "打开闲鱼的“我的”页面，进入“我收藏的”（或“收藏”），把里面所有宝贝的标题和价格读出来；如果“我的”里还有“购物车”，也进去读一遍。只看不点别的东西。用 done 结束，result 写成 JSON：{\"items\": [{\"title\": \"…\", \"price\": \"…\", \"where\": \"收藏 或 购物车\"}]}。都是空的就写 {\"items\": []}。"}


def fetch_keyboard(cache):
    """The ADBKeyboard app, from its author's GitHub repository. -> (path, where it came from)"""
    os.makedirs(cache, exist_ok=True)
    url, name = KEYBOARD_FILE, "ADBKeyboard.apk"
    try:
        req = urllib.request.Request(KEYBOARD_API, headers={"Accept": "application/vnd.github+json", "User-Agent": "droidhive"})
        with urllib.request.urlopen(req, timeout=20) as r:
            asset = next((a for a in json.load(r).get("assets", []) if a["name"].endswith(".apk")), None)
        if asset:
            url, name = asset["browser_download_url"], asset["name"]
    except (OSError, ValueError, KeyError):
        pass                                           # no release to be had: the file kept in the repository itself
    dest = os.path.join(cache, name)
    if not os.path.exists(dest) or os.path.getsize(dest) < 10000:
        with urllib.request.urlopen(url, timeout=60) as r, open(dest + ".part", "wb") as f:
            shutil.copyfileobj(r, f)
        os.replace(dest + ".part", dest)
    return dest, url


class Keyboard:
    """Switches a phone to ADBKeyboard for typing Chinese, and back to what it had."""

    def __init__(self, phone, cache, log=print):
        self.phone, self.cache, self.log, self.before = phone, cache, log, None

    def __enter__(self):
        ph = self.phone
        if "package:" + KEYBOARD not in ph.shell("pm list packages " + KEYBOARD).split():
            path, url = fetch_keyboard(self.cache)
            self.log(f"  {ph.serial}：安装 ADBKeyboard 输入法（{os.path.getsize(path) / 1e6:.1f} MB，来源 {url}）。手机上弹出确认就点“继续安装”或“允许”")
            out = ph.run("install", path, timeout=180)
            if "Success" not in out:
                raise ui.UiError("ADBKeyboard 没有装上：" + out.strip()[-200:])
        self.before = ph.shell("settings get secure default_input_method").strip()
        ph.shell("ime enable " + IME)
        ph.shell("ime set " + IME)
        now = ph.shell("settings get secure default_input_method").strip()
        if KEYBOARD not in now:
            raise ui.UiError(f"输入法没有切换成功（现在是 {now}）")
        self.log(f"  {ph.serial}：输入法临时切到 ADBKeyboard（原来是 {self.before}），结束后切回")
        return self

    def __exit__(self, *exc):
        if self.before and KEYBOARD not in self.before:
            try:
                self.phone.shell("ime set " + self.before)
                self.phone.shell("ime disable " + IME)
                now = self.phone.shell("settings get secure default_input_method").strip()
                self.log(f"  {self.phone.serial}：输入法已切回 {now}")
            except ui.UiError as e:
                self.log(f"  {self.phone.serial}：输入法没有切回去（{e}）。请在手机的 设置 → 输入法 里手动改回 {self.before}")


def as_json(text):
    """The JSON object in the model's final answer, or None."""
    if isinstance(text, dict):
        return text
    dec, i = json.JSONDecoder(), str(text or "").find("{")
    while i != -1:
        try:
            return dec.raw_decode(str(text)[i:])[0]
        except ValueError:
            i = str(text).find("{", i + 1)
    return None


def main(argv=None, llm=None, packages=None):
    """llm and packages are for the tests: a stand-in model, and other apps under the two names."""
    APPS = dict(globals()["APPS"], **(packages or {}))
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--list", default="shop_list.json", help="the shopping list (see examples/shop_list.example.json)")
    p.add_argument("--items", default="pilot", help="pilot (default: the ids the list marks to try first), all, or ids such as A1,B2")
    p.add_argument("--apps", default="淘宝,闲鱼", help="which apps, e.g. 淘宝")
    p.add_argument("--max-steps", type=int, default=35)
    p.add_argument("--budget", type=int, default=250000, help="tokens one run may use")
    p.add_argument("--no-check", action="store_true", help="do not read the cart and the favourites back at the end")
    p.add_argument("--out", default="shop_cart_out")
    a = p.parse_args(argv)
    listed, pilot = load_list(a.list)
    groups = {"pilot": pilot, "all": [i[0] for i in listed]}
    wanted = groups.get(a.items) or [x.strip() for x in a.items.split(",") if x.strip()]
    items = [i for i in listed if i[0] in wanted]
    apps = [x.strip() for x in a.apps.split(",") if x.strip() in APPS]
    if not items or not apps:
        sys.exit("没有要找的东西：--items 写 pilot / all 或清单里的编号，--apps 写 淘宝,闲鱼")

    from droidhive.agent.llm import Sim, from_env
    llm = llm or from_env()
    if llm is None or isinstance(llm, Sim):
        sys.exit("没有配置真实模型：先设置 DROIDHIVE_LLM、DROIDHIVE_MODEL 和对应的 key。")
    serials = ui.devices()
    if not serials:
        sys.exit("adb 看不到已授权的手机。")
    phones, has = {}, {}
    for i, serial in enumerate(serials):
        ph = ui.Adb(serial)
        installed = set(ph.shell("pm list packages").split())
        name = f"phone{i:02d}"
        phones[name] = ph
        has[name] = [app for app in apps if "package:" + APPS[app] in installed]
        model = ph.shell("getprop ro.product.model").strip()
        print(f"{name} = {serial}（{model}）：装了 {'、'.join(has[name]) or '淘宝和闲鱼都没有装'}")
    missing = [app for app in apps if not any(app in v for v in has.values())]
    if missing:
        print(f"没有一台手机装了 {'、'.join(missing)}。请先在手机上装好并登录自己的账号，再运行。")
        sys.exit(2)
    used = [n for n in phones if has[n]]
    os.makedirs(a.out, exist_ok=True)
    cache = os.path.join(ROOT, ".phone-cache")

    keyboards, ok, rows = [], True, []
    try:
        for n in used:
            kb = Keyboard(phones[n], cache)
            kb.__enter__()
            keyboards.append(kb)
        index = {n: i for i, n in enumerate(phones)}
        policy = {"quarantine_streak": 10 ** 6}
        with SimCluster(len(phones), llm=llm, slots=1, policy=policy,
                        worker_args={index[n]: ["--allow-ui", "--adb-serial", phones[n].serial] for n in used}) as c:
            print(f"\n{len(items)} 件东西 × {len(apps)} 个应用，由模型决定每一步；每台手机一次只做一件")
            jobs, turn = [], 0
            for item in items:
                iid, name, query, spec, lo, hi = item
                for app in apps:
                    able = [n for n in used if app in has[n]]
                    phone = able[turn % len(able)]
                    turn += 1
                    how, then, verb = HOW[app]
                    goal = GOAL.format(app=app, how=how, name=name, spec=spec, lo=lo, hi=hi, query=query, then=then, verb=verb)
                    jid = c.client.ui(goal, [APPS[app]], start=APPS[app], phone=phone, max_steps=a.max_steps, gap=2.0,
                                      budget_tokens=a.budget, trace=True, deny=DENY, name=f"shop-{iid}-{app}")
                    jobs.append((iid, name, app, phone, jid))
            for iid, name, app, phone, jid in jobs:
                t0 = time.time()
                job = c.client.wait(jid, timeout=3600)
                out = (job.get("outputs") or {}).get("ui") or {"status": job["state"], "steps": [], "result": job.get("errors")}
                with open(os.path.join(a.out, f"{iid}-{app}.json"), "w", encoding="utf-8") as f:
                    json.dump(out, f, ensure_ascii=False, indent=1)
                got = as_json(out.get("result")) or {}
                done = out["status"] == "done" and bool(got.get("title"))
                ok &= done
                tokens = job["tokens_in"] + job["tokens_out"]
                rows.append((iid, app, phone, out["status"], got.get("action", ""), got.get("title", ""), got.get("price", ""),
                             len(out.get("steps", [])), tokens))
                print(f"\n[{iid} · {app} · {phone}] {name} → {out['status']}，{len(out.get('steps', []))} 步，{tokens:,} token")
                for s in out.get("steps", []):
                    print(f"    {s['n']:>2}. {s['note']}" + (f"  ← 模型写的是：{s['reply'][:120]!r}" if s.get("reply") else ""))
                print("    结果：" + (json.dumps(got, ensure_ascii=False) if got else str(out.get("result"))[:400]))
            if not a.no_check:
                print("\n== 回头核对：只读地打开购物车和收藏，把里面的东西读出来")
                for app in apps:
                    phone = next(n for n in used if app in has[n])
                    job = c.client.wait(c.client.ui(CHECK[app], [APPS[app]], start=APPS[app], phone=phone, max_steps=20, gap=2.0,
                                                    budget_tokens=a.budget, read_only=True, trace=True, deny=DENY,
                                                    name=f"shop-check-{app}"), timeout=1800)
                    out = (job.get("outputs") or {}).get("ui") or {"status": job["state"], "steps": [], "result": job.get("errors")}
                    with open(os.path.join(a.out, f"check-{app}.json"), "w", encoding="utf-8") as f:
                        json.dump(out, f, ensure_ascii=False, indent=1)
                    seen = (as_json(out.get("result")) or {}).get("items")
                    print(f"  {app}（{out['status']}，{len(out.get('steps', []))} 步，{job['tokens_in'] + job['tokens_out']:,} token）：")
                    for it in seen or []:
                        print(f"    - {str(it.get('title', ''))[:60]}  {it.get('price', '')}  {it.get('where', '')}")
                    if not seen:
                        print("    （没有读到任何东西）" if out["status"] == "done" else f"    没有读成：{str(out.get('result'))[:200]}")
    except ui.UiError as e:
        print(f"没有跑起来：{e}")
        ok = False
    finally:
        for kb in keyboards:
            kb.__exit__(None, None, None)

    print("\n== 汇总")
    print("  编号  应用  手机     状态          动作              价格      步数  token    标题")
    for iid, app, phone, status, action, title, price, steps, tokens in rows:
        print(f"  {iid}   {app}  {phone}  {status:<12}  {action[:10]:<10}  {str(price)[:10]:<10}  {steps:>3}  {tokens:>8,}  {title[:40]}")
    print(f"  合计 {sum(r[-1] for r in rows):,} token；每一步模型看到的界面和它的回答在 {a.out}/ 里")
    print("\nRESULT:", "every item was found and put aside" if ok and rows else "NOT ALL ITEMS WERE DONE")
    sys.exit(0 if ok and rows else 1)


if __name__ == "__main__":
    main()

"""Does asking about several texts in one model call cost quality? Measure it on labelled data.

    python bench/realtext/ab.py --coordinator http://127.0.0.1:8787
    python bench/realtext/ab.py --coordinator http://127.0.0.1:8787 --batch 16 --sample real_sample

Runs the same labelled reviews twice through your coordinator and model: one text per call
(into <sample>/../real_check, reused if it is already there, so it costs nothing a second
time) and --batch texts per call (into real_check_batch<N>). Prints tokens, time and the
agreement with the labels for both, then compares them row by row: a field counts as worse
only if the rows where batching lost outnumber the rows where it won by more than chance
would explain (two-sided sign test, p < 0.05).

Needs the sample from get_sample.py, a coordinator with a model, and one worker.
"""
import argparse, json, math, os, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from droidhive.client import Client
from droidhive.extract import iter_rows, load_gold, load_schema, run_stream
from droidhive.extract.report import wilson
from droidhive.protocol import HiveError


def sign_test(wins, losses):
    """Two-sided p-value for 'wins and losses are equally likely'."""
    n, k = wins + losses, min(wins, losses)
    if n == 0:
        return 1.0
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--coordinator", default=os.environ.get("DROIDHIVE_URL", "http://127.0.0.1:8787"))
    p.add_argument("--sample", default="real_sample", help="folder written by get_sample.py")
    p.add_argument("--schema", default=os.path.join(here, "review_schema.json"))
    p.add_argument("--batch", type=int, default=8)
    p.add_argument("--out", default=None, help="where the two result folders go (default: next to the sample)")
    a = p.parse_args()
    token = os.environ.get("DROIDHIVE_TOKEN")
    if not token:
        sys.exit("set DROIDHIVE_TOKEN (the same as the coordinator's)")
    texts, gold_path = os.path.join(a.sample, "reviews.jsonl"), os.path.join(a.sample, "gold.jsonl")
    if not os.path.exists(texts):
        sys.exit(f"没有找到 {texts}。先执行：python bench/realtext/get_sample.py")
    schema, base = load_schema(a.schema), a.out or os.path.dirname(os.path.abspath(a.sample))
    gold = load_gold(gold_path, schema)
    truth = {g["id"]: g["fields"] for g in gold}
    client, runs = Client(a.coordinator, token), {}
    for label, batch, folder in (("一次一条", 1, "real_check"), (f"一次 {a.batch} 条", a.batch, f"real_check_batch{a.batch}")):
        out = os.path.join(base, folder)
        print(f"{label} → {out}", file=sys.stderr)
        try:
            _, summary = run_stream(client, lambda: iter_rows(texts), schema, out, gold=gold, batch=batch)
        except HiveError as e:
            sys.exit(f"协调器 {a.coordinator} 出错：{e}")
        with open(os.path.join(out, "results.jsonl"), encoding="utf-8") as f:
            rows = {r["id"]: r for r in map(json.loads, f)}
        runs[label] = (summary, rows)
    (name_a, (sa, ra)), (name_b, (sb, rb)) = runs.items()
    fields = sorted({k for g in truth.values() for k in g})

    print(f"\n{'':<14}{name_a:>14}{name_b:>14}")
    for what, get in (("token 总数", lambda s: s["run"]["tokens"]), ("  输入", lambda s: s["run"]["tokens_in"]),
                      ("  输出", lambda s: s["run"]["tokens_out"]), ("每条平均", lambda s: s["run"]["tokens_per_text"]),
                      ("模型调用次数", lambda s: s["run"]["model_calls"]),
                      ("答案合规", lambda s: s["status"].get("ok", 0)), ("答案不合规", lambda s: s["status"].get("invalid", 0)),
                      ("没有结果", lambda s: s["status"].get("failed", 0)),
                      ("单独重问的条数", lambda s: s["run"].get("asked_again_alone", 0))):
        print(f"{what:<14}{get(sa):>14,}{get(sb):>14,}")
    if not sa["run"]["tokens_in"]:
        print("（“一次一条”那一栏是更早的版本跑出来的，没有分开记录输入和输出）")
    saving = 1 - sb["run"]["tokens"] / sa["run"]["tokens"] if sa["run"]["tokens"] else 0.0
    print(f"\ntoken 节省：{saving:.1%}")

    worse = []
    print(f"\n与标签一致（{len(truth)} 条有标签）：")
    for f in fields:
        ids = [i for i in truth if f in truth[i] and i in ra and i in rb]
        right_a = {i for i in ids if ra[i].get(f) == truth[i][f]}
        right_b = {i for i in ids if rb[i].get(f) == truth[i][f]}
        lost, won = len(right_a - right_b), len(right_b - right_a)
        pval = sign_test(won, lost)
        same = sum(ra[i].get(f) == rb[i].get(f) for i in ids)
        la, ha = wilson(len(right_a), len(ids))
        lb, hb = wilson(len(right_b), len(ids))
        verdict = "差别在偶然范围内" if pval >= 0.05 else ("批量明显更差" if lost > won else "批量明显更好")
        if pval < 0.05 and lost > won:
            worse.append(f)
        print(f"  {f}: {name_a} {len(right_a) / len(ids):.1%}（{la:.1%}–{ha:.1%}），{name_b} {len(right_b) / len(ids):.1%}（{lb:.1%}–{hb:.1%}）")
        print(f"      逐条对比：批量答对而单条答错 {won} 条，反过来 {lost} 条，p = {pval:.2f} → {verdict}；两种方式答案相同的占 {same / len(ids):.1%}")
    failed = sb["status"].get("failed", 0) > sa["status"].get("failed", 0)
    print()
    if worse or failed:
        print("结论：先不要用批量。" + (f"这些字段明显变差：{'、'.join(worse)}。" if worse else "") + ("批量方式有更多行没有结果。" if failed else ""))
    elif saving < 0.2:
        print(f"结论：质量没有明显变化，但只省了 {saving:.0%} 的 token，不值得多一层复杂度。")
    else:
        print(f"结论：在这份样本上，一次 {a.batch} 条省了 {saving:.0%} 的 token，质量没有可以分辨的下降。"
              f"样本只有 {len(truth)} 条，小的差别是看不出来的；换到你自己的数据上请再量一次。")
    sys.exit(1 if worse or failed else 0)


if __name__ == "__main__":
    main()

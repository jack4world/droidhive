"""End-to-end self-check on made-up data: generate posts with planted patterns,
analyse them on a simulated phone cluster that keeps losing phones, and verify
that every row is accounted for and that the report finds what was planted."""
import time

from .run import run_extraction
from .schema import MEDIA_SCHEMA
from .synth import PLANTED, generate


def flagged(summary, field, metric):
    """Categories the report marks as clearly higher than the rest."""
    f = next(x for x in summary["fields"] if x["name"] == field)
    return sorted(c["value"] for c in f["categories"] if c["metrics"][metric]["notable"] == 1)


def check(rows, results, summary):
    """-> list of (name, passed, detail)"""
    st = summary["status"]
    empty = sum(not str(r["text"]).strip() for r in rows)
    acc = summary["accuracy"] or {"fields": {}, "all_fields": None}
    return [
        ("每一行输入恰好有一行结果", [r["id"] for r in results] == [r["id"] for r in rows], f"{len(results)} / {len(rows)}"),
        ("状态合计等于总行数", sum(st.values()) == len(rows), str(st)),
        ("空文本被跳过而不是送去分析", st.get("skipped", 0) == empty, f"{st.get('skipped', 0)} / {empty}"),
        ("没有失败的行", st.get("failed", 0) == 0, str(st.get("failed", 0))),
        ("重复文本只分析一次", summary["run"]["analysed_texts"] == summary["run"]["unique_texts"],
         f"{summary['run']['analysed_texts']} 次分析，{summary['run']['duplicates']} 条重复"),
        ("分类字段与标注一致率不低于 95%", all(v >= 0.95 for k, v in acc["fields"].items() if k != "keywords"),
         str(acc["fields"])),
        ("报告标出了埋进去的规律：点赞明显更高的主题", PLANTED["top_topic"] in flagged(summary, "topic", "likes"),
         "、".join(flagged(summary, "topic", "likes")) or "无"),
        ("报告标出了埋进去的规律：点赞明显更高的开头方式", PLANTED["top_hook"] in flagged(summary, "hook", "likes"),
         "、".join(flagged(summary, "hook", "likes")) or "无"),
        ("报告标出了埋进去的规律：转发明显更多的主题", PLANTED["most_shared_topic"] in flagged(summary, "topic", "shares"),
         "、".join(flagged(summary, "topic", "shares")) or "无"),
        ("报告标出了埋进去的规律：评论明显更多的情绪",
         flagged(summary, "sentiment", "comments") == [PLANTED["most_commented_sentiment"]],
         "、".join(flagged(summary, "sentiment", "comments")) or "无"),
        ("没埋规律的地方没有被标出来（情绪、号召与点赞无关）",
         flagged(summary, "sentiment", "likes") == [] and flagged(summary, "has_cta", "likes") == [],
         "、".join(flagged(summary, "sentiment", "likes") + flagged(summary, "has_cta", "likes")) or "无"),
    ]


def demo(n=3000, out_dir="extract_demo", android=False, workers=6, chaos=0.4, seed=20261225, log=print):
    from ..simcluster import SimCluster
    rows, gold = generate(n, seed)
    if android:
        from ..androidsim import AndroidSimCluster
        cluster = AndroidSimCluster(slots=4, sim_latency=0.05)
    else:
        cluster = SimCluster(workers, chaos, slots=4, sim_latency=0.05, chaos_interval=0.3)
    t0 = time.time()
    with cluster as c:
        log(f"{n} 条合成内容 → {c.n} 台模拟手机（" + ("安卓故障模型" if android else f"随机杀进程 chaos={chaos}") + "）")
        results, summary = run_extraction(
            c.client, rows, MEDIA_SCHEMA, out_dir, llm="sim", gold=gold, seed=seed,
            metrics=["likes", "comments", "shares"], time_field="published_at", timeout=3600)
        events = c.hive.stats()["events"]
        log(f"用时 {time.time() - t0:.1f} 秒；杀工人 {c.kills} 次，租约丢失重发 {events.get('lease_lost', 0)} 次，"
            f"最终失败的任务 {events.get('task_failed', 0)} 个")
    ok = True
    for name, passed, detail in check(rows, results, summary):
        ok &= bool(passed)
        log(f"  [{'通过' if passed else '失败'}] {name}：{detail}")
    log(f"结果写在 {out_dir}/ ：results.csv、results.jsonl、summary.json、report.html")
    return ok, summary

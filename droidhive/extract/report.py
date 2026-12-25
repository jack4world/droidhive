"""Turn result rows into numbers (aggregate) and the numbers into a page (render_html).

The numbers are descriptive: counts, shares, medians, each with its sample
size. Categories with few rows are marked and never ranked as 'best'. The page
is a single self-contained HTML file with no scripts, safe to open anywhere:
every piece of user text in it is escaped.
"""
import html
import re
import statistics
from collections import Counter
from datetime import datetime

MIN_N = 30
Z_MIN, LIFT_MIN = 3.0, 1.15     # what it takes for a difference to be called a difference
UNKNOWN = "（未判断）"
_HOUR = re.compile(r"[T ](\d{1,2}):\d{2}")


def _num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return None


def _stat(values):
    return {"n": len(values), "median": round(statistics.median(values), 2) if values else None,
            "mean": round(statistics.fmean(values), 2) if values else None}


def rank_z(a, b):
    """Do values in `a` tend to be larger than in `b`? Mann-Whitney U as a z-score
    (rank based, so a few viral posts cannot fake a difference). About 0 means no
    visible difference; beyond +-3 is very unlikely to be luck."""
    na, nb = len(a), len(b)
    if na < 2 or nb < 2:
        return 0.0
    both = sorted([(v, 0) for v in a] + [(v, 1) for v in b])
    ra, i, n = 0.0, 0, na + nb
    while i < n:
        j, in_a = i, 0
        while j < n and both[j][0] == both[i][0]:
            in_a += both[j][1] == 0
            j += 1
        ra += in_a * (i + j + 1) / 2.0          # tied values share the average rank
        i = j
    sd = (na * nb * (n + 1) / 12.0) ** 0.5
    return round((ra - na * (na + 1) / 2.0 - na * nb / 2.0) / sd, 2) if sd else 0.0


def z_threshold(tests, alpha=0.05):
    """A report makes dozens of comparisons, and each extra one is another chance
    for luck to look like a result. The bar rises with the number of comparisons
    (Bonferroni), and never drops below Z_MIN."""
    if tests <= 0:
        return Z_MIN
    return round(max(Z_MIN, statistics.NormalDist().inv_cdf(1 - alpha / (2 * tests))), 2)


def _notable(st, z_min):
    """+1 clearly higher than the rest, -1 clearly lower, 0 not distinguishable."""
    if st.get("lift") is None:
        return 0
    if st["z"] >= z_min and st["lift"] >= LIFT_MIN:
        return 1
    if st["z"] <= -z_min and st["lift"] <= 1 / LIFT_MIN:
        return -1
    return 0


def _hour(v):
    try:
        return datetime.fromisoformat(str(v).strip().replace("Z", "+00:00")).hour
    except ValueError:
        m = _HOUR.search(str(v))
        return int(m.group(1)) if m and 0 <= int(m.group(1)) <= 23 else None


def _label(v):
    return UNKNOWN if v is None else ("是" if v is True else "否" if v is False else str(v))


def detect_metrics(rows, exclude):
    """Columns that are numbers in (almost) every row: likes, shares, plays ..."""
    out = []
    for col in (rows[0] if rows else {}):
        if col in exclude:
            continue
        vals = [_num(r.get(col)) for r in rows]
        if rows and sum(v is not None for v in vals) >= 0.9 * len(rows):
            out.append(col)
    return out[:4]


def aggregate(results, schema, metrics=None, time_field=None, text_field="text", id_field="id",
              gold=None, run=None, min_n=MIN_N):
    names = [f["name"] for f in schema["fields"]]
    ok = [r for r in results if r["status"] == "ok"]
    exclude = set(names) | {id_field, text_field, time_field, "status", "duplicate_of", "problems"}
    metrics = list(metrics) if metrics is not None else detect_metrics(ok, exclude)
    primary = metrics[0] if metrics else None
    overall = {m: _stat([x for x in (_num(r.get(m)) for r in ok) if x is not None]) for m in metrics}

    values = {m: {id(r): _num(r.get(m)) for r in ok} for m in metrics}
    tested = []                          # every comparison this report makes

    def by_category(group, test=True, only=None):   # {label: rows} -> list of category records
        out = []
        for value, rs in group.items():
            rec = {"value": value, "n": len(rs), "share": round(len(rs) / len(ok), 4) if ok else 0,
                   "small": len(rs) < min_n, "metrics": {}}
            mine = {id(r) for r in rs}
            for m in metrics:
                inside = [v for k, v in values[m].items() if k in mine and v is not None]
                st = _stat(inside)
                base = overall[m]["median"]
                st["lift"] = round(st["median"] / base, 2) if st["median"] is not None and base else None
                st["z"] = 0.0
                st["notable"] = 0
                if test and not rec["small"] and (only is None or m == only):
                    st["z"] = rank_z(inside, [v for k, v in values[m].items() if k not in mine and v is not None])
                    tested.append(st)
                rec["metrics"][m] = st
            out.append(rec)
        return sorted(out, key=lambda c: (-c["n"], c["value"]))

    fields, lists = [], []
    for f in schema["fields"]:
        if f["type"] in ("enum", "bool"):
            group = {}
            for r in ok:
                group.setdefault(_label(r.get(f["name"])), []).append(r)
            fields.append({"name": f["name"], "description": f.get("description", f["name"]),
                           "categories": by_category(group)})
        elif f["type"] == "list":
            c = Counter(x for r in ok for x in (r.get(f["name"]) or []))
            lists.append({"name": f["name"], "description": f.get("description", f["name"]),
                          "top": [{"value": v, "n": n, "share": round(n / len(ok), 4) if ok else 0}
                                  for v, n in c.most_common(20)]})

    cross = crosstab = None
    enums = [f for f in schema["fields"] if f["type"] == "enum"]
    if len(enums) >= 2:                  # how one field splits across another, in counts
        a, b = schema.get("cross") or (enums[0]["name"], enums[1]["name"])
        columns = [o for o in next(f for f in enums if f["name"] == b)["options"]]
        if any(r.get(b) is None for r in ok):
            columns.append(UNKNOWN)
        tally = {}
        for r in ok:
            tally.setdefault(_label(r.get(a)), Counter())[_label(r.get(b))] += 1
        crosstab = {"a": a, "b": b, "columns": columns, "rows": [
            {"value": v, "n": sum(c.values()), "small": sum(c.values()) < min_n,
             "counts": {col: c.get(col, 0) for col in columns}}
            for v, c in sorted(tally.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))]}
    if len(enums) >= 2 and primary:
        a, b = schema.get("cross") or (enums[0]["name"], enums[1]["name"])
        group = {}
        for r in ok:
            if r.get(a) is not None and r.get(b) is not None:
                group.setdefault(f"{r[a]} × {r[b]}", []).append(r)
        combos = [c for c in by_category(group, test=False)
                  if not c["small"] and c["metrics"][primary]["median"] is not None]
        combos.sort(key=lambda c: -c["metrics"][primary]["median"])
        cross = {"a": a, "b": b, "metric": primary, "top": combos[:5],
                 "bottom": combos[-5:][::-1] if len(combos) > 5 else []}

    hours = None
    if time_field and primary:
        group = {}
        for r in ok:
            h = _hour(r.get(time_field))
            if h is not None:
                group.setdefault(h, []).append(r)
        if group:
            hours = []
            cats = {c["value"]: c for c in by_category(dict(group), only=primary)}
            for h in range(24):
                c = cats.get(h)
                st = c["metrics"][primary] if c else {"n": 0, "median": None, "notable": 0}
                hours.append({"hour": h, "n": st["n"], "median": st["median"], "small": st["n"] < min_n,
                              "stat": st})

    examples = []
    if fields and primary:
        f0 = fields[0]["name"]
        for c in fields[0]["categories"][:3]:
            rs = sorted((r for r in ok if _label(r.get(f0)) == c["value"] and _num(r.get(primary)) is not None),
                        key=lambda r: -_num(r.get(primary)))[:2]
            examples.append({"value": c["value"], "rows": [
                {"id": str(r[id_field]), "text": str(r.get(text_field, ""))[:90], "metric": _num(r.get(primary))}
                for r in rs]})

    accuracy = None
    if gold:
        truth = {str(g["id"]): g["fields"] for g in gold}
        per, both, all_ok = {n: [0, 0] for n in names}, 0, 0
        for r in ok:
            t = truth.get(str(r[id_field]))
            if t is None:
                continue
            both += 1
            hit = True
            for n in names:
                if n not in t:
                    continue
                a, b = r.get(n), t[n]
                same = set(a or []) == set(b or []) if isinstance(b, list) else a == b
                per[n][0] += same
                per[n][1] += 1
                hit &= same
            all_ok += hit
        accuracy = {"compared": both, "all_fields": round(all_ok / both, 4) if both else None,
                    "fields": {n: round(c / t, 4) for n, (c, t) in per.items() if t}}

    z_min = z_threshold(len(tested))
    for st in tested:
        st["notable"] = _notable(st, z_min)
    for h in hours or []:
        h["notable"] = h.pop("stat")["notable"]

    status = Counter(r["status"] for r in results)
    problems = Counter(p.split(":")[0] + ": " + ("不在可选值里" if "可选值" in p else p.split(": ", 1)[-1])
                       for r in results if r.get("problems") for p in r["problems"].split("；"))
    summary = {
        "title": schema.get("name", "extract"), "rows": len(results), "status": dict(status),
        "valid_rate": round(len(ok) / max(1, status["ok"] + status["invalid"]), 4),
        "metrics": metrics, "primary": primary, "overall": overall, "fields": fields, "lists": lists,
        "cross": cross, "crosstab": crosstab, "hours": hours, "examples": examples, "accuracy": accuracy,
        "problems": [{"what": k, "n": v} for k, v in problems.most_common(6)],
        "run": run or {}, "min_n": min_n, "comparisons": len(tested), "z_min": z_min}
    summary["findings"] = findings(summary)
    return summary


def findings(s):
    """Plain sentences read off the numbers. A category is only named when it is
    large enough and clearly different from the rest; when nothing stands out,
    that is said too, because 'no difference' is also a finding."""
    out = []
    if not s["primary"] or not s["fields"]:
        return out
    P = s["primary"]

    def standouts(f, m, sign):
        cs = [c for c in f["categories"] if c["value"] != UNKNOWN and c["metrics"][m]["notable"] == sign]
        return sorted(cs, key=lambda c: -sign * c["metrics"][m]["median"])

    for f in s["fields"]:
        hi, lo = standouts(f, P, 1), standouts(f, P, -1)
        if not hi and not lo:
            out.append(f"按「{f['description']}」分，各类别的 {P} 没有明显差别。")
            continue
        parts = []
        if hi:
            st = hi[0]["metrics"][P]
            parts.append(f"「{hi[0]['value']}」的 {P} 明显更高：中位数 {st['median']:g}，"
                         f"是整体的 {st['lift']:g} 倍（{hi[0]['n']} 条）")
        if lo:
            st = lo[0]["metrics"][P]
            parts.append(f"「{lo[0]['value']}」明显更低：中位数 {st['median']:g}（{lo[0]['n']} 条）")
        out.append(f"按「{f['description']}」分，" + "；".join(parts) + "。")
    for m in s["metrics"][1:]:
        best = None
        for f in s["fields"]:
            for c in standouts(f, m, 1)[:1]:
                if best is None or c["metrics"][m]["lift"] > best[1]["metrics"][m]["lift"]:
                    best = (f, c)
        if best:
            f, c = best
            out.append(f"{m} 上最突出的是「{f['description']}」里的「{c['value']}」："
                       f"中位数是整体的 {c['metrics'][m]['lift']:g} 倍（{c['n']} 条）。")
    if s.get("hours"):
        hs = sorted((h for h in s["hours"] if h["notable"] == 1), key=lambda h: -h["median"])[:3]
        if hs:
            out.append("发布时间上，" + "、".join(f"{h['hour']} 点" for h in sorted(hs, key=lambda h: h["hour"]))
                       + f" 发布的内容 {P} 明显更高。")
        else:
            out.append(f"不同发布时间的 {P} 没有明显差别。")
    out.append(f"“明显”指：该类别不少于 {s['min_n']} 条，中位数与整体相差 15% 以上，且秩和检验 "
               f"|z| ≥ {s['z_min']:g}（门槛已按本报告的 {s['comparisons']} 次比较校正）。这些是相关性，不是因果。")
    return out


# ------------------------------------------------------------------ the page
CSS = """
:root{color-scheme:light;--surface:#ffffff;--panel:#f6f6f6;--text:#191919;--muted:#666666;--rule:#e3e3e3;--bar:#257de0}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--surface:#191919;--panel:#232323;--text:#efefef;--muted:#9c9c9c;--rule:#333333;--bar:#338ced}}
*{box-sizing:border-box}body{margin:0;background:var(--surface);color:var(--text);font:15px/1.55 system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
main{max-width:780px;margin:0 auto;padding:20px 16px 48px}h1{font-size:22px;margin:0 0 2px}h2{font-size:17px;margin:34px 0 10px}
.sub,.muted{color:var(--muted)}.sub{margin:0 0 18px;font-size:13px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px}
.tile{background:var(--panel);border-radius:10px;padding:12px 14px}.tile b{display:block;font-size:22px;font-weight:600}.tile span{color:var(--muted);font-size:12.5px}
ul.find{padding-left:20px;margin:0}ul.find li{margin:0 0 8px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}
th{font-weight:500;color:var(--muted);text-align:right;padding:5px 8px;white-space:nowrap;border-bottom:1px solid var(--rule)}
th:first-child,td:first-child{text-align:left}td{padding:6px 8px;text-align:right;white-space:nowrap;border-bottom:1px solid var(--rule);font-variant-numeric:tabular-nums}
td.name{white-space:normal;min-width:76px}td.barcell{width:26%;min-width:56px;text-align:left}
td b{font-weight:650}
.bar{display:block;height:12px;min-width:2px;background:var(--bar);border-radius:0 4px 4px 0}
.tag{font-size:11.5px;color:var(--muted);border:1px solid var(--rule);border-radius:4px;padding:0 4px;margin-left:4px;white-space:nowrap}
.hours{display:flex;align-items:flex-end;gap:2px;height:130px;border-bottom:1px solid var(--rule)}
.hours div{flex:1;background:var(--bar);border-radius:4px 4px 0 0;min-height:1px}.hours div.small{opacity:.35}
.hx{display:flex;justify-content:space-between;color:var(--muted);font-size:12px;margin-top:3px}
blockquote{margin:6px 0;padding:6px 10px;border-left:3px solid var(--rule);font-size:13.5px;overflow-wrap:anywhere}
footer{margin-top:36px;color:var(--muted);font-size:12.5px}
"""


def _e(x):
    return html.escape(str(x), quote=True)


def _n(x):
    if x is None:
        return "—"
    return f"{x:,.0f}" if abs(x) >= 100 or float(x).is_integer() else f"{x:,.1f}"


def _pct(x):
    return f"{100 * x:.1f}%"


def render_html(s):
    run, st, P = s["run"], s["status"], []
    add = P.append
    add(f"<!doctype html><html lang=zh><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{_e(s['title'])} 内容分析报告</title><style>{CSS}</style><main>")
    add(f"<h1>内容分析报告</h1><p class=sub>{_e(s['title'])} · 共 {s['rows']:,} 行"
        + (f" · 抽样 {run['sample']:,} 条" if run.get("sample") else "")
        + (" · 模拟模型，数字仅用于验证流程" if run.get("llm") == "sim" else "") + "</p>")
    tiles = [("已分析", f"{st.get('ok', 0) + st.get('invalid', 0):,}"), ("答案合规率", _pct(s["valid_rate"])),
             ("重复文本（未重复计费）", f"{run.get('duplicates', 0):,}"), ("模型调用", f"{run.get('model_calls', 0):,}"),
             ("token 总量", f"{run.get('tokens', 0):,}")]
    if run.get("projected_tokens_full_run"):
        tiles.append(("全量预计 token", f"{run['projected_tokens_full_run']:,}"))
    add("<div class=tiles>" + "".join(f"<div class=tile><b>{_e(v)}</b><span>{_e(k)}</span></div>" for k, v in tiles) + "</div>")
    if not run.get("complete", True):
        why = "预算用尽" if run.get("stopped") == "budget" else "有批次反复出错"
        add(f"<p><b>这次运行没有跑完</b>（{why}）：{st.get('failed', 0):,} 行没有结果，"
            "下面的统计只覆盖已完成的部分。</p>")

    if s["findings"]:
        add("<h2>主要发现</h2><ul class=find>" + "".join(f"<li>{_e(x)}</li>" for x in s["findings"]) + "</ul>")

    for f in s["fields"]:
        top = max((c["share"] for c in f["categories"]), default=0) or 1
        add(f"<h2>{_e(f['description'])}</h2><div class=scroll><table><tr><th>类别<th style='text-align:left'>占比<th>条数"
            + "".join(f"<th>{_e(m)} 中位数" for m in s["metrics"]) + "</tr>")
        for c in f["categories"]:
            tip = f"{c['value']}：{c['n']:,} 条，占 {_pct(c['share'])}"
            add(f"<tr title='{_e(tip)}'><td class=name>{_e(c['value'])}"
                + ("<span class=tag>样本少</span>" if c["small"] else "")
                + f"<td class=barcell><span class=bar style='width:{100 * c['share'] / top:.1f}%'></span>"
                + f"<td>{c['n']:,} <span class=muted>{_pct(c['share'])}</span>"
                + "".join("<td>" + ("<b>" if c['metrics'][m]['notable'] else "") + _n(c['metrics'][m]['median'])
                          + (f" <span class=muted>×{c['metrics'][m]['lift']:g}</span>" if c['metrics'][m]['lift'] else "")
                          + ("</b>" if c['metrics'][m]['notable'] else "")
                          for m in s["metrics"]) + "</tr>")
        add("</table></div>")
        if s["metrics"]:
            add("<p class=muted>加粗：与其余内容相比差别明显。×后面是相对整体中位数的倍数。</p>")

    if s["cross"] and s["cross"]["top"]:
        x = s["cross"]
        add(f"<h2>组合表现（{_e(x['a'])} × {_e(x['b'])}，按 {_e(x['metric'])} 中位数）</h2><div class=scroll><table>"
            f"<tr><th>组合<th>条数<th>中位数<th>相对整体</tr>")
        for label, rows in (("最高", x["top"]), ("最低", x["bottom"])):
            for c in rows:
                m = c["metrics"][x["metric"]]
                add(f"<tr><td class=name>{_e(c['value'])} <span class=tag>{label}</span><td>{c['n']:,}"
                    f"<td>{_n(m['median'])}<td>×{m['lift']:g}</tr>")
        add(f"</table></div><p class=muted>只列出不少于 {s['min_n']} 条的组合。</p>")

    if s.get("crosstab") and s["crosstab"]["rows"]:
        x = s["crosstab"]
        add(f"<h2>交叉分布（{_e(x['a'])} × {_e(x['b'])}）</h2><div class=scroll><table><tr><th>{_e(x['a'])}<th>条数"
            + "".join(f"<th>{_e(c)}" for c in x["columns"]) + "</tr>")
        for r in x["rows"]:
            add(f"<tr><td class=name>{_e(r['value'])}" + ("<span class=tag>样本少</span>" if r["small"] else "")
                + f"<td>{r['n']:,}" + "".join(
                    f"<td>{r['counts'][c]:,} <span class=muted>{_pct(r['counts'][c] / r['n'])}</span>"
                    for c in x["columns"]) + "</tr>")
        add("</table></div><p class=muted>百分比是每一行内部的占比。</p>")

    if s["hours"]:
        top = max((h["median"] or 0 for h in s["hours"]), default=0) or 1
        add(f"<h2>发布时间（各小时的 {_e(s['primary'])} 中位数）</h2><div class=hours>")
        for h in s["hours"]:
            tip = f"{h['hour']} 点：中位数 {_n(h['median'])}，{h['n']:,} 条" + ("（样本少）" if h["small"] else "")
            add(f"<div class='{'small' if h['small'] else ''}' title='{_e(tip)}' "
                f"style='height:{100 * (h['median'] or 0) / top:.1f}%'></div>")
        add("</div><div class=hx><span>0 点</span><span>6</span><span>12</span><span>18</span><span>23 点</span></div>"
            "<div class=scroll><table><tr><th>小时" + "".join(f"<th>{h['hour']}" for h in s["hours"])
            + "</tr><tr><td>中位数" + "".join(f"<td>{_n(h['median'])}" for h in s["hours"])
            + "</tr><tr><td>条数" + "".join(f"<td>{h['n']:,}" for h in s["hours"]) + "</tr></table></div>"
            "<p class=muted>颜色浅的柱子样本少。</p>")

    for l in s["lists"]:
        if not l["top"]:
            continue
        top = l["top"][0]["n"] or 1
        add(f"<h2>{_e(l['description'])}（前 {len(l['top'])}）</h2><div class=scroll><table><tr><th>词<th style='text-align:left'>出现<th>条数</tr>")
        for t in l["top"]:
            add(f"<tr title='{_e(t['value'])}：{t['n']:,} 条'><td class=name>{_e(t['value'])}"
                f"<td class=barcell><span class=bar style='width:{100 * t['n'] / top:.1f}%'></span>"
                f"<td>{t['n']:,} <span class=muted>{_pct(t['share'])}</span></tr>")
        add("</table></div>")

    if s["examples"]:
        add(f"<h2>代表内容（各类别里 {_e(s['primary'])} 最高的）</h2>")
        for ex in s["examples"]:
            add(f"<p><b>{_e(ex['value'])}</b></p>" + "".join(
                f"<blockquote>{_e(r['text'])}<br><span class=muted>{_e(r['id'])} · {_e(s['primary'])} {_n(r['metric'])}</span></blockquote>"
                for r in ex["rows"]))

    add("<h2>数据质量</h2><div class=scroll><table><tr><th>状态<th>行数<th>说明</tr>")
    for key, what in (("ok", "已分析，答案符合字段要求"), ("invalid", "已分析，但修正一次后答案仍不合规，未计入统计"),
                      ("failed", "所在批次没有完成，没有结果"), ("skipped", "文本为空，未分析"),
                      ("unsampled", "抽样运行中未被抽到")):
        if st.get(key):
            add(f"<tr><td>{key}<td>{st[key]:,}<td style='text-align:left;white-space:normal'>{what}</tr>")
    add("</table></div>")
    if s["problems"]:
        add("<p class=muted>模型答案里最常见的问题：" + "；".join(f"{_e(p['what'])}（{p['n']} 次）" for p in s["problems"]) + "</p>")
    if s["accuracy"]:
        a = s["accuracy"]
        add(f"<h2>与人工标注对比（{a['compared']:,} 条）</h2><div class=scroll><table><tr><th>字段<th>一致率</tr>"
            + "".join(f"<tr><td>{_e(k)}<td>{_pct(v)}</tr>" for k, v in a["fields"].items())
            + f"<tr><td>所有字段都一致<td>{_pct(a['all_fields'])}</tr></table></div>")
    add(f"<footer>由 DroidHive 生成 · 任务 {_e(run.get('job_id') or '—')} · 每批 {run.get('chunk', '—')} 条 · "
        f"每条文本平均 {_n(run.get('tokens_per_text'))} token</footer></main></html>")
    return "".join(P)

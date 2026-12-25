"""Draw a stratified blind sample from the public online_shopping_10_cats review set.
Writes texts without labels (blind.jsonl) and labels separately (gold.jsonl)."""
import csv, json, random, sys
src, out = sys.argv[1], sys.argv[2]
rows = list(csv.DictReader(open(src, encoding="utf-8-sig")))
print("columns:", list(rows[0]), "rows:", len(rows), file=sys.stderr)
cats = sorted({r["cat"] for r in rows})
print("categories:", cats, "labels:", sorted({r["label"] for r in rows}), file=sys.stderr)
rng = random.Random(20261225)
pick = []
for c in cats:
    for lab in ("0", "1"):
        pool = [r for r in rows if r["cat"] == c and r["label"] == lab and 15 <= len(r["review"]) <= 160]
        pick += rng.sample(pool, 6)
rng.shuffle(pick)
with open(out + "/blind.jsonl", "w", encoding="utf-8") as b, open(out + "/gold.jsonl", "w", encoding="utf-8") as g:
    for i, r in enumerate(pick):
        rid = f"r{i:03d}"
        b.write(json.dumps({"id": rid, "text": r["review"]}, ensure_ascii=False) + "\n")
        g.write(json.dumps({"id": rid, "fields": {"category": r["cat"], "sentiment": "正面" if r["label"] == "1" else "负面"}}, ensure_ascii=False) + "\n")
print("sampled", len(pick), file=sys.stderr)

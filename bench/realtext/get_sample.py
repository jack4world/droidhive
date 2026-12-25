"""Fetch real, labelled Chinese reviews from a public corpus and draw a sample to test a model on.

    python bench/realtext/get_sample.py
    python bench/realtext/get_sample.py --n 400 --out real_sample --seed 2

For when you have a model key but no data of your own yet. The reviews are the public
online_shopping_10_cats set in SophonPlus/ChineseNlpCorpus on GitHub: about 62,000 product
reviews, each labelled with one of ten product categories and as positive or negative.
They are downloaded to your machine; they are not part of this repository.

Writes  <out>/reviews.jsonl   the texts, without labels: what the model gets to see
        <out>/gold.jsonl      the corpus's own labels, to compare the answers against
"""
import argparse, csv, json, os, random, subprocess, sys, zipfile

REPO = "https://github.com/SophonPlus/ChineseNlpCorpus"
FOLDER = "datasets/online_shopping_10_cats"
NAME = "online_shopping_10_cats"


def fetch(cache):
    """The corpus file on this machine, downloading it the first time. Only that one
    folder of the corpus repository is fetched (about 4 MB)."""
    path = os.path.join(cache, NAME + ".csv")
    if os.path.exists(path):
        return path
    os.makedirs(cache, exist_ok=True)
    repo = os.path.join(cache, "repo")
    try:
        if not os.path.isdir(os.path.join(repo, ".git")):
            subprocess.run(["git", "clone", "--depth", "1", "--filter=blob:none", "--sparse", REPO, repo], check=True)
        subprocess.run(["git", "-C", repo, "sparse-checkout", "set", FOLDER], check=True)
        with zipfile.ZipFile(os.path.join(repo, FOLDER, NAME + ".zip")) as z:
            z.extract(NAME + ".csv", cache)
    except (OSError, subprocess.CalledProcessError, zipfile.BadZipFile, KeyError) as e:
        sys.exit(f"没能下载公开数据集（{e}）。\n可以手动下载 {REPO}/tree/master/{FOLDER} 里的 {NAME}.zip，"
                 f"解压出 {NAME}.csv 放到 {cache}/ 下，再执行一次这条命令。")
    return path


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--n", type=int, default=200, help="how many reviews (spread evenly over category and sentiment)")
    p.add_argument("--out", default="real_sample")
    p.add_argument("--seed", type=int, default=1)
    a = p.parse_args()
    src = fetch(os.path.join(a.out, "corpus"))
    with open(src, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    cats = sorted({r["cat"] for r in rows})
    per_cell = max(1, a.n // (2 * len(cats)))
    rng, pick, seen = random.Random(a.seed), [], set()
    for c in cats:
        for label in ("0", "1"):
            pool = []
            for r in rows:
                text = (r["review"] or "").strip()
                if r["cat"] == c and r["label"] == label and 15 <= len(text) <= 160 and text not in seen:
                    seen.add(text)
                    pool.append(r)
            pick += rng.sample(pool, min(per_cell, len(pool)))
    rng.shuffle(pick)
    with open(os.path.join(a.out, "reviews.jsonl"), "w", encoding="utf-8") as t, \
            open(os.path.join(a.out, "gold.jsonl"), "w", encoding="utf-8") as g:
        for i, r in enumerate(pick):
            rid = f"r{i:04d}"
            t.write(json.dumps({"id": rid, "text": r["review"].strip()}, ensure_ascii=False) + "\n")
            g.write(json.dumps({"id": rid, "fields": {"category": r["cat"], "sentiment": "正面" if r["label"] == "1" else "负面"}},
                               ensure_ascii=False) + "\n")
    schema = os.path.join(os.path.dirname(os.path.abspath(__file__)), "review_schema.json")
    schema = os.path.relpath(schema) if not os.path.relpath(schema).startswith("..") else schema
    print(f"{len(pick)} 条真实评价（{len(cats)} 个品类 × 好评/差评，每格 {per_cell} 条）写在 {a.out}/reviews.jsonl，"
          f"数据集自带的标签在 {a.out}/gold.jsonl。")
    print("协调器和工人都开着的话，下一步：")
    print(f"python -m droidhive extract run --input {a.out}/reviews.jsonl --gold {a.out}/gold.jsonl "
          f"--schema {schema} --coordinator http://127.0.0.1:8787 --out real_check")


if __name__ == "__main__":
    main()

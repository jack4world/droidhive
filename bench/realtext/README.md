# Blind check on real review text

What this is: 120 real Chinese product reviews (public `online_shopping_10_cats` set from
SophonPlus/ChineseNlpCorpus, 12 per category, half positive, half negative) were shown to
Claude without their labels. Claude answered each one following the pipeline's own system
prompt and schema (`review_schema.json`); those answers are in `answers.jsonl`. `run_eval.py`
replays them through the real pipeline on a simulated cluster and scores them against the
dataset's labels.

What it is not: a call to a model API (there was no key), a large sample, or your data.

Result: category 107/120 (89.2%), sentiment 109/120 (90.8%).
Where it disagreed with the labels:
- 8 reviews say nothing about the product ("no invoice", "so-so"); the answer was `null`.
- 5 are phone-versus-tablet; two of those reviews call the product a phone themselves.
- 9 sentiment cases are reviews that mix praise with a complaint (about, say, the installation
  fee), or whose star-rating label is at odds with what the text says; a two-way
  positive/negative field has to force them to one side. 2 more carry no opinion at all.

Practical lesson: give the model a way out. A "mixed" option for sentiment and an explicit
"cannot tell" for the category remove most of these disagreements by design
(see `examples/schemas/product_review.json`).

To reproduce (the review texts are not stored in this repository):

    git clone --depth 1 --filter=blob:none --sparse https://github.com/SophonPlus/ChineseNlpCorpus
    (cd ChineseNlpCorpus && git sparse-checkout set datasets/online_shopping_10_cats)
    unzip ChineseNlpCorpus/datasets/online_shopping_10_cats/online_shopping_10_cats.zip -d shop
    python bench/realtext/make_sample.py shop/online_shopping_10_cats.csv bench/realtext
    python bench/realtext/run_eval.py

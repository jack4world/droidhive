# Real review text

## Measuring a real model without data of your own

`get_sample.py` downloads the public review set to your machine and draws a labelled sample
(200 reviews by default, spread evenly over ten product categories and positive/negative):

    python bench/realtext/get_sample.py
    python -m droidhive extract run --input real_sample/reviews.jsonl --gold real_sample/gold.jsonl --schema bench/realtext/review_schema.json --coordinator http://127.0.0.1:8787 --out real_check

The second command needs a coordinator with a model and one worker running. It prints, and
`real_check/report.html` shows, how often the model agrees with the corpus's own labels, with
95% intervals; `real_check/disagreements.csv` lists every row where it does not. Expect some
disagreement that is the labels' doing, not the model's: see the notes below.

The reviews are third-party data (SophonPlus/ChineseNlpCorpus, `online_shopping_10_cats`),
fetched at run time and never stored in this repository.

## The blind check that was done without a key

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

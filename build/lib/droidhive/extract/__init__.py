"""Batch extraction of structured fields from text, and a report on the result.

    from droidhive.extract import run_extraction, MEDIA_SCHEMA
    results, summary = run_extraction(client, rows, MEDIA_SCHEMA, out_dir="out")
"""
from . import task  # noqa: F401  (registers the `extract` task kind)
from .plan import estimate, label_sheet, load_gold  # noqa: F401
from .run import InputError, iter_rows, read_rows, run_extraction, run_stream, write_outputs  # noqa: F401
from .schema import MEDIA_SCHEMA, SchemaError, load_schema, validate_schema  # noqa: F401

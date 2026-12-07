"""Exploration probe for the 4th (test) Ozon Seller API cabinet (Step 1.1).

Strictly uses ONLY ``OZON_TEST_CLIENT_ID`` and ``OZON_TEST_API_KEY`` from ``.env``
(via ``backend.config.Settings``). Never touches production account credentials
and redacts all secrets before saving anonymized JSON fixtures to
``docs/ozon-samples/``.

Facade package re-exporting the full public API of the former ``scripts/probe_ozon.py``.
Run via ``uv run python -m scripts.probe_ozon [--blocks 1,2,3,4,5]``.
"""

from __future__ import annotations

from scripts.probe_ozon.block_catalog import (
    run_block_1,
    run_block_2,
    run_block_3_offer_id_check,
)
from scripts.probe_ozon.block_lifecycle import (
    pick_fresh_probe_offer_ids,
    run_blocks_4_and_5,
)
from scripts.probe_ozon.block_media_pricing import (
    run_block_5_media_and_pricing,
    run_block_5b_over400_and_external_img,
)
from scripts.probe_ozon.cli import main_async, parse_args
from scripts.probe_ozon.client import (
    CATEGORY_ATTRIBUTE_TARGETS,
    EXTERNAL_IMAGE_DIRECT_JPG,
    EXTERNAL_IMAGE_REDIRECT_JPG,
    INSPECT_FULL_ROOT_IDS,
    OZON_API_BASE_URL,
    PROJECT_ROOT,
    SAMPLES_DIR,
    ApiCallResult,
    OzonProbeClient,
    OzonTestCredentials,
    anonymize_data,
    poll_import_task,
    save_sample,
    wait_for_images_settled,
)
from scripts.probe_ozon.helpers import (
    build_probe_book_item,
    diff_attribute_schemas,
    flatten_category_tree,
    summarize_attributes,
)

__all__ = [
    "PROJECT_ROOT",
    "OZON_API_BASE_URL",
    "SAMPLES_DIR",
    "INSPECT_FULL_ROOT_IDS",
    "CATEGORY_ATTRIBUTE_TARGETS",
    "EXTERNAL_IMAGE_DIRECT_JPG",
    "EXTERNAL_IMAGE_REDIRECT_JPG",
    "OzonTestCredentials",
    "anonymize_data",
    "save_sample",
    "ApiCallResult",
    "OzonProbeClient",
    "flatten_category_tree",
    "summarize_attributes",
    "diff_attribute_schemas",
    "poll_import_task",
    "wait_for_images_settled",
    "build_probe_book_item",
    "run_block_1",
    "run_block_2",
    "run_block_3_offer_id_check",
    "pick_fresh_probe_offer_ids",
    "run_blocks_4_and_5",
    "run_block_5_media_and_pricing",
    "run_block_5b_over400_and_external_img",
    "main_async",
    "parse_args",
]


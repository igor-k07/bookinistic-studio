"""CLI argument parser and async entrypoint for Ozon test-cabinet probe."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from typing import Any

from backend.config import Settings
from scripts.probe_ozon.block_catalog import (
    run_block_1,
    run_block_2,
    run_block_3_offer_id_check,
)
from scripts.probe_ozon.block_lifecycle import run_blocks_4_and_5
from scripts.probe_ozon.block_media_pricing import run_block_5b_over400_and_external_img
from scripts.probe_ozon.client import (
    CATEGORY_ATTRIBUTE_TARGETS,
    OzonProbeClient,
    OzonTestCredentials,
    save_sample,
)


async def main_async(args: argparse.Namespace) -> int:
    settings = Settings()
    creds = OzonTestCredentials.from_settings(settings)
    secrets = creds.secrets_to_redact

    summary: dict[str, Any] = {
        "probed_at_utc": datetime.now(timezone.utc).isoformat(),
        "blocks_executed": sorted(args.blocks),
    }

    async with OzonProbeClient(creds) as client:
        bk_attrs: list[dict[str, Any]] = []

        if "1" in args.blocks:
            b1 = await run_block_1(client, secrets)
            bk_attrs = b1["all_attrs_by_code"]["BK"]
            summary["block_1_categories"] = b1["summary_by_code"]

        if "2" in args.blocks:
            if not bk_attrs:
                cat_id, type_id, _ = CATEGORY_ATTRIBUTE_TARGETS["BK"]
                res = await client.post(
                    "/v1/description-category/attribute",
                    {"description_category_id": cat_id, "type_id": type_id, "language": "DEFAULT"},
                )
                bk_attrs = res.body.get("result", []) if res.ok else []
            await run_block_2(client, bk_attrs, secrets)

        if "4" in args.blocks or "5" in args.blocks:
            await run_blocks_4_and_5(client, secrets)
        elif "3" in args.blocks:
            await run_block_3_offer_id_check(
                client,
                ["DP-B-00001", "TEST-BOOK-002", "DP-B-00001-30", "TSBK99999"],
                secrets,
            )

        if "5b" in args.blocks:
            await run_block_5b_over400_and_external_img(client, secrets)

    if "1" in args.blocks:
        save_sample("00_probe_summary.json", summary, secrets)
    print("\n=== Probe complete! Anonymized samples saved to docs/ozon-samples/ ===")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Explore the 4th test Ozon Seller API cabinet (Step 1.1).",
    )
    parser.add_argument(
        "--blocks",
        default="1,2,3,4,5",
        help="Comma-separated block numbers to run (default: 1,2,3,4,5).",
    )
    ns = parser.parse_args(argv)
    ns.blocks = {b.strip() for b in ns.blocks.split(",") if b.strip()}
    return ns


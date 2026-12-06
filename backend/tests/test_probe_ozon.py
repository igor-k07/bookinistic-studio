"""Unit tests for scripts/probe_ozon.py and anonymized Ozon fixture integrity."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.config import Settings
from scripts.probe_ozon import (
    SAMPLES_DIR,
    OzonTestCredentials,
    anonymize_data,
    build_probe_book_item,
    diff_attribute_schemas,
    flatten_category_tree,
    parse_args,
    save_sample,
    summarize_attributes,
)


def test_credentials_strictly_use_test_cabinet_only() -> None:
    """Production keys must never be used as fallback if OZON_TEST_* is empty."""
    settings = Settings(
        _env_file=None,
        ozon_test_client_id="",
        ozon_test_api_key="",
        ozon_main_client_id="999999",
        ozon_main_api_key="prod-secret-key",
    )
    with pytest.raises(RuntimeError, match="OZON_TEST_CLIENT_ID"):
        OzonTestCredentials.from_settings(settings)


def test_credentials_extract_test_cabinet_trimmed() -> None:
    settings = Settings(
        _env_file=None,
        ozon_test_client_id="  1234567  ",
        ozon_test_api_key="  test-uuid-key  ",
        ozon_main_client_id="999999",
        ozon_main_api_key="prod-secret-key",
    )
    creds = OzonTestCredentials.from_settings(settings)
    assert creds.client_id == "1234567"
    assert creds.api_key == "test-uuid-key"
    assert creds.secrets_to_redact == ("1234567", "test-uuid-key")


def test_anonymize_data_redacts_secrets_and_sensitive_headers() -> None:
    secrets = ("7654321", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    raw = {
        "headers": {
            "Client-Id": "7654321",
            "Api-Key": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "Authorization": "Bearer secret",
            "Content-Type": "application/json",
        },
        "nested": [
            {"msg": "Client 7654321 failed with key aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
            {"ok": True, "count": 42},
        ],
    }
    clean = anonymize_data(raw, secrets)
    assert clean["headers"]["Client-Id"] == "<REDACTED>"
    assert clean["headers"]["Api-Key"] == "<REDACTED>"
    assert clean["headers"]["Authorization"] == "<REDACTED>"
    assert clean["headers"]["Content-Type"] == "application/json"
    assert "7654321" not in clean["nested"][0]["msg"]
    assert "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" not in clean["nested"][0]["msg"]
    assert "<REDACTED_CLIENT_ID>" in clean["nested"][0]["msg"]
    assert "<REDACTED_API_KEY>" in clean["nested"][0]["msg"]
    assert clean["nested"][1] == {"ok": True, "count": 42}


def test_save_sample_writes_utf8_redacted_json(tmp_path: Path) -> None:
    secrets = ("1112223", "secret-api-token-xyz")
    out = save_sample(
        "sample.json",
        {"title": "Букинистика", "raw": "cid=1112223 key=secret-api-token-xyz"},
        secrets,
        output_dir=tmp_path,
    )
    text = out.read_text(encoding="utf-8")
    assert "Букинистика" in text
    assert "1112223" not in text
    assert "secret-api-token-xyz" not in text
    parsed = json.loads(text)
    assert parsed["title"] == "Букинистика"


def test_flatten_category_tree_extracts_leaf_paths() -> None:
    tree = [
        {
            "description_category_id": 200001482,
            "category_name": "Книги",
            "disabled": False,
            "children": [
                {
                    "description_category_id": 200001485,
                    "category_name": "Букинистические издания (1942-2010 гг.)",
                    "disabled": False,
                    "children": [
                        {
                            "type_id": 971445087,
                            "type_name": "Печатная книга",
                            "disabled": False,
                        }
                    ],
                }
            ],
        }
    ]
    leaves = flatten_category_tree(tree)
    assert len(leaves) == 1
    assert leaves[0]["root_category_id"] == 200001482
    assert leaves[0]["description_category_id"] == 200001485
    assert leaves[0]["type_id"] == 971445087
    assert leaves[0]["path"] == "Книги > Букинистические издания (1942-2010 гг.) > Печатная книга"


def test_summarize_and_diff_attribute_schemas() -> None:
    base = [
        {"id": 85, "name": "Бренд", "type": "String", "is_required": True, "is_collection": False, "dictionary_id": 28732849},
        {"id": 8857, "name": "Сохранность книги", "type": "String", "is_required": False, "is_collection": False, "dictionary_id": 31807},
    ]
    other = [
        {"id": 85, "name": "Бренд", "type": "String", "is_required": False, "is_collection": False, "dictionary_id": 28732849},
        {"id": 4184, "name": "ISBN", "type": "String", "is_required": True, "is_collection": False, "dictionary_id": 0},
    ]
    summary = summarize_attributes(base)
    assert summary["total_count"] == 2
    assert summary["required_count"] == 1
    assert summary["dictionary_count"] == 2

    diff = diff_attribute_schemas(base, other)
    assert [x["id"] for x in diff["only_in_base"]] == [8857]
    assert [x["id"] for x in diff["only_in_other"]] == [4184]
    assert diff["changed_common"][0]["id"] == 85
    assert diff["changed_common"][0]["diffs"]["is_required"] == {"base": True, "other": False}


def test_build_probe_book_item_and_parse_args() -> None:
    item = build_probe_book_item(
        offer_id="TSBK99001",
        name="Тестовая книга",
        price="504",
        old_price="630",
        vat="0",
        images=["https://example.com/a.jpg"],
    )
    assert item["description_category_id"] == 200001485
    assert item["type_id"] == 971445087
    assert item["offer_id"] == "TSBK99001"
    assert item["vat"] == "0"
    assert item["images"] == ["https://example.com/a.jpg"]
    assert "primary_image" not in item

    ns = parse_args(["--blocks", "1, 2, 5"])
    assert ns.blocks == {"1", "2", "5"}


def test_saved_ozon_samples_are_valid_json_and_contain_no_secrets() -> None:
    """Every JSON file in docs/ozon-samples/ must be valid UTF-8 JSON without credentials."""
    sample_files = sorted(SAMPLES_DIR.glob("*.json"))
    if not sample_files:
        pytest.skip("No JSON samples present in docs/ozon-samples/ yet")

    settings = Settings()
    forbidden = [
        val.strip()
        for val in (
            settings.ozon_test_client_id,
            settings.ozon_test_api_key,
            settings.ozon_main_client_id,
            settings.ozon_main_api_key,
            settings.ozon_owner1_client_id,
            settings.ozon_owner1_api_key,
            settings.ozon_owner2_client_id,
            settings.ozon_owner2_api_key,
            settings.ai_api_key,
        )
        if val and len(val.strip()) >= 5
    ]

    for sample_file in sample_files:
        raw_text = sample_file.read_text(encoding="utf-8")
        json.loads(raw_text)
        for secret in forbidden:
            assert secret not in raw_text, f"Secret leaked into {sample_file.name}!"


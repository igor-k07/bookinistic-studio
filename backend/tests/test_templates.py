"""Test deterministic text generation and the MVP template image guard."""

from backend.db.models import CategoryProfile, Item, OzonListing
from backend.services.media import TemplateUrlPublisher
from backend.services.templates import build_annotation, build_title, rebuild_item_texts


def test_template_text_preserves_manual_overrides_and_uses_plain_newlines():
    profile = CategoryProfile(
        title_rules_json={"defect_suffix": "(следы хранения)"},
        annotation_template="{annotation_plot}\r\nСостояние: {defects}\r\n{unknown}",
        annotation_use_br=True,
    )
    item = Item(
        base_title=" Книга (дефект) ", has_defect=True, defect_chips_json=["пятно", "замят угол"],
        defect_notes="См. фото", annotation_plot="Описание\r\nсюжета",
    )
    assert rebuild_item_texts(item, profile, {"base_title"}, set()) == {"title", "annotation_final"}
    assert item.title == "Книга (следы хранения)"
    assert item.annotation_final == "Описание\nсюжета\nСостояние: пятно, замят угол\nСм. фото\n{unknown}"
    assert build_title(item.title, True, profile) == item.title
    assert build_title(item.title, False, profile) == "Книга"
    item.annotation_final = "Правка сотрудника"
    item.has_defect = False
    assert rebuild_item_texts(item, profile, {"has_defect"}, {"annotation_final"}) == {"title"}
    assert item.annotation_final == "Правка сотрудника"
    profile.annotation_template = "Отправляем в защитной упаковке"
    assert build_annotation(item, profile) == "Описание\nсюжета\n\nОтправляем в защитной упаковке"


def test_template_url_publisher_protects_existing_products():
    publisher = TemplateUrlPublisher()
    profile = CategoryProfile(template_image_url="https://ir.ozone.ru/template.jpg")
    item = Item(id="card")
    listing = OzonListing(item_id=item.id, ozon_status="draft")
    assert publisher.get_public_image_urls(item, profile, "create", listing=listing) == [profile.template_image_url]
    assert listing.last_pushed_template_url == profile.template_image_url
    listing.last_task_id = 1
    assert publisher.get_public_image_urls(item, profile, "create", listing=listing) is None

    listing.ozon_product_id = 10
    listing.last_pushed_template_cdn_url = "https://ir.ozone.ru/previous.jpg"
    for status in ("active", "archived"):
        listing.ozon_status = status
        for mode in ("create", "update", "restore_reset"):
            assert publisher.get_public_image_urls(item, profile, mode, listing=listing) is None
    assert listing.last_pushed_template_cdn_url == "https://ir.ozone.ru/previous.jpg"
    listing.restore_stage = "unarchived"
    assert publisher.get_public_image_urls(item, profile, "restore_reset", listing=listing) == [profile.template_image_url]
    assert listing.last_pushed_template_cdn_url is None

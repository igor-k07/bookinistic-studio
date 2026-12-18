"""Test deterministic text generation and the MVP template image guard."""

import pytest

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


def test_build_title_supports_defect_prefix_and_switches_without_duplicates():
    prefix_profile = CategoryProfile(
        title_rules_json={"defect_suffix": "(Дефект)", "defect_position": "prefix"},
    )
    suffix_profile = CategoryProfile(
        title_rules_json={"defect_suffix": "(Дефект)", "defect_position": "suffix"},
    )
    assert build_title("Мастер и Маргарита", True, prefix_profile) == "(Дефект) Мастер и Маргарита"
    assert build_title("(Дефект) Мастер и Маргарита", True, prefix_profile) == "(Дефект) Мастер и Маргарита"
    assert build_title("Мастер и Маргарита (дефект)", True, prefix_profile) == "(Дефект) Мастер и Маргарита"
    assert build_title("Мастер и Маргарита (Дефект)", True, prefix_profile) == "(Дефект) Мастер и Маргарита"
    assert build_title("(Дефект) Мастер и Маргарита", False, prefix_profile) == "Мастер и Маргарита"
    assert build_title("(Дефект) Мастер и Маргарита", True, suffix_profile) == "Мастер и Маргарита (Дефект)"

    item = Item(base_title="Война и мир", has_defect=True)
    assert rebuild_item_texts(item, prefix_profile, {"has_defect"}, set()) == {"title"}
    assert item.title == "(Дефект) Война и мир"
    item.has_defect = False
    assert rebuild_item_texts(item, prefix_profile, {"has_defect"}, set()) == {"title"}
    assert item.title == "Война и мир"


@pytest.mark.parametrize("meta", [
    None,
    {},
    {"annotation_plot": {}},
    {"annotation_plot": None},
    {"annotation_plot": ["legacy_ozon_annotation"]},
    {"annotation_plot": "legacy_ozon_annotation"},
    {"annotation_plot": True},
])
def test_rebuild_annotation_without_valid_plot_metadata(meta):
    profile = CategoryProfile(annotation_template="Состояние: {defects}")
    item = Item(field_meta_json=meta, defect_notes="См. фото")

    assert rebuild_item_texts(item, profile, {"defect_notes"}, set()) == {"annotation_final"}
    assert item.annotation_final == "Состояние: См. фото"


@pytest.mark.parametrize("plot", [None, "", " \n"])
def test_rebuild_preserves_legacy_annotation_until_explicit_plot_edit(plot):
    profile = CategoryProfile(annotation_template="Состояние: {defects}")
    item = Item(
        annotation_plot=plot, annotation_final="Старая аннотация Ozon", defect_notes="См. фото",
        field_meta_json={"annotation_plot": {"legacy_ozon_annotation": True}},
    )

    assert rebuild_item_texts(item, profile, {"defect_notes"}, set()) == set()
    assert item.annotation_final == "Старая аннотация Ozon"
    assert rebuild_item_texts(item, profile, {"annotation_plot"}, set()) == {"annotation_final"}
    assert item.annotation_final == "Состояние: См. фото"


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


WARNING = "ВНИМАНИЕ! КНИГА НЕ НОВАЯ. Имеются определённые нюансы (повреждения), см. дополнительные фото."


@pytest.mark.parametrize(
    ("template", "expected_defect", "expected_clean"),
    [
        (
            "{defect_warning}\n\n{annotation_plot}\n\nОтправляем в защитной упаковке.",
            f"{WARNING}\n\nСюжет книги.\n\nОтправляем в защитной упаковке.",
            "Сюжет книги.\n\nОтправляем в защитной упаковке.",
        ),
        (
            "{annotation_plot}\n\n{defect_warning}\n\nОтправляем в защитной упаковке.",
            f"Сюжет книги.\n\n{WARNING}\n\nОтправляем в защитной упаковке.",
            "Сюжет книги.\n\nОтправляем в защитной упаковке.",
        ),
        (
            "{annotation_plot}\n{defect_warning}\nОтправляем в защитной упаковке.",
            f"Сюжет книги.\n{WARNING}\nОтправляем в защитной упаковке.",
            "Сюжет книги.\nОтправляем в защитной упаковке.",
        ),
        (
            "{annotation_plot}\n\nОтправляем в защитной упаковке.\n\n{defect_warning}",
            f"Сюжет книги.\n\nОтправляем в защитной упаковке.\n\n{WARNING}",
            "Сюжет книги.\n\nОтправляем в защитной упаковке.",
        ),
        (
            "{defect_warning}\n\nОтправляем в защитной упаковке.",
            f"Сюжет книги.\n\n{WARNING}\n\nОтправляем в защитной упаковке.",
            "Сюжет книги.\n\nОтправляем в защитной упаковке.",
        ),
        (
            "{defect_warning}",
            f"Сюжет книги.\n\n{WARNING}",
            "Сюжет книги.",
        ),
        (
            "Начало {defect_warning} конец\n\n{annotation_plot}",
            f"Начало {WARNING} конец\n\nСюжет книги.",
            "Начало конец\n\nСюжет книги.",
        ),
    ],
)
def test_defect_warning_placeholder_positions_and_blank_line_normalization(
    template: str, expected_defect: str, expected_clean: str,
):
    profile = CategoryProfile(
        annotation_template=template,
        annotation_defect_warning=f"  {WARNING}\r\n  ",
    )
    defective = Item(
        annotation_plot="Сюжет книги.",
        has_defect=True,
        defect_chips_json=["worn spine", "foxing"],
        defect_notes="Залом уголка",
    )
    clean = Item(
        annotation_plot="Сюжет книги.",
        has_defect=False,
        defect_chips_json=["worn spine"],
        defect_notes="Остаточная заметка",
    )
    assert build_annotation(defective, profile) == expected_defect
    assert "worn spine" not in (build_annotation(defective, profile) or "")
    assert "Залом уголка" not in (build_annotation(defective, profile) or "")
    assert build_annotation(clean, profile) == expected_clean
    assert "\n\n\n" not in (build_annotation(clean, profile) or "")


def test_defect_warning_independent_of_chips_and_omitted_when_unconfigured_or_absent():
    profile = CategoryProfile(
        annotation_template="{annotation_plot}\n\n{defect_warning}\n\nПодвал.",
        annotation_defect_warning=WARNING,
    )
    # Defective card without any chips or notes still gets the warning
    no_chips = Item(annotation_plot="Сюжет.", has_defect=True, defect_chips_json=[], defect_notes=None)
    assert build_annotation(no_chips, profile) == f"Сюжет.\n\n{WARNING}\n\nПодвал."

    # Empty or whitespace-only warning text leaves no double empty paragraphs
    for empty_warning in ("", "   \r\n  "):
        profile.annotation_defect_warning = empty_warning
        assert build_annotation(no_chips, profile) == "Сюжет.\n\nПодвал."

    # Placeholder absent from template -> never auto-injected even when warning text is set
    profile.annotation_defect_warning = WARNING
    profile.annotation_template = "{annotation_plot}\n\nПодвал."
    assert build_annotation(no_chips, profile) == "Сюжет.\n\nПодвал."

    # Multi-line warning with CRLF normalizes to plain \n
    profile.annotation_template = "{defect_warning}\r\n\r\n{annotation_plot}"
    profile.annotation_defect_warning = "Строка 1\r\nСтрока 2"
    assert build_annotation(no_chips, profile) == "Строка 1\nСтрока 2\n\nСюжет."


def test_defect_warning_respects_manual_locks_and_legacy_ozon_annotation():
    profile = CategoryProfile(
        annotation_template="{defect_warning}\n\n{annotation_plot}",
        annotation_defect_warning=WARNING,
    )
    locked_item = Item(
        base_title="Книга",
        annotation_plot="Сюжет.",
        annotation_final="Ручная аннотация",
        has_defect=True,
    )
    assert rebuild_item_texts(locked_item, profile, {"has_defect"}, {"annotation_final"}) == {"title"}
    assert locked_item.annotation_final == "Ручная аннотация"

    legacy_item = Item(
        base_title="Книга",
        annotation_plot=None,
        annotation_final="Старая аннотация Ozon",
        has_defect=True,
        field_meta_json={"annotation_plot": {"legacy_ozon_annotation": True}},
    )
    assert rebuild_item_texts(legacy_item, profile, {"has_defect"}, set()) == {"title"}
    assert legacy_item.annotation_final == "Старая аннотация Ozon"

"""Deterministic title and annotation assembly from editable category profiles."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping

from backend.db.models import CategoryProfile, Item, OzonAccount
from backend.db.search.text import normalize_search_text
from backend.services.dictionary_choices import remember_manual_choices

_DEFAULT_DEFECT_SUFFIX = "(дефект)"
_TITLE_INPUTS = {"base_title", "has_defect", "defect_chips_json", "defect_notes", "category_code"}
_ANNOTATION_INPUTS = _TITLE_INPUTS | {"title", "annotation_plot"}
_TEXT_PROFILE_FIELDS = ("title_rules_json", "annotation_template", "annotation_defect_warning")
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
_BLANK_LINE_RUN = re.compile(r"\n(?:[ \t]*\n){2,}")
_ONLY_DEFECT_WARNING_LINE = re.compile(r"^[ \t]*\{defect_warning\}(?:[ \t]+\{defect_warning\})*[ \t]*$")
_INLINE_DEFECT_WARNING = re.compile(r"([ \t]*)\{defect_warning\}([ \t]*)")


def effective_text_profile(
    profile: CategoryProfile | None, account: OzonAccount | None,
) -> CategoryProfile | None:
    """Apply per-account text/template overrides over a CategoryProfile when present."""
    if profile is None or account is None or not isinstance(account.profile_overrides_json, Mapping):
        return profile
    override = account.profile_overrides_json.get(profile.category_code)
    if not isinstance(override, Mapping) or not any(field in override for field in _TEXT_PROFILE_FIELDS):
        return profile
    return CategoryProfile(
        category_code=profile.category_code,
        **{field: override.get(field, getattr(profile, field)) for field in _TEXT_PROFILE_FIELDS},
    )


def build_title(base_title: str | None, has_defect: bool, profile: CategoryProfile) -> str | None:
    rules = profile.title_rules_json or {}
    configured_label = rules.get("defect_suffix")
    label = configured_label.strip() if isinstance(configured_label, str) else ""
    label = label or _DEFAULT_DEFECT_SUFFIX
    is_prefix = rules.get("defect_position") == "prefix"

    title = (base_title or "").strip()
    markers = tuple(dict.fromkeys((label, _DEFAULT_DEFECT_SUFFIX)))
    changed = True
    while changed and title:
        changed = False
        for marker in markers:
            if title.endswith(f" {marker}"):
                title = title.removesuffix(f" {marker}").rstrip()
                changed = True
            if title.startswith(f"{marker} "):
                title = title.removeprefix(f"{marker} ").lstrip()
                changed = True
    if title and has_defect:
        return f"{label} {title}" if is_prefix else f"{title} {label}"
    return title or None


def ozon_title(item: Item) -> str:
    """Return the effective source text of Ozon attribute 4180."""
    return (item.title or item.base_title or "").strip()


def _normalize_annotation_newlines(text: str) -> str:
    lines = [line.rstrip(" \t") for line in text.split("\n")]
    normalized = "\n".join("" if not line.strip() else line for line in lines)
    return _BLANK_LINE_RUN.sub("\n\n", normalized).strip()


def _strip_empty_defect_warning(template: str) -> str:
    if "{defect_warning}" not in template:
        return template
    lines: list[str] = []
    for line in template.split("\n"):
        if _ONLY_DEFECT_WARNING_LINE.fullmatch(line):
            continue
        if "{defect_warning}" in line:
            line = _INLINE_DEFECT_WARNING.sub(
                lambda match: " " if match.group(1) and match.group(2) else "",
                line,
            ).strip(" \t")
            if not line:
                continue
        lines.append(line)
    return "\n".join(lines)


def _base_annotation(item: Item, profile: CategoryProfile) -> str | None:
    def clean(value: str | None) -> str:
        return (value or "").replace("\r\n", "\n").replace("\r", "\n").strip()

    plot = clean(item.annotation_plot)
    chips = ", ".join(chip.strip() for chip in (item.defect_chips_json or []) if chip.strip())
    notes = clean(item.defect_notes)
    defect_warning = clean(getattr(profile, "annotation_defect_warning", None)) if item.has_defect else ""
    values = {
        "annotation_plot": plot,
        "title": clean(item.title),
        "base_title": clean(item.base_title),
        "defect_chips": chips,
        "defect_notes": notes,
        "defects": "\n".join(filter(None, (chips, notes))),
        "defect_warning": defect_warning,
    }
    template = clean(profile.annotation_template)
    effective_template = template if defect_warning else _strip_empty_defect_warning(template)
    rendered = _normalize_annotation_newlines(
        _PLACEHOLDER.sub(lambda match: values.get(match[1], match[0]), effective_template)
    )
    base = rendered if "{annotation_plot}" in template else "\n\n".join(filter(None, (plot, rendered)))
    return base or None


def build_annotation(item: Item, profile: CategoryProfile) -> str | None:
    return append_missing(_base_annotation(item, profile), (item.field_meta_json or {}).get("dictionaries"))


def append_missing(base: str | None, review: dict | None) -> str | None:
    if not review or not review.get("append_missing"):
        return base or None
    parts = [base] if base else []
    for field in review["fields"].values():
        for decision in field["values"]:
            source = decision["source"]
            if decision["skipped"] and source and normalize_search_text(source) not in normalize_search_text(" ".join(parts)):
                parts.append(f"{field['name']}: {source}")
    return "\n".join(parts) or None


def invalidate_dictionaries(
    item: Item, meta: dict, changed: Collection[str], locked: Collection[str], *,
    previous_title: str | None = None,
) -> None:
    """Clear obsolete review results after text generation and remove their annotation suffix."""
    title_changed = previous_title is not None and ozon_title(item) != previous_title
    if not title_changed and not any(
        key in {
            "category_code", "year", "account_id", "isbn_clean", "isbn_formatted", "authors_json",
            "translators_json", "illustrators_json", "publisher", "binding", "series", "language",
            "genre", "age_restriction",
        }
        or key.startswith("extra_attributes_json") for key in changed
    ):
        return
    previous = meta.pop("dictionaries", None)
    if previous:
        remember_manual_choices(meta, item.id, previous)
        item.review_confirmed = False
        refresh_missing(item, previous, None, locked)


def refresh_missing(item: Item, old: dict | None, new: dict | None, locked: Collection[str]) -> None:
    plot = (item.field_meta_json or {}).get("annotation_plot")
    if "annotation_final" in locked or (isinstance(plot, dict) and plot.get("legacy_ozon_annotation")):
        return
    base = item.annotation_final
    if old and old.get("annotation_suffix") and base and base.endswith(old["annotation_suffix"]):
        base = base[:-len(old["annotation_suffix"])] or None
    item.annotation_final = append_missing(base, new)
    if new:
        new.pop("annotation_suffix", None)
    if new and item.annotation_final != base:
        new["annotation_suffix"] = item.annotation_final[len(base or ""):]


def rebuild_item_texts(
    item: Item, profile: CategoryProfile | None, changed: Collection[str], locked: Collection[str],
) -> set[str]:
    """Refresh generated fields after their inputs change, preserving manual final text."""
    if profile is None:
        return set()

    updated: set[str] = set()
    if "title" not in locked and (_TITLE_INPUTS.intersection(changed) or "title" in changed):
        # Older imported and manually entered records can have only the displayed title.
        base_title = item.base_title
        if base_title is None and "base_title" not in changed:
            base_title = item.title
        title = build_title(base_title, item.has_defect, profile)
        if title != item.title:
            item.title = title
            updated.add("title")

    plot_meta = (item.field_meta_json or {}).get("annotation_plot")
    needs_legacy_review = (
        not (item.annotation_plot or "").strip()
        and isinstance(plot_meta, dict)
        and plot_meta.get("legacy_ozon_annotation")
        and not {"annotation_plot", "annotation_final"}.intersection(changed)
    )
    if "annotation_final" not in locked and not needs_legacy_review and (
        _ANNOTATION_INPUTS.intersection(changed) or "annotation_final" in changed
    ):
        previous = item.annotation_final
        item.annotation_final = _base_annotation(item, profile)
        refresh_missing(item, None, (item.field_meta_json or {}).get("dictionaries"), locked)
        if previous != item.annotation_final:
            updated.add("annotation_final")

    return updated

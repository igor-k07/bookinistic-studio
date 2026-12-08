"""Deterministic title and annotation assembly from editable category profiles."""

from __future__ import annotations

import re
from collections.abc import Collection

from backend.db.models import CategoryProfile, Item

_DEFAULT_DEFECT_SUFFIX = "(дефект)"
_TITLE_INPUTS = {"base_title", "has_defect", "defect_chips_json", "defect_notes", "category_code"}
_ANNOTATION_INPUTS = _TITLE_INPUTS | {"title", "annotation_plot"}
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


def build_title(base_title: str | None, has_defect: bool, profile: CategoryProfile) -> str | None:
    rules = profile.title_rules_json or {}
    configured_suffix = rules.get("defect_suffix")
    suffix = configured_suffix.strip() if isinstance(configured_suffix, str) else ""
    suffix = suffix or _DEFAULT_DEFECT_SUFFIX
    title = (base_title or "").strip()
    for previous_suffix in (suffix, _DEFAULT_DEFECT_SUFFIX):
        title = title.removesuffix(f" {previous_suffix}").rstrip()
    if title and has_defect:
        return f"{title} {suffix}"
    return title or None


def build_annotation(item: Item, profile: CategoryProfile) -> str | None:
    def clean(value: str | None) -> str:
        return (value or "").replace("\r\n", "\n").replace("\r", "\n").strip()

    plot = clean(item.annotation_plot)
    chips = ", ".join(chip.strip() for chip in (item.defect_chips_json or []) if chip.strip())
    notes = clean(item.defect_notes)
    values = {
        "annotation_plot": plot,
        "title": clean(item.title),
        "base_title": clean(item.base_title),
        "defect_chips": chips,
        "defect_notes": notes,
        "defects": "\n".join(filter(None, (chips, notes))),
    }
    template = clean(profile.annotation_template)
    rendered = clean(_PLACEHOLDER.sub(lambda match: values.get(match[1], match[0]), template))
    if "{annotation_plot}" in template:
        return rendered or None
    return "\n\n".join(filter(None, (plot, rendered))) or None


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
        annotation = build_annotation(item, profile)
        if annotation != item.annotation_final:
            item.annotation_final = annotation
            updated.add("annotation_final")

    return updated

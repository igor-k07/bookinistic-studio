"""Pure dictionary ranking. Run the batch scorer through run_heavy_cpu."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from pydantic import BaseModel
from rapidfuzz import fuzz

from backend.db.search.text import normalize_search_text

PEOPLE = {105, 112, 118, 102, 127}
GREEN = 95
YELLOW = 75
_TRANSLIT = str.maketrans(dict(zip(
    "абвгдежзийклмнопрстуфхцчшщъыьэюя",
    "a b v g d e zh z i y k l m n o p r s t u f kh ts ch sh shch - y - e yu ya".split(),
    strict=True,
)))
_WORDS = re.compile(r"\w+(?:[-’']\w+)*")
_SURNAME = re.compile(r"(?:ов|ев|ин|ын|ой|ск(?:ий|ая)|цкий|енко|ова|ева|ина|ov|ev|in|sky|skiy)$", re.I)


@dataclass(frozen=True)
class Entry:
    dictionary_value_id: int
    value: str
    used_in_shop: bool = False
    has_picture: bool = False


class Candidate(BaseModel):
    dictionary_value_id: int
    value: str
    used_in_shop: bool
    has_picture: bool
    score: float
    initials_conflict: bool


def _latin(word: str) -> str:
    return word.translate(_TRANSLIT).replace("-", "").replace("x", "ks")


def _surname_first(parts: list[str]) -> list[str]:
    if len(parts) < 2:
        return parts
    # Keep initials in their given order, including patronymic-first input before the surname.
    if len(parts[-1]) > 1 and (
        len(parts[0]) == 1
        or (len(parts) == 3 and parts[1].lower().endswith(("вич", "вна", "ична", "vich", "vna")))
        or (_SURNAME.search(parts[-1]) and (len(parts[0]) <= 3 or not _SURNAME.search(parts[0])))
    ):
        return [parts[-1], *parts[:-1]]
    return parts


def search_queries(attribute_id: int, text: str) -> list[str]:
    original = " ".join(unicodedata.normalize("NFC", text).split())
    if attribute_id in PEOPLE:
        parts = _surname_first(_WORDS.findall(original))
        original = " ".join(part + "." if len(part) == 1 else part for part in parts)
    if len(original.strip(".")) < 2:
        return []
    plain = original.replace("ё", "е").replace("Ё", "Е")
    variants = [original, plain]
    if original == plain:
        # Try individual positions (Семенов -> Семёнов), never a combinatorial expansion.
        for match in re.finditer("[еЕ]", plain):
            i = match.start()
            variants.append(plain[:i] + ("ё" if plain[i] == "е" else "Ё") + plain[i + 1:])
            if len(variants) == 8:
                break
    return list(dict.fromkeys(variants))


def _person_score(source: list[str], target: list[str]) -> tuple[float, bool]:
    """Compare aligned names, allowing initials to abbreviate a full component."""
    if not source or not target:
        return 0, False
    # Ozon normally returns surname first. Align by the common surname even when
    # the input is a foreign name or has no recognizable Russian surname suffix.
    if _latin(source[0]) != _latin(target[0]):
        if _latin(source[-1]) == _latin(target[0]):
            source = [source[-1], *source[:-1]]
        elif _latin(target[-1]) == _latin(source[0]):
            target = [target[-1], *target[:-1]]
        elif (len(source) == len(target) == 2 and len(source[-1]) > 1
              and _latin(source[-1]) == _latin(target[-1])
              and not _SURNAME.search(source[0]) and not _SURNAME.search(target[0])):
            # Both labels can be given-name first (e.g. untranslated foreign surnames).
            source, target = source[::-1], target[::-1]
    surname = _latin(source[0]) == _latin(target[0])
    conflict = False
    left, right = [_latin(source[0])], [_latin(target[0])]
    for a, b in zip(source[1:], target[1:]):
        # Compare in the original script first. Ю/Я or Ш/Щ share a Latin prefix.
        mixed = a[0].isascii() != b[0].isascii()
        different = _latin(a[0]) != _latin(b[0]) if mixed else a[0] != b[0]
        if different:
            conflict = True
        elif len(a) == 1 or len(b) == 1:
            a = b = a[0]
        left.append(_latin(a))
        right.append(_latin(b))
    if len(source) != len(target):
        # A surname alone, or a missing requested initial, is insufficient proof.
        if len(left) == 1 or len(source) > len(target):
            conflict = True
    score = fuzz.ratio(" ".join(left), " ".join(right))
    if score == 100 and source != target:
        # Prefer literal names to abbreviations and expansions.
        score = 99
    if surname and conflict:
        # Even a low textual score must surface this namesake for human review.
        score = max(score, YELLOW)
    return score, conflict


def _parts(text: str) -> list[str]:
    return _surname_first(_WORDS.findall(text))


def rank_candidates(
    attribute_id: int, query: str, entries: list[Entry], include_low: bool = False,
) -> list[Candidate]:
    person = attribute_id in PEOPLE
    source = normalize_search_text(query)
    parts = _parts(source) if person else []
    ranked = []
    for entry in entries:
        target = normalize_search_text(entry.value)
        if person:
            score, conflict = _person_score(parts, _parts(target))
        else:
            score = fuzz.ratio(source, target)
            if source.isascii() != target.isascii():
                score = max(score, fuzz.ratio(_latin(source), _latin(target)))
            conflict = False
        if score >= YELLOW or include_low:
            ranked.append(Candidate(
                dictionary_value_id=entry.dictionary_value_id, value=entry.value,
                used_in_shop=entry.used_in_shop, has_picture=entry.has_picture,
                score=score, initials_conflict=conflict,
            ))
    ranked.sort(key=lambda c: (
        c.initials_conflict, -c.score, not c.used_in_shop, not c.has_picture, c.dictionary_value_id,
    ))
    return ranked


def automatic(candidates: list[Candidate]) -> Candidate | None:
    if not candidates or candidates[0].initials_conflict or candidates[0].score < GREEN:
        return None
    best = candidates[0]
    # Two distinct expansions of the same initials require a choice. Only
    # duplicate labels can be safely disambiguated by shop/picture/id.
    if any(not c.initials_conflict and c.score == best.score
           and normalize_search_text(c.value) != normalize_search_text(best.value) for c in candidates[1:]):
        return None
    return best

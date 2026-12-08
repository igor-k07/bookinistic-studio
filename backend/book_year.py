"""Range shared by book field validation and Ozon import."""

BOOK_YEAR_MIN = 0
BOOK_YEAR_MAX = 9999


def normalize_book_year(value: object) -> int | None:
    if type(value) is int and BOOK_YEAR_MIN <= value <= BOOK_YEAR_MAX:
        return value
    return None

import re
from decimal import Decimal, InvalidOperation
from typing import Any

import pymupdf

_RESULT_HEADERS = (
    "Observed Value",
    "Reported Value",
    "Measured Value",
    "Results",
    "Result",
    "Reading",
    "Value",
)
_REFERENCE_HEADERS = (
    "Reference Range",
    "Reference Interval",
    "Normal Range",
    "Biological Reference",
    "Interpretation",
)
_MAX_MARKS_PER_FIELD = 3
ANNOTATION_CACHE_VERSION = 4
_NUMBER_PATTERN = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_REFERENCE_RANGE_PATTERN = re.compile(
    rf"(?P<lower>{_NUMBER_PATTERN})\s*(?:-|–|—|\bto\b)\s*"
    rf"(?P<upper>{_NUMBER_PATTERN})",
    re.IGNORECASE,
)
_REFERENCE_BOUND_PATTERN = re.compile(
    rf"(?P<operator><=|>=|<|>)\s*(?P<bound>{_NUMBER_PATTERN})"
)


def _effective_value(field: dict[str, Any]) -> Any:
    updated = (field.get("validation") or {}).get("updated_value") or {}
    if updated.get("updated_value") is not None:
        return updated["updated_value"]
    return field.get("extracted_value")


def _decimal_value(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (str, int, float)):
        return None
    try:
        decimal = Decimal(str(value).strip().replace(",", ""))
    except InvalidOperation:
        return None
    return decimal if decimal.is_finite() else None


def _is_outside_reference_range(value: Any, reference_text: Any) -> bool:
    result = _decimal_value(value)
    if result is None or not isinstance(reference_text, str):
        return False

    intervals: list[tuple[Decimal | None, Decimal | None, bool, bool]] = []
    for match in _REFERENCE_BOUND_PATTERN.finditer(reference_text):
        bound = Decimal(match.group("bound").replace(",", ""))
        operator = match.group("operator")
        if operator in {"<", "<="}:
            intervals.append((None, bound, True, operator == "<="))
        else:
            intervals.append((bound, None, operator == ">=", True))

    for match in _REFERENCE_RANGE_PATTERN.finditer(reference_text):
        lower = Decimal(match.group("lower").replace(",", ""))
        upper = Decimal(match.group("upper").replace(",", ""))
        if lower <= upper:
            intervals.append((lower, upper, True, True))

    if not intervals:
        return False

    return not any(
        (lower is None or result > lower or (lower_inclusive and result == lower))
        and (upper is None or result < upper or (upper_inclusive and result == upper))
        for lower, upper, lower_inclusive, upper_inclusive in intervals
    )


def _needles(field: dict[str, Any]) -> list[str]:
    value = _effective_value(field)
    if value is None or isinstance(value, (dict, list, tuple)):
        return []
    text = re.sub(r"\s+", " ", str(value)).strip()
    if not text or len(text) > 100:
        return []

    needles = [text]
    numeric = re.fullmatch(
        r"([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?:\s*%)?",
        text,
    )
    if numeric:
        try:
            number = Decimal(numeric.group(1).replace(",", ""))
        except InvalidOperation:
            return needles
        normalized = format(number.normalize(), "f")
        needles.extend((numeric.group(1).replace(",", ""), normalized))
        decimal_places = max(0, -number.as_tuple().exponent)
        max_places = min(6, max(2, decimal_places + 2))
        for places in range(max(1, decimal_places), max_places + 1):
            needles.append(format(number, f".{places}f"))
            if abs(number) >= 1000:
                needles.append(format(number, f",.{places}f"))

    return list(dict.fromkeys(needle for needle in needles if len(needle) <= 100))


def _result_column(page: Any) -> tuple[float, float] | None:
    headers = [
        rect
        for label in _RESULT_HEADERS
        for rect in page.search_for(label)
    ]
    if not headers:
        return None

    header = min(headers, key=lambda rect: (rect.y0, rect.x0))
    left = max(page.rect.x0, header.x0 - 40)
    reference_x = [
        rect.x0
        for label in _REFERENCE_HEADERS
        for rect in page.search_for(label)
        if rect.x0 > left
    ]
    right = min(reference_x) if reference_x else page.rect.x1
    return (left, right) if right > left else None


def _row_bounds(page: Any, value_rect: Any) -> pymupdf.Rect:
    row_words = [
        word
        for word in page.get_text("words")
        if word[1] < value_rect.y1 and word[3] > value_rect.y0
    ]
    if not row_words:
        return value_rect

    return pymupdf.Rect(
        min(word[0] for word in row_words),
        min(word[1] for word in row_words),
        max(word[2] for word in row_words),
        max(word[3] for word in row_words),
    )


def annotate_ai_fields_bytes(
    source_bytes: bytes, fields: list[dict[str, Any]]
) -> tuple[bytes, int, int]:
    marked_fields = 0
    marks = 0
    with pymupdf.open(stream=source_bytes, filetype="pdf") as document:
        for field in fields:
            reference_interval = field.get(
                "reference_interval", field.get("referenceInterval")
            )
            if not _is_outside_reference_range(
                _effective_value(field), reference_interval
            ):
                continue
            needles = _needles(field)
            if not needles:
                continue
            page_number = field.get("page_number")
            page_indexes = (
                [int(page_number) - 1]
                if isinstance(page_number, int) and page_number > 0
                else range(len(document))
            )
            field_marks = 0
            seen: set[tuple[int, float, float, float, float]] = set()
            for page_index in page_indexes:
                if page_index < 0 or page_index >= len(document):
                    continue
                page = document[page_index]
                bounds = _result_column(page)
                page_matches = [
                    rect
                    for needle in needles
                    for rect in page.search_for(needle)
                ]
                column_matches = (
                    [
                        rect
                        for rect in page_matches
                        if rect.x0 >= bounds[0] and rect.x1 <= bounds[1]
                    ]
                    if bounds
                    else page_matches
                )
                for rect in column_matches or page_matches:
                    key = (
                        page_index,
                        round(rect.x0, 1),
                        round(rect.y0, 1),
                        round(rect.x1, 1),
                        round(rect.y1, 1),
                    )
                    if key in seen:
                        continue
                    row = _row_bounds(page, rect)
                    padding = 3.5
                    box = pymupdf.Rect(
                        max(page.rect.x0, row.x0 - padding),
                        max(page.rect.y0, row.y0 - padding),
                        min(page.rect.x1, row.x1 + padding),
                        min(page.rect.y1, row.y1 + padding),
                    )
                    page.draw_rect(
                        box,
                        color=(0.82, 0.12, 0.12),
                        fill=(1.0, 0.88, 0.88),
                        fill_opacity=0.24,
                        width=1.6,
                        overlay=True,
                    )
                    seen.add(key)
                    field_marks += 1
                    marks += 1
                    if field_marks >= _MAX_MARKS_PER_FIELD:
                        break
                if field_marks >= _MAX_MARKS_PER_FIELD:
                    break
            if field_marks:
                marked_fields += 1
        return document.tobytes(garbage=3, deflate=True), marked_fields, marks

import re
from decimal import Decimal, InvalidOperation
from typing import Any

_NUMBER_PATTERN = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_REFERENCE_RANGE_PATTERN = re.compile(
    rf"(?P<lower>{_NUMBER_PATTERN})\s*(?:-|–|—|\bto\b)\s*"
    rf"(?P<upper>{_NUMBER_PATTERN})",
    re.IGNORECASE,
)
_REFERENCE_BOUND_PATTERN = re.compile(
    rf"(?P<operator><=|>=|<|>)\s*(?P<bound>{_NUMBER_PATTERN})"
)


def effective_value(field: dict[str, Any]) -> Any:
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


_Interval = tuple[Decimal | None, Decimal | None, bool, bool]


def _intervals(reference_text: str) -> list[_Interval]:
    intervals: list[_Interval] = []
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
    return intervals


def _contains(interval: _Interval, result: Decimal) -> bool:
    lower, upper, lower_inclusive, upper_inclusive = interval
    return (
        lower is None or result > lower or (lower_inclusive and result == lower)
    ) and (upper is None or result < upper or (upper_inclusive and result == upper))


def is_outside_reference_range(value: Any, reference_text: Any) -> bool:
    result = _decimal_value(value)
    if result is None or not isinstance(reference_text, str):
        return False

    intervals = _intervals(reference_text)
    if not intervals:
        return False

    return not any(_contains(interval, result) for interval in intervals)


def range_direction(value: Any, reference_text: Any) -> str | None:
    """Return "LOW" or "HIGH" when the value is outside every interval on one side.

    Returns None when the value is in range, has no usable interval, or sits
    between intervals so that neither direction is clear.
    """
    if not is_outside_reference_range(value, reference_text):
        return None

    result = _decimal_value(value)
    below = above = 0
    for lower, upper, _, _ in _intervals(reference_text):
        if lower is not None and result < lower:
            below += 1
        elif upper is not None and result > upper:
            above += 1
    if below and not above:
        return "LOW"
    if above and not below:
        return "HIGH"
    return None


def _reference_text(field: dict[str, Any]) -> Any:
    return field.get("reference_interval", field.get("referenceInterval"))


def field_is_out_of_range(field: dict[str, Any]) -> bool:
    return is_outside_reference_range(effective_value(field), _reference_text(field))


def field_range_direction(field: dict[str, Any]) -> str | None:
    return range_direction(effective_value(field), _reference_text(field))

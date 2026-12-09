import base64
import io
import json
import logging
import re
import tempfile
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from bson import ObjectId
from PIL import Image
from pymongo.database import Database
from pymongo.errors import PyMongoError

from app.core.config import BACKEND_ROOT, settings
from app.modules.intake.document_files import (
    IntakeError,
    PageImage,
    ensure_within_page_limit,
    iter_document_pages,
)
from app.services.jobs import get_job, update_job
from app.services.document_file_store import DocumentFileStore
from app.services.judge import judge_extracted_fields, mark_inferred_names
from app.services.openrouter import ModelServiceError, OpenRouterClient

logger = logging.getLogger(__name__)
_SYSTEM_ACTOR_ID = ObjectId("000000000000000000000000")
_PAGES_PER_MODEL_CALL = 4


def _normalized(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.casefold())


_PLACEHOLDER_FIELD_CODES = {
    "UNVERIFIED",
    "UNVERIFIED_FIELD",
    "UNKNOWN",
    "NONE",
    "NULL",
    "NA",
    "N_A",
    "FIELD",
    "FIELD_CODE",
}


def _code_from_text(text: Any) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", str(text or "").strip().upper()).strip("_")


def _unverified_source_field_code(field_code: Any, field_name: Any) -> str:
    code = _code_from_text(field_code) if isinstance(field_code, str) else ""
    if not code or code in _PLACEHOLDER_FIELD_CODES:
        code = _code_from_text(field_name)
    return code or "UNVERIFIED_FIELD"


_DOCUMENT_DETAIL_CODES = {
    "patientname": "PATIENT_NAME",
    "nameofpatient": "PATIENT_NAME",
    "age": "AGE",
    "patientage": "AGE",
    "gender": "GENDER",
    "sex": "GENDER",
    "agegender": "AGE_GENDER",
    "ageandgender": "AGE_GENDER",
    "patientid": "PATIENT_ID",
    "uhid": "PATIENT_ID",
    "registrationnumber": "PATIENT_ID",
    "registrationno": "PATIENT_ID",
    "barcodeno": "PATIENT_ID",
    "sampledrawnon": "SAMPLE_DRAWN_ON",
    "samplecollectedon": "SAMPLE_DRAWN_ON",
    "samplecollected": "SAMPLE_DRAWN_ON",
    "samplecollectiondate": "SAMPLE_DRAWN_ON",
    "collectiondate": "SAMPLE_DRAWN_ON",
    "sampletype": "SAMPLE_TYPE",
    "specimentype": "SAMPLE_TYPE",
    "specimen": "SAMPLE_TYPE",
    "reportedon": "REPORTED_ON",
    "reportdate": "REPORTED_ON",
    "dateofreport": "REPORTED_ON",
    "reportstatus": "REPORT_STATUS",
    "referredby": "REFERRING_DOCTOR",
    "refby": "REFERRING_DOCTOR",
    "referringdoctor": "REFERRING_DOCTOR",
}
_DOCUMENT_DETAIL_NAMES = {
    "PATIENT_NAME": "Patient Name",
    "AGE": "Age",
    "GENDER": "Gender",
    "AGE_GENDER": "Age & Gender",
    "PATIENT_ID": "Patient ID",
    "SAMPLE_DRAWN_ON": "Sample Drawn On",
    "SAMPLE_TYPE": "Sample Type",
    "REPORTED_ON": "Reported On",
    "REPORT_STATUS": "Report Status",
    "REFERRING_DOCTOR": "Referred By",
}


def _document_detail_code(field: dict[str, Any]) -> str | None:
    candidates = [
        field.get("field_code"),
        field.get("field_name"),
        *(field.get("recognized_names") or []),
    ]
    for candidate in candidates:
        if isinstance(candidate, str):
            code = _DOCUMENT_DETAIL_CODES.get(_normalized(candidate))
            if code:
                return code
    return None


def _split_legacy_document_details(
    other_fields: list[dict[str, Any]],
    document_details: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    details = [
        dict(item) for item in (document_details or []) if isinstance(item, dict)
    ]
    remaining: list[dict[str, Any]] = []
    seen = {
        (item.get("field_code"), _normalized(str(item.get("value", ""))))
        for item in details
    }

    for other in other_fields:
        code = _document_detail_code(other)
        if code is None:
            remaining.append(other)
            continue

        value = other.get("field_value")
        if not isinstance(value, str) or not value.strip():
            raw_value = other.get("value")
            value = str(raw_value) if raw_value is not None else ""
        if not value.strip():
            continue
        key = (code, _normalized(value))
        if key in seen:
            continue
        seen.add(key)
        details.append(
            {
                "field_code": code,
                "field_name": _DOCUMENT_DETAIL_NAMES[code],
                "value": value,
                "page_number": other.get("page_number", 1),
                "source_text": other.get("source_text", ""),
                "confidence": other.get("confidence"),
            }
        )

    return details, remaining


def _result_value_key(value: Any) -> tuple[str, Any]:
    if isinstance(value, bool):
        return "text", _normalized(str(value))
    if isinstance(value, (int, float)):
        try:
            return "number", Decimal(str(value)).normalize()
        except InvalidOperation:
            pass
    elif isinstance(value, str):
        numeric_text = value.strip().replace(",", "")
        if re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", numeric_text):
            try:
                return "number", Decimal(numeric_text).normalize()
            except InvalidOperation:
                pass
    return "text", _normalized(str(value))


def _filter_duplicate_unverified_fields(
    extracted_fields: list[dict[str, Any]],
    other_fields: list[dict[str, Any]],
    master: dict[str, Any],
) -> list[dict[str, Any]]:
    master_labels = []
    master_fields = {}
    for field in master.get("fields", []):
        if not isinstance(field, dict):
            continue
        field_code = field.get("fieldCode")
        if isinstance(field_code, str):
            master_fields[field_code] = field
        labels = {
            _normalized(label)
            for label in (
                field_code,
                field.get("fieldName"),
                *(field.get("recognizedNames") or []),
            )
            if isinstance(label, str) and label.strip()
        }
        if labels:
            master_labels.append(labels)

    verified = []
    for extracted in extracted_fields:
        master_field = master_fields.get(extracted.get("field_code"))
        if master_field is None:
            continue
        labels = {
            _normalized(str(label))
            for label in (
                master_field.get("fieldCode"),
                master_field.get("fieldName"),
                *(master_field.get("recognizedNames") or []),
            )
            if isinstance(label, str) and label.strip()
        }
        verified.append((extracted, labels))

    filtered: list[dict[str, Any]] = []
    for other in other_fields:
        other_labels = {
            _normalized(str(label))
            for label in (
                other.get("field_code"),
                other.get("field_name"),
                *(other.get("recognized_names") or []),
            )
            if isinstance(label, str) and label.strip()
        }
        for label in (
            other.get("field_code"),
            other.get("field_name"),
            *(other.get("recognized_names") or []),
        ):
            if isinstance(label, str):
                other_labels.update(
                    _normalized(alias)
                    for alias in re.findall(r"\(([^()]*)\)", label)
                    if alias.strip()
                )
        if any(labels.intersection(other_labels) for labels in master_labels):
            continue
        duplicate = any(
            labels.intersection(other_labels)
            and extracted.get("page_number", 1) == other.get("page_number", 1)
            and _result_value_key(extracted.get("extracted_value"))
            == _result_value_key(other.get("value"))
            for extracted, labels in verified
        )
        if not duplicate:
            filtered.append(other)
    return filtered


def _field_signature(field: dict[str, Any]) -> tuple[str, str]:
    value = field.get("value")
    unit = field.get("unit") or ""
    return (json.dumps(value, sort_keys=True, ensure_ascii=False), _normalized(str(unit)))


def _strip_images(page: PageImage) -> list[bytes]:
    with Image.open(io.BytesIO(page.image)) as image:
        width, height = image.size
        overlap = int(height * 0.15)
        midpoint = height // 2
        strips = [
            image.crop((0, 0, width, min(height, midpoint + overlap))),
            image.crop((0, max(0, midpoint - overlap), width, height)),
        ]
        result: list[bytes] = []
        for strip in strips:
            buffer = io.BytesIO()
            strip.save(buffer, format="PNG")
            result.append(buffer.getvalue())
        return result


def _read_fields_by_code(fields: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for field in fields:
        field_code = field.get("fieldCode")
        if field.get("unverified") is True:
            # The model sometimes returns a placeholder such as "unverified" as the
            # code; derive one from the name so the fields do not overwrite each other.
            field_code = _unverified_source_field_code(
                field_code, field.get("fieldName")
            )
            field["fieldCode"] = field_code
        if isinstance(field_code, str) and field_code not in result:
            result[field_code] = field
    return result


def _read_prompt(
    prompt: dict[str, Any],
    master: dict[str, Any],
    filename: str,
    page_number: int | str,
    page_count: int,
    focus_fields: dict[str, Any] | None = None,
    page_numbers: list[int] | None = None,
    focus_codes: set[str] | None = None,
) -> tuple[str, str]:
    fields = master.get("fields")
    if not isinstance(fields, list) or not fields:
        raise ModelServiceError("The selected document master has no extraction fields.")

    schema = fields
    if focus_fields is not None:
        selected_codes = focus_codes or set(focus_fields)
        schema = [
            field for field in fields if field.get("fieldCode") in selected_codes
        ]

    user_template = prompt["taskInstructions"]
    user_prompt = user_template
    replacements = {
        "{{schema}}": json.dumps(schema, ensure_ascii=False),
        "{{fileName}}": filename,
        "{{rawText}}": "",
        "{{hints}}": json.dumps(
            master.get("additionalExtractionHints", {}), ensure_ascii=False
        ),
        "{{pageNumber}}": str(page_number),
        "{{pageCount}}": str(page_count),
    }
    for placeholder, value in replacements.items():
        user_prompt = user_prompt.replace(placeholder, value)
    if page_numbers:
        user_prompt += (
            "\nStage 1: read all visible content in every attached page image, "
            "including printed text, table rows, headers, footers, and stamps. "
            "Preserve the relationships between each label and its value, unit, "
            "and reference interval. Do not match to the master until this review "
            "is complete. Stage 2: match each explicitly reported result to the "
            "supplied master schema. Return every matching and document-only "
            "field, with an integer "
            '"pageNumber" identifying its source page. The attached images are '
            f"pages {json.dumps(page_numbers)} of this document."
        )
    system_prompt = prompt["systemRole"] + (
        '\nEvery returned field object must include "pageNumber" as an integer '
        "matching the page image where its value appears."
    )
    if focus_fields:
        user_prompt += (
            "\nPay particular attention to these field codes and source pages. "
            "Return a field only when its value is supported by the page: "
            + json.dumps(focus_fields, ensure_ascii=False)
        )
    return system_prompt, user_prompt


def _page_batches(pages: Iterator[PageImage]) -> Iterator[list[PageImage]]:
    batch: list[PageImage] = []
    for page in pages:
        batch.append(page)
        if len(batch) == _PAGES_PER_MODEL_CALL:
            yield batch
            batch = []
    if batch:
        yield batch


def _master_candidates_on_page(page_text: str, master: dict[str, Any]) -> set[str]:
    if not page_text.strip():
        return set()

    normalized_text = _normalized(page_text)
    text_tokens = set(re.findall(r"[a-z0-9]+", page_text.casefold()))
    candidates: set[str] = set()
    for field in master.get("fields", []):
        if not isinstance(field, dict) or not isinstance(field.get("fieldCode"), str):
            continue
        for alias in field.get("recognizedNames", []):
            if not isinstance(alias, str):
                continue
            normalized_alias = _normalized(alias)
            if not normalized_alias:
                continue
            if (
                normalized_alias in text_tokens
                if len(normalized_alias) < 4
                else normalized_alias in normalized_text
            ):
                candidates.add(field["fieldCode"])
                break
    return candidates


def _read_batch(
    client: OpenRouterClient,
    prompt: dict[str, Any],
    master: dict[str, Any],
    pages: list[PageImage],
    page_count: int,
    filename: str,
    job_id: str,
    *,
    focus_fields: dict[str, Any] | None = None,
    focus_codes: set[str] | None = None,
    read_type: str = "multi_page_batch",
    include_page_text: bool = False,
) -> dict[int, dict[str, dict[str, Any]]]:
    page_numbers = [page.page_number for page in pages]
    system_prompt, user_prompt = _read_prompt(
        prompt,
        master,
        filename,
        ", ".join(str(number) for number in page_numbers),
        page_count,
        focus_fields,
        page_numbers=page_numbers,
        focus_codes=focus_codes,
    )
    fields = client.extract(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        page_images=[(page.page_number, page.image) for page in pages],
        page_texts=(
            {
                page.page_number: page.text
                for page in pages
                if page.text.strip()
            }
            if include_page_text
            else {}
        ),
        job_id=job_id,
        file_name=filename,
        page_count=page_count,
        read_type=read_type,
    )
    fields_by_page: dict[int, list[dict[str, Any]]] = {
        page_number: [] for page_number in page_numbers
    }
    for field in fields:
        fields_by_page[field["pageNumber"]].append(field)
    return {
        page_number: _read_fields_by_code(page_fields)
        for page_number, page_fields in fields_by_page.items()
    }


def _recheck_missing_text_candidates(
    client: OpenRouterClient,
    prompt: dict[str, Any],
    master: dict[str, Any],
    pages: Iterator[PageImage],
    missing_by_page: dict[int, set[str]],
    fields_by_page: dict[int, dict[str, dict[str, Any]]],
    page_count: int,
    filename: str,
    job_id: str,
) -> None:
    if not missing_by_page:
        return

    candidate_pages = (
        page for page in pages if page.page_number in missing_by_page
    )
    for candidate_batch in _page_batches(candidate_pages):
        batch_missing = {
            page.page_number: missing_by_page[page.page_number]
            for page in candidate_batch
        }
        focus_fields = {
            str(page_number): sorted(codes)
            for page_number, codes in batch_missing.items()
        }
        rechecked = _read_batch(
            client,
            prompt,
            master,
            candidate_batch,
            page_count,
            filename,
            job_id,
            focus_fields=focus_fields,
            focus_codes=set().union(*batch_missing.values()),
            read_type="text_candidate_recheck",
            include_page_text=True,
        )
        for page_number, page_fields in rechecked.items():
            fields_by_page[page_number].update(page_fields)


def _read_page(
    client: OpenRouterClient,
    prompt: dict[str, Any],
    master: dict[str, Any],
    page: PageImage,
    page_count: int,
    filename: str,
    job_id: str,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
]:
    system_prompt, user_prompt = _read_prompt(
        prompt, master, filename, page.page_number, page_count
    )
    first_read = _read_fields_by_code(
        client.extract(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            page_images=[(page.page_number, page.image)],
            page_texts={page.page_number: page.text} if page.text.strip() else {},
            job_id=job_id,
            file_name=filename,
            page_count=page_count,
            read_type="full_page",
        )
    )

    strip_reads: list[dict[str, Any]] = []
    if settings.verification_mode == "DUAL_READ":
        for strip_number, strip_image in enumerate(_strip_images(page), start=1):
            _, strip_prompt = _read_prompt(
                prompt, master, filename, page.page_number, page_count
            )
            strip_prompt += (
                f"\nThis is verification strip {strip_number} of 2. "
                "Only extract rows fully visible in this crop."
            )
            strip_reads.extend(
                client.extract(
                    system_prompt=system_prompt,
                    user_prompt=strip_prompt,
                    page_images=[(page.page_number, strip_image)],
                    job_id=job_id,
                    file_name=filename,
                    page_count=page_count,
                    read_type=f"verification_strip_{strip_number}",
                )
            )
    second_read = _read_fields_by_code(strip_reads)

    all_codes = set(first_read) | set(second_read)
    disagreements: dict[str, dict[str, Any]] = {}
    for code in all_codes:
        first = first_read.get(code)
        second = second_read.get(code)
        if (
            first is None
            or second is None
            or _field_signature(first) != _field_signature(second)
        ):
            disagreements[code] = {
                "first_read": first,
                "verification_read": second,
            }

    third_read: dict[str, dict[str, Any]] = {}
    if disagreements:
        focus_prompt, focus_user_prompt = _read_prompt(
            prompt,
            master,
            filename,
            page.page_number,
            page_count,
            disagreements,
        )
        third_read = _read_fields_by_code(
            client.extract(
                system_prompt=focus_prompt,
                user_prompt=focus_user_prompt,
                page_images=[(page.page_number, page.image)],
                page_texts={page.page_number: page.text} if page.text.strip() else {},
                job_id=job_id,
                file_name=filename,
                page_count=page_count,
                read_type="disagreement_tiebreak",
            )
        )
    return first_read, second_read, third_read


def _selected_reads(
    first: dict[str, dict[str, Any]],
    second: dict[str, dict[str, Any]],
    third: dict[str, dict[str, Any]],
    *,
    single_read: bool = False,
) -> dict[str, tuple[dict[str, Any], bool, float]]:
    if single_read:
        return {
            code: (field, True, 0.5)
            for code, field in first.items()
        }

    selected: dict[str, tuple[dict[str, Any], bool, float]] = {}
    for code in set(first) | set(second) | set(third):
        candidates = [
            candidate
            for candidate in (first.get(code), second.get(code), third.get(code))
            if candidate is not None
        ]
        counts: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for candidate in candidates:
            counts.setdefault(_field_signature(candidate), []).append(candidate)
        majority = max(counts.values(), key=len)
        if len(majority) >= 2:
            selected[code] = (majority[0], True, 1.0 if len(majority) == 3 else 0.7)
        else:
            first_candidate = first.get(code)
            if first_candidate is not None:
                selected[code] = (first_candidate, False, 0.0)
            elif candidates:
                selected[code] = (candidates[0], False, 0.0)
    return selected


def _valid_value(value: Any, data_type: str) -> tuple[bool, Any]:
    if data_type == "NUMBER":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False, value
        return True, value
    if data_type == "STRING":
        return isinstance(value, str), value
    if data_type == "BOOLEAN":
        return isinstance(value, bool), value
    if data_type in {"ARRAY", "OBJECT"}:
        return isinstance(value, list if data_type == "ARRAY" else dict), value
    if data_type in {"DATE", "DATETIME"}:
        return isinstance(value, str), value
    return False, value


def _normalized_unit(unit: Any) -> str:
    if not isinstance(unit, str):
        return ""
    normalized = (
        unit.casefold()
        .replace("μ", "u")
        .replace("µ", "u")
        .replace("³", "3")
        .replace("^", "")
    )
    return re.sub(r"[^a-z0-9%]+", "", normalized)


def _source_label_matches(
    master_field: dict[str, Any], source_text: str
) -> bool:
    normalized_source = _normalized(source_text)
    labels = list(master_field.get("recognizedNames", []))
    labels.append(master_field.get("fieldName"))
    for label in labels:
        if not isinstance(label, str):
            continue
        variants = [label, *re.split(r"[/|]", label)]
        if any(
            normalized_label in normalized_source
            for variant in variants
            if (normalized_label := _normalized(variant))
        ):
            return True
    return False


_MAX_SUGGESTIONS = 5
_MAX_SUGGESTION_LENGTH = 60


def _canonical_unit(unit: str) -> str:
    """Unit spelling with common notation variants folded together.

    Only used to confirm that a suggested unit is the same unit written
    differently, never to convert between units.
    """
    text = _normalized_unit(unit)
    text = re.sub(r"^mcg", "ug", text)
    return re.sub(r"^gms?(?=[a-z0-9])", "g", text)


def _clean_suggestions(
    values: Any, existing: list[Any], key: Any, accept: Any = None
) -> list[str]:
    """Keep a few distinct, short suggestions that add something new."""
    if not isinstance(values, list):
        return []
    seen = {key(item) for item in existing if isinstance(item, str) and key(item)}
    cleaned: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        text = re.sub(r"\s+", " ", value).strip()
        normalized = key(text)
        if (
            not text
            or len(text) > _MAX_SUGGESTION_LENGTH
            or "," in text
            or not normalized
            or normalized in seen
            or (accept is not None and not accept(text))
        ):
            continue
        seen.add(normalized)
        cleaned.append(text)
        if len(cleaned) == _MAX_SUGGESTIONS:
            break
    return cleaned


def _label_in_source_text(labels: list[Any], source_text: Any) -> bool:
    if not isinstance(source_text, str):
        return False
    normalized_source = _normalized(source_text)
    return any(
        isinstance(label, str)
        and (normalized_label := _normalized(label))
        and normalized_label in normalized_source
        for label in labels
    )


def _value_supported_by_source(value: Any, source_text: str) -> bool:
    if value is None or not source_text.strip():
        return False
    if isinstance(value, bool):
        source = source_text.casefold()
        terms = (
            ("true", "yes", "positive", "present", "detected", "reactive")
            if value
            else ("false", "no", "negative", "absent", "not detected", "non-reactive")
        )
        return any(
            re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", source)
            for term in terms
        )
    if isinstance(value, (int, float)):
        try:
            expected = Decimal(str(value))
        except InvalidOperation:
            return False
        for match in re.finditer(
            r"(?<![\w.])[-+]?\d[\d,]*(?:\.\d+)?(?:[eE][-+]?\d+)?(?![\w.])",
            source_text,
        ):
            try:
                if Decimal(match.group().replace(",", "")) == expected:
                    return True
            except InvalidOperation:
                continue
        return False
    if isinstance(value, str):
        normalized_value = _normalized(value)
        return bool(normalized_value and normalized_value in _normalized(source_text))
    try:
        serialized_value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return False
    return serialized_value.casefold() in source_text.casefold()


def _source_field_name(
    field: dict[str, Any], master_field: dict[str, Any], source_text: str
) -> str:
    field_name = field.get("fieldName")
    if isinstance(field_name, str) and field_name.strip():
        return field_name.strip()

    normalized_source = _normalized(source_text)
    aliases = master_field.get("recognizedNames", [])
    matching_aliases = [
        variant
        for alias in aliases
        if isinstance(alias, str)
        for variant in (alias, *re.split(r"[/|]", alias))
        if _normalized(variant) and _normalized(variant) in normalized_source
    ]
    if matching_aliases:
        return max(matching_aliases, key=lambda alias: len(_normalized(alias)))

    return str(master_field.get("fieldName") or master_field["fieldCode"])


def _validate_field(
    field: dict[str, Any],
    master_field: dict[str, Any],
    *,
    reads_match: bool,
    read_score: float,
    quality_score: float,
) -> dict[str, Any]:
    value = field.get("value")
    data_type = master_field.get("dataType", "")
    value_is_valid, stored_value = _valid_value(value, data_type)

    source_text = field.get("sourceText")
    source_text = source_text if isinstance(source_text, str) else ""
    label_match = _source_label_matches(master_field, source_text)
    value_supported = _value_supported_by_source(value, source_text)

    unit = field.get("unit")
    unit_valid = True
    unit_score = 1.0
    unit_config = master_field.get("unit")
    if isinstance(unit_config, dict):
        accepted = [unit_config.get("standardUnit", "")]
        accepted.extend(unit_config.get("acceptedUnits", []))
        normalized_unit = _normalized_unit(unit)
        normalized_accepted = [
            _normalized_unit(candidate)
            for candidate in accepted
            if isinstance(candidate, str)
        ]
        unit_valid = bool(normalized_unit) and normalized_unit in normalized_accepted
        if unit_valid and normalized_unit != _normalized_unit(
            unit_config.get("standardUnit", "")
        ):
            unit_score = 0.8

    confidence = round(
        0.40 * read_score
        + 0.25
        + 0.15 * unit_score
        + 0.10 * float(label_match)
        + 0.10 * quality_score,
        2,
    )
    status = (
        "VALID"
        if (
            reads_match
            and value_is_valid
            and value_supported
            and label_match
            and source_text.strip()
        )
        else "INVALID"
    )

    result = {
        "field_code": master_field["fieldCode"],
        "field_name": _source_field_name(field, master_field, source_text),
        "extracted_value": stored_value,
        "unit": unit or "",
        "data_type": data_type,
        "page_number": int(field.get("pageNumber", 1)),
        "confidence": confidence,
        "validation": {"current_status": status, "history": []},
        "label_in_source": label_match,
    }
    reference_interval = field.get(
        "referenceInterval", field.get("reference_interval")
    )
    if isinstance(reference_interval, str) and reference_interval.strip():
        result["reference_interval"] = reference_interval.strip()
    return result


def _build_document_details(
    selected_by_page: list[
        tuple[dict[str, tuple[dict[str, Any], bool, float]], int, float]
    ],
) -> list[dict[str, Any]]:
    details: dict[tuple[str, str], dict[str, Any]] = {}
    for page_fields, page_number, _ in selected_by_page:
        for code, (field, _, _) in page_fields.items():
            if field.get("documentDetail") is not True:
                continue
            value = field.get("value")
            field_name = field.get("fieldName")
            detail_code = (
                code[len("DOCUMENT_DETAIL_") :]
                if code.startswith("DOCUMENT_DETAIL_")
                else code
            )
            if value is None or not isinstance(field_name, str) or not field_name.strip():
                continue
            value_text = str(value).strip()
            key = (detail_code, _normalized(value_text))
            detail = {
                "field_code": detail_code,
                "field_name": field_name.strip(),
                "value": value_text,
                "page_number": page_number,
                "source_text": (
                    field.get("sourceText")
                    if isinstance(field.get("sourceText"), str)
                    else ""
                ),
                "confidence": field.get("confidence"),
            }
            current = details.get(key)
            confidence = field.get("confidence")
            current_confidence = current.get("confidence") if current else None
            if current is None or (
                isinstance(confidence, (int, float))
                and not isinstance(confidence, bool)
                and (
                    not isinstance(current_confidence, (int, float))
                    or confidence > current_confidence
                )
            ):
                details[key] = detail
    return list(details.values())


def _build_record_fields(
    selected_by_page: list[
        tuple[dict[str, tuple[dict[str, Any], bool, float]], int, float]
    ],
    master: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    master_fields = {
        field["fieldCode"]: field
        for field in master["fields"]
        if isinstance(field, dict) and isinstance(field.get("fieldCode"), str)
    }
    master_fields_by_normalized_code = {
        _normalized(code): field for code, field in master_fields.items()
    }
    extracted: dict[str, dict[str, Any]] = {}
    unknown_fields: dict[tuple[str, str, str], dict[str, Any]] = {}

    for page_fields, page_number, quality_score in selected_by_page:
        for code, (field, reads_match, read_score) in page_fields.items():
            master_field = master_fields.get(code) or master_fields_by_normalized_code.get(
                _normalized(code)
            )
            if master_field is None:
                if field.get("unverified") is not True:
                    continue
                field_name = field.get("fieldName")
                value = field.get("value")
                if not isinstance(field_name, str) or value is None:
                    continue
                unit = field.get("unit")
                field_value = str(value)
                if isinstance(unit, str) and unit:
                    field_value = f"{field_value} {unit}"
                field_code = _unverified_source_field_code(
                    field.get("fieldCode"), field_name
                )
                key = (field_code, field_name, field_value)
                recognized_names = field.get("recognizedNames")
                if not isinstance(recognized_names, list):
                    recognized_names = []
                reference_interval = field.get(
                    "referenceInterval", field.get("reference_interval")
                )
                unknown = {
                    "field_code": field_code,
                    "field_name": field_name,
                    "field_value": field_value,
                    "value": value,
                    "data_type": str(field.get("dataType") or "STRING").upper(),
                    "recognized_names": [
                        name for name in recognized_names if isinstance(name, str)
                    ],
                    "unit": unit if isinstance(unit, str) else "",
                    "page_number": page_number,
                    "confidence": field.get("confidence"),
                    "added_to_master": False,
                    "label_in_source": _label_in_source_text(
                        [field_name, *recognized_names], field.get("sourceText")
                    ),
                    "suggested_names": _clean_suggestions(
                        field.get("suggestedNames"),
                        [field_name, *recognized_names],
                        _normalized,
                    ),
                    "suggested_units": _clean_suggestions(
                        field.get("suggestedUnits"),
                        [unit],
                        lambda text: text,
                        accept=lambda text: _canonical_unit(text)
                        == _canonical_unit(unit),
                    )
                    if isinstance(unit, str) and unit.strip()
                    else [],
                }
                if isinstance(reference_interval, str) and reference_interval.strip():
                    unknown["reference_interval"] = reference_interval.strip()
                unknown_fields[key] = unknown
                continue

            model_code = field.get("fieldCode")
            if (
                not isinstance(model_code, str)
                or _normalized(model_code) != _normalized(master_field["fieldCode"])
            ):
                continue
            enriched = dict(field)
            enriched["pageNumber"] = page_number
            record_field = _validate_field(
                enriched,
                master_field,
                reads_match=reads_match,
                read_score=read_score,
                quality_score=quality_score,
            )
            master_code = master_field["fieldCode"]
            current = extracted.get(master_code)
            if current is None:
                extracted[master_code] = record_field
                continue

            current_valid = current["validation"]["current_status"] == "VALID"
            candidate_valid = record_field["validation"]["current_status"] == "VALID"
            if candidate_valid and not current_valid and not current.get(
                "page_conflict"
            ):
                extracted[master_code] = record_field
            elif candidate_valid and (
                current["extracted_value"] != record_field["extracted_value"]
            ):
                # Only two readings that each pass validation can conflict; a
                # candidate that failed validation (for example a different test
                # that shares a label word) must not override a good one.
                current["validation"]["current_status"] = "INVALID"
                current["page_conflict"] = True
                current.setdefault("conflicting_values", []).append(
                    {
                        "page_number": record_field["page_number"],
                        "value": record_field["extracted_value"],
                    }
                )

    extracted_fields = list(extracted.values())
    other_fields = _filter_duplicate_unverified_fields(
        extracted_fields,
        list(unknown_fields.values()),
        master,
    )
    return extracted_fields, other_fields


def _load_prompt() -> dict[str, Any]:
    prompt_path = BACKEND_ROOT / "app" / "prompts" / "blood_report_extraction.json"
    try:
        return json.loads(prompt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ModelServiceError("The extraction prompt file could not be loaded.") from exc


def process_extraction_job(job_id: str, database: Database) -> None:
    job = get_job(database, job_id)
    if job is None:
        raise FileNotFoundError("Extraction job was not found.")
    update_job(database, job_id, status="running", error_message=None)

    try:
        ensure_within_page_limit(int(job.get("page_count") or 0))
        if job.get("gridfs_id"):
            file_store = DocumentFileStore(database)
            stored = file_store.read(job["gridfs_id"])
            if stored is None:
                raise ModelServiceError("The uploaded file is no longer available in GridFS.")
            with tempfile.TemporaryDirectory(prefix="profserv-extract-") as directory:
                document_path = Path(directory) / (
                    "document" + Path(job["file_name"]).suffix.lower()
                )
                document_path.write_bytes(stored[0])
                _process_extraction_file(job_id, job, database, document_path)
        else:
            document_path = Path(job["stored_path"])
            _process_extraction_file(job_id, job, database, document_path)
    except (IntakeError, ModelServiceError) as exc:
        update_job(database, job_id, status="failed", error_message=str(exc))
    except (PyMongoError, OSError, ValueError) as exc:
        logger.error(
            "Extraction job %s failed (%s).",
            job_id,
            type(exc).__name__,
        )
        update_job(
            database,
            job_id,
            status="failed",
            error_message="Extraction could not be saved or processed. Check backend configuration and logs.",
        )


def _process_extraction_file(
    job_id: str, job: dict[str, Any], database: Database, document_path: Path
) -> None:
    master = database.document_masters.find_one(
        {
            "_id": ObjectId(job["master_id"]),
            "isActive": True,
            "isDeleted": False,
        }
    )
    if master is None:
        raise ModelServiceError("The selected document master is not active.")

    prompt = _load_prompt()
    pages_count = job["page_count"]
    page_results: list[
        tuple[dict[str, tuple[dict[str, Any], bool, float]], int, float]
    ] = []
    with OpenRouterClient(database) as client:
        pages = iter_document_pages(document_path, job["content_type"])
        if settings.verification_mode == "DUAL_READ":
            for page in pages:
                first, second, third = _read_page(
                    client,
                    prompt,
                    master,
                    page,
                    pages_count,
                    job["file_name"],
                    job_id,
                )
                page_results.append(
                    (
                        _selected_reads(first, second, third),
                        page.page_number,
                        page.quality_score,
                    )
                )
                update_job(
                    database,
                    job_id,
                    pages_completed=page.page_number,
                    status="running",
                )
        else:
            fields_by_page: dict[int, dict[str, dict[str, Any]]] = {}
            page_quality: dict[int, float] = {}
            missing_codes_by_page: dict[int, set[str]] = {}
            batches = iter(_page_batches(pages))
            completed_pages: set[int] = set()
            with ThreadPoolExecutor(max_workers=2) as executor:
                pending: dict[
                    Future[dict[int, dict[str, dict[str, Any]]]],
                    list[PageImage],
                ] = {}

                def submit_batch(batch: list[PageImage]) -> None:
                    future = executor.submit(
                        _read_batch,
                        client,
                        prompt,
                        master,
                        batch,
                        pages_count,
                        job["file_name"],
                        job_id,
                    )
                    pending[future] = batch

                for _ in range(2):
                    batch = next(batches, None)
                    if batch is not None:
                        submit_batch(batch)

                while pending:
                    completed, _ = wait(
                        pending,
                        return_when=FIRST_COMPLETED,
                    )
                    for future in completed:
                        batch = pending.pop(future)
                        batch_fields = future.result()
                        for page in batch:
                            fields_by_page[page.page_number] = batch_fields[
                                page.page_number
                            ]
                            page_quality[page.page_number] = page.quality_score
                            missing = _master_candidates_on_page(
                                page.text, master
                            ) - batch_fields[page.page_number].keys()
                            if missing:
                                missing_codes_by_page[page.page_number] = missing
                            completed_pages.add(page.page_number)
                        update_job(
                            database,
                            job_id,
                            pages_completed=len(completed_pages),
                            status="running",
                        )

                        next_batch = next(batches, None)
                        if next_batch is not None:
                            submit_batch(next_batch)
            _recheck_missing_text_candidates(
                client,
                prompt,
                master,
                iter_document_pages(document_path, job["content_type"]),
                missing_codes_by_page,
                fields_by_page,
                pages_count,
                job["file_name"],
                job_id,
            )
            for page_number in sorted(fields_by_page):
                page_results.append(
                    (
                        _selected_reads(
                            fields_by_page[page_number],
                            {},
                            {},
                            single_read=True,
                        ),
                        page_number,
                        page_quality[page_number],
                    )
                )

    document_details = _build_document_details(page_results)
    extracted_fields, others = _build_record_fields(page_results, master)
    if settings.judge_enabled and (extracted_fields or others):
        with OpenRouterClient(database) as judge_client:
            judge_extracted_fields(
                judge_client,
                master,
                extracted_fields,
                iter_document_pages(document_path, job["content_type"]),
                pages_count,
                job["file_name"],
                job_id,
                other_fields=others,
            )
    mark_inferred_names(extracted_fields, others)
    record_id = ObjectId()
    now = datetime.now(timezone.utc)
    file_store = DocumentFileStore(database) if job.get("gridfs_id") else None
    document_file = {
        "file_name": job["file_name"],
        "file_url": (
            file_store.make_url(job["gridfs_id"])
            if file_store
            else f"local://uploads/{document_path.name}"
        ),
        "file_type": job["content_type"],
        "file_size": job["file_size"],
    }
    if job.get("gridfs_id"):
        document_file["gridfs_id"] = ObjectId(job["gridfs_id"])
    record = {
        "_id": record_id,
        "organization_id": ObjectId(job["organization_id"]),
        "entity_type": job["entity_type"],
        "entity_id": ObjectId(job["entity_id"]),
        "master_id": ObjectId(job["master_id"]),
        "document_file": document_file,
        "extracted_field": extracted_fields,
        "document_details": document_details,
        "review": {"current_status": "IN_REVIEW", "history": []},
        "others": others,
        "is_deleted": False,
        "created_by": _SYSTEM_ACTOR_ID,
        "created_at": now,
        "updated_by": _SYSTEM_ACTOR_ID,
        "updated_at": now,
    }
    database.document_records.insert_one(record)
    update_job(
        database,
        job_id,
        status="completed",
        extraction_id=str(record_id),
        pages_completed=pages_count,
    )



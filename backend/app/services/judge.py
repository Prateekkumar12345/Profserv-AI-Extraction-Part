import json
import logging
import re
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Any, Iterator

from app.core.config import BACKEND_ROOT, settings
from app.modules.intake.document_files import PageImage
from app.services.openrouter import ModelServiceError, OpenRouterClient

logger = logging.getLogger(__name__)

_MAX_CONCURRENT_JUDGE_CALLS = 2
_INVALID_CONFIDENCE_CAP = 0.49


def _normalized(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.casefold())


def _load_judge_prompt() -> dict[str, Any]:
    prompt_path = BACKEND_ROOT / "app" / "prompts" / "field_judge.json"
    try:
        return json.loads(prompt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ModelServiceError("The judge prompt file could not be loaded.") from exc


def _judge_payload(
    field: dict[str, Any], master_field: dict[str, Any]
) -> dict[str, Any]:
    expected_units: list[str] = []
    unit_config = master_field.get("unit")
    if isinstance(unit_config, dict):
        expected_units = [
            unit
            for unit in (
                unit_config.get("standardUnit"),
                *(unit_config.get("acceptedUnits") or []),
            )
            if isinstance(unit, str) and unit
        ]
    return {
        "kind": "MASTER",
        "fieldCode": field["field_code"],
        "fieldName": master_field.get("fieldName") or field["field_code"],
        "recognizedNames": master_field.get("recognizedNames") or [],
        "labelUsedByExtractor": field.get("field_name"),
        "dataType": field.get("data_type") or master_field.get("dataType"),
        "expectedUnits": expected_units,
        "extractedValue": field.get("extracted_value"),
        "extractedUnit": field.get("unit") or "",
    }


def _unmatched_payload(other: dict[str, Any]) -> dict[str, Any]:
    unit = other.get("unit")
    return {
        "kind": "UNMATCHED",
        "fieldCode": other["field_code"],
        "fieldName": other.get("field_name") or other["field_code"],
        "recognizedNames": other.get("recognized_names") or [],
        "labelUsedByExtractor": other.get("field_name"),
        "dataType": other.get("data_type"),
        "expectedUnits": [unit] if isinstance(unit, str) and unit else [],
        "extractedValue": other.get("value"),
        "extractedUnit": unit if isinstance(unit, str) else "",
    }


def _judge_user_prompt(
    prompt: dict[str, Any],
    payload: list[dict[str, Any]],
    file_name: str,
    page_number: int,
    page_count: int,
) -> str:
    replacements = {
        "{{fileName}}": file_name,
        "{{pageNumber}}": str(page_number),
        "{{pageCount}}": str(page_count),
        "{{fields}}": json.dumps(payload, ensure_ascii=False),
    }
    user_prompt = prompt["taskInstructions"]
    for placeholder, value in replacements.items():
        user_prompt = user_prompt.replace(placeholder, value)
    return user_prompt


def _apply_verdict(field: dict[str, Any], verdict: dict[str, Any]) -> None:
    matches_source = (
        verdict["evidenceFound"]
        and verdict["fieldMappingCorrect"]
        and verdict["valueMatches"]
    )
    valid = matches_source and not field.get("page_conflict")

    confidence = round(verdict["confidenceScore"] / 100, 2)
    if not valid:
        confidence = min(confidence, _INVALID_CONFIDENCE_CAP)

    field["confidence"] = confidence
    field["validation"]["current_status"] = "VALID" if valid else "INVALID"
    field["judge"] = {
        "status": "JUDGED",
        "model": settings.judge_model,
        "decision": "ACCEPT" if matches_source else "REJECT",
        "evidence_found": verdict["evidenceFound"],
        "field_mapping_correct": verdict["fieldMappingCorrect"],
        "value_matches": verdict["valueMatches"],
        "unit_matches": verdict["unitMatches"],
        "observed_value": verdict["observedValue"],
        "confidence_score": verdict["confidenceScore"],
        "reason": verdict["reason"],
        "label_printed": verdict.get("labelPrinted"),
    }


def _mark_unjudged(field: dict[str, Any], reason: str) -> None:
    field["judge"] = {
        "status": "UNAVAILABLE",
        "model": settings.judge_model,
        "reason": reason,
    }


def _apply_page_verdicts(
    page_fields: list[dict[str, Any]],
    verdicts: list[dict[str, Any]],
    page_unmatched: list[dict[str, Any]] | None = None,
) -> None:
    verdicts_by_code: dict[str, dict[str, Any]] = {}
    for verdict in verdicts:
        verdicts_by_code.setdefault(_normalized(verdict["fieldCode"]), verdict)
    for field in page_fields:
        verdict = verdicts_by_code.get(_normalized(field["field_code"]))
        if verdict is None:
            _mark_unjudged(field, "The judge did not return a verdict for this field.")
        else:
            _apply_verdict(field, verdict)
    for other in page_unmatched or []:
        verdict = verdicts_by_code.get(_normalized(other["field_code"]))
        if verdict is not None and verdict.get("labelPrinted") is not None:
            other["judge"] = {
                "status": "JUDGED",
                "model": settings.judge_model,
                "label_printed": verdict["labelPrinted"],
            }


def judge_extracted_fields(
    client: OpenRouterClient,
    master: dict[str, Any],
    extracted_fields: list[dict[str, Any]],
    pages: Iterator[PageImage],
    page_count: int,
    file_name: str,
    job_id: str,
    other_fields: list[dict[str, Any]] | None = None,
) -> None:
    """Check every extracted field against its original page with a second LLM.

    The judge's confidence replaces the pipeline confidence and its verdict sets
    the field's validation status. Fields the judge could not check keep the
    pipeline's own result and are flagged ``judge.status == "UNAVAILABLE"``.
    """
    fields_by_page: dict[int, list[dict[str, Any]]] = {}
    for field in extracted_fields:
        fields_by_page.setdefault(int(field.get("page_number", 1)), []).append(field)
    unmatched_by_page: dict[int, list[dict[str, Any]]] = {}
    for other in other_fields or []:
        unmatched_by_page.setdefault(int(other.get("page_number", 1)), []).append(other)
    if not fields_by_page and not unmatched_by_page:
        return

    prompt = _load_judge_prompt()
    master_fields = {
        field["fieldCode"]: field
        for field in master.get("fields", [])
        if isinstance(field, dict) and isinstance(field.get("fieldCode"), str)
    }

    def judge_page(
        page: PageImage,
        page_fields: list[dict[str, Any]],
        page_unmatched: list[dict[str, Any]],
    ):
        payload = [
            *(
                _judge_payload(field, master_fields.get(field["field_code"], {}))
                for field in page_fields
            ),
            *(_unmatched_payload(other) for other in page_unmatched),
        ]
        return client.judge(
            system_prompt=prompt["systemRole"],
            user_prompt=_judge_user_prompt(
                prompt, payload, file_name, page.page_number, page_count
            ),
            page_number=page.page_number,
            page_image=page.image,
            page_text=page.text,
            job_id=job_id,
            file_name=file_name,
            page_count=page_count,
        )

    pending: dict[
        Future[list[dict[str, Any]]],
        tuple[int, list[dict[str, Any]], list[dict[str, Any]]],
    ] = {}

    def collect(return_when: str) -> None:
        completed, _ = wait(pending, return_when=return_when)
        for future in completed:
            page_number, page_fields, page_unmatched = pending.pop(future)
            try:
                verdicts = future.result()
            except ModelServiceError as exc:
                logger.warning(
                    "Judge could not verify page %s of job %s.", page_number, job_id
                )
                for field in page_fields:
                    _mark_unjudged(field, str(exc))
                continue
            _apply_page_verdicts(page_fields, verdicts, page_unmatched)

    with ThreadPoolExecutor(max_workers=_MAX_CONCURRENT_JUDGE_CALLS) as executor:
        for page in pages:
            page_fields = fields_by_page.get(page.page_number, [])
            page_unmatched = unmatched_by_page.get(page.page_number, [])
            if not page_fields and not page_unmatched:
                continue
            pending[
                executor.submit(judge_page, page, page_fields, page_unmatched)
            ] = (page.page_number, page_fields, page_unmatched)
            if len(pending) >= _MAX_CONCURRENT_JUDGE_CALLS:
                collect(FIRST_COMPLETED)
        while pending:
            collect(FIRST_COMPLETED)

    for field in extracted_fields:
        if "judge" not in field:
            _mark_unjudged(field, "The source page was not available to the judge.")


def _is_result_field(field: dict[str, Any]) -> bool:
    """Lab results, not letterhead-style details such as the laboratory name."""
    return (
        field.get("data_type") != "STRING"
        or bool(field.get("unit"))
        or bool(field.get("reference_interval"))
    )


def mark_inferred_names(
    extracted_fields: list[dict[str, Any]],
    other_fields: list[dict[str, Any]],
) -> None:
    """Flag results whose test name was not seen on the page.

    The judge looks at the page image, so its answer decides whether the name was
    printed. Only when the judge gave no answer does the check against the text the
    extractor quoted decide. When the name was not seen, the AI worked it out from
    the value, unit, reference-range wording or the master list, so the reviewer
    should cross-check the document.
    """
    for field in extracted_fields:
        in_source = field.pop("label_in_source", True)
        if _is_result_field(field):
            _flag_if_inferred(field, in_source)
    for other in other_fields:
        _flag_if_inferred(other, other.pop("label_in_source", True))


def _flag_if_inferred(item: dict[str, Any], in_source: bool) -> None:
    printed = (item.get("judge") or {}).get("label_printed")
    if printed is False:
        reason = "judge"
    elif printed is None and in_source is False:
        reason = "source_text"
    else:
        return
    item["name_inferred"] = True
    item["name_inferred_by"] = [reason]

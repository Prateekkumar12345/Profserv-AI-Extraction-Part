import base64
import json
import math
import re
import time
from datetime import datetime, timezone
from typing import Any

from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI
from pymongo.database import Database

from app.core.config import settings
from app.services.usage_ledger import append_usage


class ModelServiceError(RuntimeError):
    pass


_VERDICT_FLAGS = (
    "evidenceFound",
    "fieldMappingCorrect",
    "valueMatches",
    "unitMatches",
)


def _normalized_verdict(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    field_code = raw.get("fieldCode")
    score = raw.get("confidenceScore")
    if (
        not isinstance(field_code, str)
        or not field_code.strip()
        or any(not isinstance(raw.get(flag), bool) for flag in _VERDICT_FLAGS)
        or isinstance(score, bool)
        or not isinstance(score, (int, float))
        or not math.isfinite(score)
        or not 0 <= score <= 100
    ):
        return None
    observed = raw.get("observedValue")
    reason = raw.get("reason")
    return {
        "fieldCode": field_code.strip(),
        **{flag: raw[flag] for flag in _VERDICT_FLAGS},
        "observedValue": None if observed is None else str(observed),
        "confidenceScore": score,
        "reason": reason.strip() if isinstance(reason, str) else "",
        "labelPrinted": (
            raw["labelPrinted"] if isinstance(raw.get("labelPrinted"), bool) else None
        ),
    }


class OpenRouterClient:
    def __init__(self, database: Database) -> None:
        self._database = database
        if not settings.openrouter_api_key or settings.openrouter_api_key.startswith(
            "replace-with-"
        ):
            raise ModelServiceError("Configure OPENROUTER_API_KEY in backend/.env.")
        if not settings.openrouter_data_processing_approved:
            raise ModelServiceError(
                "OpenRouter processing is disabled until data processing is approved."
            )
        self._client = OpenAI(
            api_key=settings.openrouter_api_key,
            base_url=settings.openrouter_base_url,
            timeout=settings.openrouter_timeout_seconds,
            max_retries=0,
        )

    def __enter__(self) -> "OpenRouterClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _record_usage(
        self,
        response: Any,
        *,
        started_at: float,
        model: str,
        input_cost_per_million: float,
        output_cost_per_million: float,
        job_id: str,
        file_name: str,
        page_count: int,
        page_numbers: list[int],
        read_type: str,
    ) -> None:
        elapsed_ms = round((time.perf_counter() - started_at) * 1000)
        usage = response.usage.model_dump() if response.usage else {}
        if "prompt_tokens" not in usage or "completion_tokens" not in usage:
            raise ModelServiceError(
                "OpenRouter did not return token usage for this request."
            )
        input_tokens = int(usage["prompt_tokens"])
        output_tokens = int(usage["completion_tokens"])
        provider_cost = usage.get("cost")
        if provider_cost is None:
            cost_details = usage.get("cost_details") or {}
            provider_cost = cost_details.get("total_cost")
        try:
            reported_cost = float(provider_cost)
        except (TypeError, ValueError):
            reported_cost = math.nan
        if math.isfinite(reported_cost):
            cost_usd = reported_cost
            cost_source = "openrouter"
        else:
            cost_usd = (
                input_tokens * input_cost_per_million
                + output_tokens * output_cost_per_million
            ) / 1_000_000
            cost_source = "estimated"

        append_usage(
            self._database,
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "job_id": job_id,
                "file_name": file_name,
                "page_count": page_count,
                "page_numbers": page_numbers,
                "read_type": read_type,
                "model": model,
                "generation_id": response.id,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": round(cost_usd, 10),
                "cost_source": cost_source,
                "latency_ms": elapsed_ms,
            },
        )

    def judge(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        page_number: int,
        page_image: bytes,
        page_text: str = "",
        job_id: str,
        file_name: str,
        page_count: int,
    ) -> list[dict[str, Any]]:
        image_url = "data:image/png;base64," + base64.b64encode(page_image).decode(
            "ascii"
        )
        evidence: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": f"The following image is page {page_number} of {page_count}.",
            }
        ]
        text = page_text.strip()
        if text:
            evidence.append(
                {
                    "type": "text",
                    "text": (
                        f"Selectable PDF text for page {page_number} "
                        "(supporting evidence only; the page image is the source):\n"
                        f"{text}"
                    ),
                }
            )
        evidence.append(
            {"type": "image_url", "image_url": {"url": image_url, "detail": "high"}}
        )

        extra_body: dict[str, Any] = {"usage": {"include": True}}
        if settings.judge_reasoning_effort:
            extra_body["reasoning"] = {"effort": settings.judge_reasoning_effort}

        verdicts: list[dict[str, Any]] = []
        for attempt in range(2):
            prompt = user_prompt
            if attempt:
                prompt += (
                    "\nYour previous response did not follow the required JSON "
                    'shape. Return {"verdicts": [...]} with one verdict per field, '
                    "including every required key."
                )
            started_at = time.perf_counter()
            try:
                response = self._client.chat.completions.create(
                    model=settings.judge_model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {
                            "role": "user",
                            "content": [{"type": "text", "text": prompt}, *evidence],
                        },
                    ],
                    temperature=0,
                    max_tokens=8192,
                    response_format={"type": "json_object"},
                    extra_body=extra_body,
                )
            except (APIConnectionError, APITimeoutError, APIStatusError) as exc:
                raise ModelServiceError(
                    "OpenRouter could not complete the judge request. "
                    "Check the judge model and API configuration."
                ) from exc

            self._record_usage(
                response,
                started_at=started_at,
                model=settings.judge_model,
                input_cost_per_million=settings.judge_input_cost_per_million,
                output_cost_per_million=settings.judge_output_cost_per_million,
                job_id=job_id,
                file_name=file_name,
                page_count=page_count,
                page_numbers=[page_number],
                read_type="judge",
            )

            try:
                parsed = json.loads(response.choices[0].message.content or "")
            except json.JSONDecodeError:
                continue
            raw_verdicts = parsed.get("verdicts") if isinstance(parsed, dict) else None
            if not isinstance(raw_verdicts, list):
                continue
            verdicts = [
                verdict
                for raw in raw_verdicts
                if (verdict := _normalized_verdict(raw)) is not None
            ]
            if verdicts:
                return verdicts

        if not verdicts:
            raise ModelServiceError("OpenRouter returned an invalid judge response.")
        return verdicts

    def extract(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        page_images: list[tuple[int, bytes]],
        page_texts: dict[int, str] | None = None,
        job_id: str,
        file_name: str,
        page_count: int,
        read_type: str,
    ) -> list[dict[str, Any]]:
        if not page_images:
            raise ValueError("At least one page image is required for extraction.")
        page_numbers = [page_number for page_number, _ in page_images]
        if len(set(page_numbers)) != len(page_numbers):
            raise ValueError("Page numbers must be unique within an extraction call.")

        content: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        for page_number, image in page_images:
            image_url = "data:image/png;base64," + base64.b64encode(image).decode(
                "ascii"
            )
            content.extend(
                [
                    {
                        "type": "text",
                        "text": f"The following image is page {page_number} of {page_count}.",
                    },
                ]
            )
            text = (page_texts or {}).get(page_number, "").strip()
            if text:
                content.append(
                    {
                        "type": "text",
                        "text": (
                            f"Selectable PDF text for page {page_number} "
                            "(supporting evidence only; confirm against the page image):\n"
                            f"{text}"
                        ),
                    }
                )
            content.append(
                {
                        "type": "image_url",
                        "image_url": {"url": image_url, "detail": "high"},
                }
            )

        for attempt in range(2):
            prompt = user_prompt
            if attempt:
                prompt += (
                    "\nYour previous response did not follow the required JSON "
                    "shape, or a field was missing a valid pageNumber. Return the "
                    "required fields and documentDetails arrays and include a "
                    "valid pageNumber for every returned item."
                )
            started_at = time.perf_counter()
            try:
                response = self._client.chat.completions.create(
                    model=settings.openrouter_model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                *content[1:],
                            ],
                        },
                    ],
                    temperature=0,
                    max_tokens=8192,
                    response_format={"type": "json_object"},
                    extra_body={"usage": {"include": True}},
                )
            except (APIConnectionError, APITimeoutError, APIStatusError) as exc:
                raise ModelServiceError(
                    "OpenRouter could not complete the extraction request. "
                    "Check the model and API configuration, then retry."
                ) from exc

            self._record_usage(
                response,
                started_at=started_at,
                model=settings.openrouter_model,
                input_cost_per_million=settings.openrouter_input_cost_per_million,
                output_cost_per_million=settings.openrouter_output_cost_per_million,
                job_id=job_id,
                file_name=file_name,
                page_count=page_count,
                page_numbers=page_numbers,
                read_type=read_type,
            )

            message_content = response.choices[0].message.content
            try:
                parsed = json.loads(message_content or "")
            except json.JSONDecodeError:
                if attempt == 0:
                    continue
                raise ModelServiceError(
                    "OpenRouter returned invalid JSON after a repair attempt."
                ) from None
            fields = parsed.get("fields") if isinstance(parsed, dict) else None
            document_details = (
                parsed.get("documentDetails") if isinstance(parsed, dict) else None
            )
            if not isinstance(fields, list) or not all(
                isinstance(field, dict) for field in fields
            ) or not isinstance(document_details, list) or not all(
                isinstance(detail, dict) for detail in document_details
            ):
                if attempt == 0:
                    continue
                raise ModelServiceError(
                    "OpenRouter returned an invalid extraction response."
                )
            normalized_details = []
            details_valid = True
            for detail in document_details:
                field_name = detail.get("fieldName")
                value = detail.get("value")
                source_text = detail.get("sourceText")
                confidence = detail.get("confidence")
                if (
                    not isinstance(field_name, str)
                    or not field_name.strip()
                    or value is None
                    or isinstance(value, (dict, list))
                    or not isinstance(source_text, str)
                    or not source_text.strip()
                    or isinstance(confidence, bool)
                    or not isinstance(confidence, (int, float))
                    or not math.isfinite(confidence)
                    or not 0 <= confidence <= 1
                ):
                    details_valid = False
                    break
                source_code = detail.get("fieldCode") or field_name
                detail_code = re.sub(
                    r"[^A-Z0-9]+", "_", str(source_code).strip().upper()
                ).strip("_")
                if not detail_code:
                    details_valid = False
                    break
                normalized_details.append(
                    {
                        **detail,
                        "fieldCode": f"DOCUMENT_DETAIL_{detail_code}",
                        "documentDetail": True,
                        "unverified": False,
                    }
                )
            if not details_valid:
                if attempt == 0:
                    continue
                raise ModelServiceError(
                    "OpenRouter returned invalid document details."
                )
            fields = fields + normalized_details
            valid_page_numbers = all(
                isinstance(field.get("pageNumber"), int)
                and not isinstance(field.get("pageNumber"), bool)
                and field["pageNumber"] in page_numbers
                for field in fields
            )
            if valid_page_numbers:
                return fields
            if attempt == 1:
                raise ModelServiceError(
                    "OpenRouter returned fields without valid page numbers."
                )

        raise ModelServiceError("OpenRouter returned an invalid extraction response.")

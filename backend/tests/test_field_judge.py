import json
from types import SimpleNamespace

import pytest

from app.modules.intake.document_files import PageImage
from app.services import judge, openrouter
from app.services.openrouter import ModelServiceError

_MASTER = {
    "fields": [
        {
            "fieldCode": "HAEMOGLOBIN",
            "fieldName": "Haemoglobin",
            "dataType": "NUMBER",
            "recognizedNames": ["Hb", "Hemoglobin"],
            "unit": {"standardUnit": "g/dL", "acceptedUnits": ["gm/dL"]},
        },
        {
            "fieldCode": "WBC",
            "fieldName": "WBC Count",
            "dataType": "NUMBER",
            "recognizedNames": ["WBC"],
            "unit": {"standardUnit": "/uL", "acceptedUnits": []},
        },
    ]
}


def _field(code: str, value, page: int = 1, **extra) -> dict:
    return {
        "field_code": code,
        "field_name": code.title(),
        "extracted_value": value,
        "unit": "g/dL",
        "data_type": "NUMBER",
        "page_number": page,
        "confidence": 0.7,
        "validation": {"current_status": "INVALID", "history": []},
        **extra,
    }


def _verdict(code: str, **overrides) -> dict:
    return {
        "fieldCode": code,
        "evidenceFound": True,
        "fieldMappingCorrect": True,
        "valueMatches": True,
        "unitMatches": True,
        "observedValue": "13.2",
        "confidenceScore": 97,
        "reason": "Printed row matches.",
        **overrides,
    }


class FakeJudgeClient:
    def __init__(self, verdicts_by_page=None, error: Exception | None = None):
        self.verdicts_by_page = verdicts_by_page or {}
        self.error = error
        self.calls: list[dict] = []

    def judge(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.verdicts_by_page[kwargs["page_number"]]


@pytest.fixture(autouse=True)
def judge_settings(monkeypatch):
    monkeypatch.setattr(
        judge, "settings", SimpleNamespace(judge_model="judge/test-model")
    )


def _pages(*numbers: int):
    return iter(
        PageImage(page_number=number, image=b"png", quality_score=0.5, text="")
        for number in numbers
    )


def test_judge_sets_valid_status_and_confidence_when_value_matches_source() -> None:
    fields = [_field("HAEMOGLOBIN", 13.2)]
    client = FakeJudgeClient({1: [_verdict("HAEMOGLOBIN")]})

    judge.judge_extracted_fields(
        client, _MASTER, fields, _pages(1), 1, "report.pdf", "job-1"
    )

    assert fields[0]["validation"]["current_status"] == "VALID"
    assert fields[0]["confidence"] == 0.97
    assert fields[0]["judge"]["decision"] == "ACCEPT"
    assert fields[0]["judge"]["model"] == "judge/test-model"
    assert fields[0]["judge"]["observed_value"] == "13.2"


def test_judge_marks_field_invalid_and_caps_confidence_on_value_mismatch() -> None:
    fields = [_field("HAEMOGLOBIN", 31.2, validation={"current_status": "VALID", "history": []})]
    client = FakeJudgeClient(
        {
            1: [
                _verdict(
                    "HAEMOGLOBIN",
                    valueMatches=False,
                    observedValue="13.2",
                    confidenceScore=95,
                    reason="Page prints 13.2.",
                )
            ]
        }
    )

    judge.judge_extracted_fields(
        client, _MASTER, fields, _pages(1), 1, "report.pdf", "job-1"
    )

    assert fields[0]["validation"]["current_status"] == "INVALID"
    assert fields[0]["confidence"] == 0.49
    assert fields[0]["judge"]["decision"] == "REJECT"
    assert fields[0]["judge"]["confidence_score"] == 95
    assert fields[0]["judge"]["value_matches"] is False


@pytest.mark.parametrize("flag", ["evidenceFound", "fieldMappingCorrect"])
def test_judge_rejects_unsupported_or_misaligned_fields(flag) -> None:
    fields = [_field("HAEMOGLOBIN", 13.2)]
    client = FakeJudgeClient({1: [_verdict("HAEMOGLOBIN", **{flag: False})]})

    judge.judge_extracted_fields(
        client, _MASTER, fields, _pages(1), 1, "report.pdf", "job-1"
    )

    assert fields[0]["validation"]["current_status"] == "INVALID"


def test_unit_mismatch_does_not_change_validation_status() -> None:
    fields = [_field("HAEMOGLOBIN", 13.2)]
    client = FakeJudgeClient({1: [_verdict("HAEMOGLOBIN", unitMatches=False)]})

    judge.judge_extracted_fields(
        client, _MASTER, fields, _pages(1), 1, "report.pdf", "job-1"
    )

    assert fields[0]["validation"]["current_status"] == "VALID"
    assert fields[0]["judge"]["unit_matches"] is False


def test_judge_keeps_page_conflicts_invalid() -> None:
    fields = [_field("HAEMOGLOBIN", 13.2, page_conflict=True)]
    client = FakeJudgeClient({1: [_verdict("HAEMOGLOBIN")]})

    judge.judge_extracted_fields(
        client, _MASTER, fields, _pages(1), 1, "report.pdf", "job-1"
    )

    assert fields[0]["validation"]["current_status"] == "INVALID"
    assert fields[0]["confidence"] == 0.49
    assert fields[0]["page_conflict"] is True
    assert fields[0]["judge"]["decision"] == "ACCEPT"
    assert fields[0]["judge"]["reason"] == "Printed row matches."


def test_judge_gets_one_call_per_page_with_only_that_pages_fields() -> None:
    fields = [
        _field("HAEMOGLOBIN", 13.2, page=1),
        _field("WBC", 7500, page=2, unit="/uL"),
    ]
    client = FakeJudgeClient(
        {1: [_verdict("HAEMOGLOBIN")], 2: [_verdict("WBC", observedValue="7500")]}
    )

    judge.judge_extracted_fields(
        client, _MASTER, fields, _pages(1, 2), 2, "report.pdf", "job-1"
    )

    assert sorted(call["page_number"] for call in client.calls) == [1, 2]
    by_page = {call["page_number"]: call for call in client.calls}
    assert "HAEMOGLOBIN" in by_page[1]["user_prompt"]
    assert "WBC" not in by_page[1]["user_prompt"]
    assert "WBC" in by_page[2]["user_prompt"]
    assert by_page[1]["page_image"] == b"png"
    assert all(field["judge"]["status"] == "JUDGED" for field in fields)


def test_judge_prompt_hides_extractor_confidence_and_status() -> None:
    fields = [_field("HAEMOGLOBIN", 13.2)]
    client = FakeJudgeClient({1: [_verdict("HAEMOGLOBIN")]})

    judge.judge_extracted_fields(
        client, _MASTER, fields, _pages(1), 1, "report.pdf", "job-1"
    )

    prompt = client.calls[0]["user_prompt"]
    assert "0.7" not in prompt
    assert "INVALID" not in prompt
    assert '"extractedValue": 13.2' in prompt
    assert '"expectedUnits": ["g/dL", "gm/dL"]' in prompt


def test_judge_failure_keeps_pipeline_result_and_flags_field_unavailable() -> None:
    fields = [_field("HAEMOGLOBIN", 13.2)]
    client = FakeJudgeClient(error=ModelServiceError("judge offline"))

    judge.judge_extracted_fields(
        client, _MASTER, fields, _pages(1), 1, "report.pdf", "job-1"
    )

    assert fields[0]["confidence"] == 0.7
    assert fields[0]["validation"]["current_status"] == "INVALID"
    assert fields[0]["judge"] == {
        "status": "UNAVAILABLE",
        "model": "judge/test-model",
        "reason": "judge offline",
    }


def test_field_without_verdict_or_page_is_flagged_unavailable() -> None:
    fields = [_field("HAEMOGLOBIN", 13.2), _field("WBC", 7500, page=3)]
    client = FakeJudgeClient({1: [_verdict("HAEMOGLOBIN", fieldCode="OTHER")]})

    judge.judge_extracted_fields(
        client, _MASTER, fields, _pages(1), 3, "report.pdf", "job-1"
    )

    assert fields[0]["judge"]["status"] == "UNAVAILABLE"
    assert fields[1]["judge"]["status"] == "UNAVAILABLE"


def _client_with_responses(monkeypatch, contents: list[str]):
    class FakeUsage:
        def model_dump(self):
            return {"prompt_tokens": 500, "completion_tokens": 60, "cost": 0.0002}

    responses = iter(
        SimpleNamespace(
            usage=FakeUsage(),
            id=f"generation-judge-{index}",
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        )
        for index, content in enumerate(contents)
    )

    class FakeCompletions:
        requests: list[dict] = []

        def create(self, **kwargs):
            self.requests.append(kwargs)
            return next(responses)

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=FakeCompletions()), close=lambda: None
    )
    monkeypatch.setattr(
        openrouter,
        "settings",
        SimpleNamespace(
            openrouter_api_key="test-key",
            openrouter_data_processing_approved=True,
            openrouter_base_url="https://openrouter.ai/api/v1",
            openrouter_timeout_seconds=10,
            openrouter_model="google/gemma-4-31b-it",
            judge_model="judge/test-model",
            judge_reasoning_effort="low",
            judge_input_cost_per_million=0.06,
            judge_output_cost_per_million=1.96,
        ),
    )
    monkeypatch.setattr(openrouter, "OpenAI", lambda **_: fake_client)
    usage_entries: list[dict] = []
    monkeypatch.setattr(
        openrouter, "append_usage", lambda _db, entry: usage_entries.append(entry)
    )
    return openrouter.OpenRouterClient(SimpleNamespace()), fake_client, usage_entries


def _judge_call(client):
    return client.judge(
        system_prompt="judge system",
        user_prompt="verify these",
        page_number=2,
        page_image=b"png-page",
        page_text="Hemoglobin 13.2 g/dL",
        job_id="job-1",
        file_name="report.pdf",
        page_count=3,
    )


def test_openrouter_judge_uses_judge_model_and_records_usage(monkeypatch) -> None:
    content = json.dumps(
        {
            "verdicts": [
                _verdict("HAEMOGLOBIN"),
                {"fieldCode": "BROKEN"},
            ]
        }
    )
    client, fake_client, usage_entries = _client_with_responses(monkeypatch, [content])

    verdicts = _judge_call(client)

    assert [verdict["fieldCode"] for verdict in verdicts] == ["HAEMOGLOBIN"]
    request = fake_client.chat.completions.requests[0]
    assert request["model"] == "judge/test-model"
    assert request["extra_body"]["reasoning"] == {"effort": "low"}
    parts = request["messages"][1]["content"]
    assert sum(part["type"] == "image_url" for part in parts) == 1
    assert any("Hemoglobin 13.2 g/dL" in part.get("text", "") for part in parts)
    entry = usage_entries[0]
    assert entry["read_type"] == "judge"
    assert entry["model"] == "judge/test-model"
    assert entry["page_numbers"] == [2]
    assert entry["cost_usd"] == 0.0002


def test_openrouter_judge_retries_once_after_invalid_json(monkeypatch) -> None:
    good = json.dumps({"verdicts": [_verdict("HAEMOGLOBIN")]})
    client, fake_client, usage_entries = _client_with_responses(
        monkeypatch, ["not json", good]
    )

    verdicts = _judge_call(client)

    assert len(verdicts) == 1
    assert len(fake_client.chat.completions.requests) == 2
    assert len(usage_entries) == 2
    retry_parts = fake_client.chat.completions.requests[1]["messages"][1]["content"]
    assert sum(part["type"] == "image_url" for part in retry_parts) == 1


def test_openrouter_judge_raises_when_response_stays_invalid(monkeypatch) -> None:
    client, _, _ = _client_with_responses(monkeypatch, ["not json", '{"verdicts": []}'])

    with pytest.raises(ModelServiceError):
        _judge_call(client)

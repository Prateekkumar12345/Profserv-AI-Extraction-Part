from types import SimpleNamespace

import pytest

from app.modules.intake.document_files import PageImage
from app.services import judge
from app.services.extraction_pipeline import (
    _build_record_fields,
    _clean_suggestions,
    _normalized,
    _normalized_unit,
    _read_fields_by_code,
    _unverified_source_field_code,
)
from app.services.judge import mark_inferred_names

_MASTER = {
    "fields": [
        {
            "fieldCode": "FASTING_PLASMA_GLUCOSE",
            "fieldName": "Fasting Plasma Glucose",
            "dataType": "NUMBER",
            "recognizedNames": ["Fasting Plasma Glucose", "FBS", "Glucose Fasting"],
            "unit": {"standardUnit": "mg/dL", "acceptedUnits": []},
        },
        {
            "fieldCode": "HOSPITAL_NAME",
            "fieldName": "Hospital / Laboratory Name",
            "dataType": "STRING",
            "recognizedNames": ["Hospital Name"],
        },
    ]
}


def _page(page_number, fields):
    return (
        {code: (field, True, 0.5) for code, field in fields.items()},
        page_number,
        0.5,
    )


def _glucose(source_text):
    return {
        "fieldCode": "FASTING_PLASMA_GLUCOSE",
        "value": 97.0,
        "unit": "mg/dL",
        "sourceText": source_text,
        "referenceInterval": "74-100",
    }


def test_label_in_source_marker_reflects_the_quoted_text() -> None:
    cut = _build_record_fields([_page(1, {"FASTING_PLASMA_GLUCOSE": _glucose("97.0")})], _MASTER)[0][0]
    whole = _build_record_fields(
        [_page(1, {"FASTING_PLASMA_GLUCOSE": _glucose("GLUCOSE FASTING (FBS) 97.0 mg/dL")})], _MASTER
    )[0][0]

    assert cut["label_in_source"] is False
    assert whole["label_in_source"] is True


def test_unmatched_field_marker_uses_its_name_and_aliases() -> None:
    def other(source_text):
        return _build_record_fields(
            [
                _page(
                    1,
                    {
                        "HOMA2_IR": {
                            "fieldCode": "HOMA2_IR",
                            "fieldName": "HOMA2 IR",
                            "recognizedNames": ["HOMA2-IR"],
                            "dataType": "NUMBER",
                            "value": 2.4,
                            "unverified": True,
                            "sourceText": source_text,
                        }
                    },
                )
            ],
            _MASTER,
        )[1][0]

    assert other("2.4")["label_in_source"] is False
    assert other("HOMA2 IR 2.4")["label_in_source"] is True


def test_name_not_in_the_quoted_text_is_flagged_as_inferred() -> None:
    field = {"data_type": "NUMBER", "unit": "mg/dL", "label_in_source": False}

    mark_inferred_names([field], [])

    assert field["name_inferred"] is True
    assert field["name_inferred_by"] == ["source_text"]
    assert "label_in_source" not in field


def test_judge_saying_the_name_is_not_printed_flags_the_field() -> None:
    field = {
        "data_type": "NUMBER",
        "unit": "mg/dL",
        "label_in_source": True,
        "judge": {"status": "JUDGED", "label_printed": False},
    }

    mark_inferred_names([field], [])

    assert field["name_inferred"] is True
    assert field["name_inferred_by"] == ["judge"]


def test_judge_answer_decides_even_when_the_quoted_text_lacks_an_alias() -> None:
    printed = {
        "data_type": "NUMBER",
        "unit": "mg/dL",
        "label_in_source": False,
        "judge": {"status": "JUDGED", "label_printed": True},
    }
    not_printed = {
        "data_type": "NUMBER",
        "unit": "mg/dL",
        "label_in_source": True,
        "judge": {"status": "JUDGED", "label_printed": False},
    }

    mark_inferred_names([printed, not_printed], [])

    assert "name_inferred" not in printed
    assert not_printed["name_inferred_by"] == ["judge"]


@pytest.mark.parametrize(
    "judge_block",
    [None, {"status": "JUDGED", "label_printed": True}, {"status": "JUDGED", "label_printed": None}],
)
def test_printed_name_is_not_flagged(judge_block) -> None:
    field = {"data_type": "NUMBER", "unit": "mg/dL", "label_in_source": True}
    if judge_block:
        field["judge"] = judge_block

    mark_inferred_names([field], [])

    assert "name_inferred" not in field
    assert "label_in_source" not in field


def test_letterhead_style_fields_are_never_flagged() -> None:
    hospital = {"data_type": "STRING", "unit": "", "label_in_source": False}

    mark_inferred_names([hospital], [])

    assert "name_inferred" not in hospital
    assert "label_in_source" not in hospital


def test_unmatched_fields_are_flagged_too() -> None:
    other = {"field_name": "HOMA2 IR", "label_in_source": False}
    printed = {"field_name": "Ferritin", "label_in_source": True}

    mark_inferred_names([], [other, printed])

    assert other["name_inferred"] is True
    assert "name_inferred" not in printed
    assert "label_in_source" not in other and "label_in_source" not in printed


class _FakeJudgeClient:
    def __init__(self, verdicts):
        self.verdicts = verdicts
        self.prompts = []

    def judge(self, **kwargs):
        self.prompts.append(kwargs["user_prompt"])
        return self.verdicts


def _verdict(code, **overrides):
    return {
        "fieldCode": code,
        "evidenceFound": True,
        "fieldMappingCorrect": True,
        "valueMatches": True,
        "unitMatches": True,
        "observedValue": "97.0",
        "confidenceScore": 85,
        "reason": "r",
        "labelPrinted": True,
        **overrides,
    }


def test_judge_also_checks_unmatched_fields_without_changing_them(monkeypatch) -> None:
    monkeypatch.setattr(judge, "settings", SimpleNamespace(judge_model="judge/test"))
    field = {
        "field_code": "FASTING_PLASMA_GLUCOSE",
        "field_name": "Fasting Plasma Glucose",
        "extracted_value": 97.0,
        "unit": "mg/dL",
        "data_type": "NUMBER",
        "page_number": 2,
        "confidence": 0.65,
        "validation": {"current_status": "INVALID", "history": []},
    }
    other = {
        "field_code": "HOMA2_IR",
        "field_name": "HOMA2 IR",
        "field_value": "2.4",
        "value": 2.4,
        "data_type": "NUMBER",
        "recognized_names": [],
        "unit": "",
        "page_number": 1,
        "confidence": 1,
        "added_to_master": False,
    }
    before = dict(other)
    client = _FakeJudgeClient(
        [
            _verdict("FASTING_PLASMA_GLUCOSE", labelPrinted=False),
            _verdict("HOMA2_IR", labelPrinted=False, fieldMappingCorrect=False),
        ]
    )
    pages = iter(
        [PageImage(1, b"png", 0.5, ""), PageImage(2, b"png", 0.5, "")]
    )

    judge.judge_extracted_fields(
        client, _MASTER, [field], pages, 2, "cut.pdf", "job", other_fields=[other]
    )
    mark_inferred_names([field], [other])

    assert any('"kind": "UNMATCHED"' in prompt for prompt in client.prompts)
    assert any('"kind": "MASTER"' in prompt for prompt in client.prompts)
    assert field["judge"]["label_printed"] is False
    assert field["name_inferred"] is True and field["name_inferred_by"] == ["judge"]
    assert other["name_inferred"] is True
    assert other["judge"] == {
        "status": "JUDGED",
        "model": "judge/test",
        "label_printed": False,
    }
    for key in ("confidence", "value", "field_name", "added_to_master"):
        assert other[key] == before[key]


def _unmatched(**extra):
    field = {
        "fieldCode": "SERUM_IRON",
        "fieldName": "Serum Iron",
        "dataType": "NUMBER",
        "recognizedNames": ["Serum Iron", "Iron"],
        "value": 90,
        "unit": "ug/dL",
        "unverified": True,
        "sourceText": "Serum Iron 90 ug/dL",
        **extra,
    }
    return _build_record_fields([_page(1, {"SERUM_IRON": field})], _MASTER)[1][0]


def test_unmatched_field_keeps_cleaned_name_and_unit_suggestions() -> None:
    other = _unmatched(
        suggestedNames=["Iron, Serum", "serum iron", " S.  Iron ", "Fe", "Fe", 7, "x" * 80, ""],
        suggestedUnits=["µg/dL", "ug/dl", "mcg/dL", "mcg/dL", "ug/dL", None, "ng/dL", "mg/dL"],
    )

    assert other["suggested_names"] == ["S. Iron", "Fe"]  # "Iron, Serum" has a comma, so it is dropped
    # Other spellings of the same unit are kept; different units (ng/dL, mg/dL) and repeats are not.
    assert other["suggested_units"] == ["µg/dL", "ug/dl", "mcg/dL"]
    # The suggestions never touch the names used for duplicate detection.
    assert other["recognized_names"] == ["Serum Iron", "Iron"]


def test_missing_or_malformed_suggestions_become_empty_lists() -> None:
    for value in (None, "Fe", {"a": 1}):
        other = _unmatched(suggestedNames=value, suggestedUnits=value)
        assert other["suggested_names"] == []
        assert other["suggested_units"] == []


def test_unit_suggestions_are_dropped_when_the_field_has_no_unit() -> None:
    other = _unmatched(unit=None, suggestedUnits=["mcg/dL"])

    assert other["suggested_units"] == []


def test_suggestions_are_capped() -> None:
    names = [f"Name {i}" for i in range(20)]

    assert len(_clean_suggestions(names, [], _normalized)) == 5
    assert _clean_suggestions(["a"], ["A"], _normalized) == []
    assert _clean_suggestions(["ug/dL"], ["ug/dL"], lambda text: text) == []


def test_testosterone_style_unit_change_is_never_suggested() -> None:
    other = _unmatched(
        fieldCode="SERUM_IRON", unit="ng/ml", suggestedUnits=["ng/dL", "ng/mL", "NG/ML"]
    )

    assert other["suggested_units"] == ["ng/mL", "NG/ML"]


def test_gm_and_mcg_spellings_are_recognised_as_the_same_unit() -> None:
    grams = _unmatched(unit="g/dL", suggestedUnits=["gm/dL", "gms/dL", "mg/dL"])
    micrograms = _unmatched(unit="ug/dL", suggestedUnits=["mcg/dL", "mg/dL"])

    assert grams["suggested_units"] == ["gm/dL", "gms/dL"]
    assert micrograms["suggested_units"] == ["mcg/dL"]


def test_placeholder_codes_from_the_model_do_not_collapse_unmatched_fields() -> None:
    items = [
        {"fieldCode": "unverified", "fieldName": "Prolactin", "unverified": True, "value": 26.9},
        {"fieldCode": "unverified", "fieldName": "Total Testosterone", "unverified": True, "value": 46.5},
        {"fieldCode": "Unknown", "fieldName": "Progesterone", "unverified": True, "value": 0.7},
        {"fieldCode": None, "fieldName": "Insulin (F)", "unverified": True, "value": 19.07},
        {"fieldCode": "TSH", "value": 3.05},
    ]

    result = _read_fields_by_code(items)

    assert list(result) == [
        "PROLACTIN",
        "TOTAL_TESTOSTERONE",
        "PROGESTERONE",
        "INSULIN_F",
        "TSH",
    ]
    assert result["PROLACTIN"]["fieldCode"] == "PROLACTIN"


def test_real_unverified_codes_are_kept() -> None:
    assert _unverified_source_field_code("serum_iron", "Anything") == "SERUM_IRON"
    assert _unverified_source_field_code("unverified", "Serum Iron") == "SERUM_IRON"
    assert _unverified_source_field_code("UNVERIFIED_FIELD", None) == "UNVERIFIED_FIELD"
    assert _unverified_source_field_code(None, None) == "UNVERIFIED_FIELD"


def test_suggestions_containing_commas_are_dropped() -> None:
    other = _unmatched(
        suggestedNames=["Iron, Serum", "Serum Fe"],
        suggestedUnits=["ug, dL", "mcg/dL"],
    )

    assert other["suggested_names"] == ["Serum Fe"]
    assert other["suggested_units"] == ["mcg/dL"]

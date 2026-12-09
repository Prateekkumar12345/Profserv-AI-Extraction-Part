import io
import json
from types import SimpleNamespace

import pymupdf as fitz
import pytest
from PIL import Image

from app.services import openrouter
from app.modules.intake.document_files import (
    IntakeError,
    PageImage,
    iter_document_pages,
    validate_upload,
)
from app.services.extraction_pipeline import (
    _build_document_details,
    _build_record_fields,
    _filter_duplicate_unverified_fields,
    _master_candidates_on_page,
    _read_batch,
    _recheck_missing_text_candidates,
    _selected_reads,
    _split_legacy_document_details,
    _validate_field,
)
from app.services.pdf_annotator import annotate_ai_fields_bytes
from app.services import usage_ledger


def test_validate_upload_rejects_mismatched_extension() -> None:
    image = Image.new("RGB", (4, 4), "white")
    image_data = io.BytesIO()
    image.save(image_data, format="PNG")

    with pytest.raises(IntakeError) as error:
        validate_upload(image_data.getvalue(), "report.pdf", "application/pdf")

    assert error.value.code == "TYPE_MISMATCH"


def test_validate_upload_accepts_a_well_formed_pdf() -> None:
    document = fitz.open()
    document.new_page()
    pdf_data = document.tobytes()
    document.close()

    content_type = validate_upload(pdf_data, "report.pdf", "application/pdf")

    assert content_type == "application/pdf"


def test_pdf_page_images_include_selectable_text_layer(tmp_path) -> None:
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "LDL / HDL Ratio")
    path = tmp_path / "report.pdf"
    path.write_bytes(document.tobytes())
    document.close()

    pages = list(iter_document_pages(path, "application/pdf"))

    assert len(pages) == 1
    assert "LDL / HDL Ratio" in pages[0].text


def test_selected_reads_marks_unresolved_disagreement() -> None:
    first = {"HAEMOGLOBIN": {"fieldCode": "HAEMOGLOBIN", "value": 13.2}}
    second = {"HAEMOGLOBIN": {"fieldCode": "HAEMOGLOBIN", "value": 13.8}}

    selected = _selected_reads(first, second, {})

    assert selected["HAEMOGLOBIN"][0]["value"] == 13.2
    assert selected["HAEMOGLOBIN"][1] is False


def test_read_batch_extracts_and_maps_multiple_pages_in_one_call() -> None:
    calls = []

    class FakeClient:
        def extract(self, **kwargs):
            calls.append(kwargs)
            return [
                {"fieldCode": "HAEMOGLOBIN", "value": 13.2, "pageNumber": 1},
                {"fieldCode": "RANDOM_BLOOD_GLUCOSE", "value": 98, "pageNumber": 2},
            ]

    prompt = {
        "systemRole": "Read the report.",
        "taskInstructions": (
            "Schema {{schema}} file {{fileName}} page {{pageNumber}} "
            "of {{pageCount}} hints {{hints}}"
        ),
    }
    master = {
        "fields": [
            {"fieldCode": "HAEMOGLOBIN"},
            {"fieldCode": "RANDOM_BLOOD_GLUCOSE"},
        ]
    }
    pages = [
        PageImage(
            page_number=1,
            image=b"page-1",
            quality_score=0.5,
            text="Hemoglobin 13.2",
        ),
        PageImage(
            page_number=2,
            image=b"page-2",
            quality_score=0.5,
            text="Random glucose 98",
        ),
    ]

    fields_by_page = _read_batch(
        FakeClient(),
        prompt,
        master,
        pages,
        page_count=2,
        filename="report.pdf",
        job_id="job-test",
    )

    assert len(calls) == 1
    assert calls[0]["page_images"] == [(1, b"page-1"), (2, b"page-2")]
    assert calls[0]["page_texts"] == {}
    assert "Stage 1: read all visible content" in calls[0]["user_prompt"]
    assert "Stage 2: match each explicitly reported result" in calls[0]["user_prompt"]
    assert fields_by_page[1]["HAEMOGLOBIN"]["value"] == 13.2
    assert fields_by_page[2]["RANDOM_BLOOD_GLUCOSE"]["value"] == 98


def test_missing_text_candidate_is_rechecked_with_focused_schema() -> None:
    calls = []

    class FakeClient:
        def extract(self, **kwargs):
            calls.append(kwargs)
            return [
                {
                    "fieldCode": "LDL_HDL_RATIO",
                    "value": 3.2,
                    "pageNumber": 8,
                },
                {
                    "fieldCode": "LDL_HDL_RATIO",
                    "value": 3.4,
                    "pageNumber": 9,
                },
            ]

    master = {
        "fields": [
            {
                "fieldCode": "LDL_HDL_RATIO",
                "fieldName": "LDL / HDL Ratio",
                "dataType": "NUMBER",
                "recognizedNames": ["LDL/HDL", "LDL HDL Ratio"],
            },
            {
                "fieldCode": "HDL",
                "fieldName": "HDL Cholesterol",
                "dataType": "NUMBER",
                "recognizedNames": ["HDL", "HDL Cholesterol"],
            },
        ]
    }
    prompt = {
        "systemRole": "Read the report.",
        "taskInstructions": (
            "Schema {{schema}} file {{fileName}} page {{pageNumber}} "
            "of {{pageCount}} hints {{hints}}"
        ),
    }
    pages = [
        PageImage(
            page_number=8,
            image=b"page-8",
            quality_score=0.5,
            text="LDL/HDL Ratio 3.2",
        ),
        PageImage(
            page_number=9,
            image=b"page-9",
            quality_score=0.5,
            text="LDL/HDL Ratio 3.4",
        ),
    ]
    fields_by_page = {8: {}, 9: {}}

    assert _master_candidates_on_page(pages[0].text, master) == {
        "LDL_HDL_RATIO",
        "HDL",
    }
    missing_by_page = {
        page.page_number: _master_candidates_on_page(page.text, master)
        - fields_by_page[page.page_number].keys()
        for page in pages
    }
    _recheck_missing_text_candidates(
        FakeClient(),
        prompt,
        master,
        iter(pages),
        missing_by_page,
        fields_by_page,
        page_count=23,
        filename="report.pdf",
        job_id="job-test",
    )

    assert len(calls) == 1
    assert calls[0]["read_type"] == "text_candidate_recheck"
    assert calls[0]["page_images"] == [(8, b"page-8"), (9, b"page-9")]
    assert calls[0]["page_texts"] == {
        8: "LDL/HDL Ratio 3.2",
        9: "LDL/HDL Ratio 3.4",
    }
    assert "LDL_HDL_RATIO" in calls[0]["user_prompt"]
    assert fields_by_page[8]["LDL_HDL_RATIO"]["value"] == 3.2
    assert fields_by_page[9]["LDL_HDL_RATIO"]["value"] == 3.4


def test_unverified_fields_keep_master_addition_details() -> None:
    selected_by_page = [
        (
            {
                "SERUM_IRON": (
                    {
                        "fieldCode": "SERUM_IRON",
                        "fieldName": "Serum Iron",
                        "dataType": "NUMBER",
                        "recognizedNames": ["Serum Iron", "Iron"],
                        "value": 92,
                        "unit": "ug/dL",
                        "confidence": 0.94,
                        "unverified": True,
                    },
                    True,
                    0.5,
                )
            },
            2,
            0.5,
        )
    ]

    extracted, others = _build_record_fields(
        selected_by_page,
        {"fields": []},
    )

    assert extracted == []
    assert others == [
        {
            "field_code": "SERUM_IRON",
            "field_name": "Serum Iron",
            "field_value": "92 ug/dL",
            "value": 92,
            "data_type": "NUMBER",
            "recognized_names": ["Serum Iron", "Iron"],
            "unit": "ug/dL",
            "page_number": 2,
            "confidence": 0.94,
            "added_to_master": False,
            "label_in_source": False,
            "suggested_names": [],
            "suggested_units": [],
        }
    ]


def test_document_details_are_separate_from_lab_and_unverified_fields() -> None:
    selected_fields = {
        "DOCUMENT_DETAIL_PATIENT_NAME": (
            {
                "fieldCode": "DOCUMENT_DETAIL_PATIENT_NAME",
                "fieldName": "Patient Name",
                "value": "Alex Patient",
                "sourceText": "Patient Name: Alex Patient",
                "confidence": 0.99,
                "documentDetail": True,
            },
            True,
            1.0,
        )
    }
    selected_by_page = [(selected_fields, 1, 0.9)]

    details = _build_document_details(selected_by_page)
    extracted, others = _build_record_fields(selected_by_page, {"fields": []})

    assert details == [
        {
            "field_code": "PATIENT_NAME",
            "field_name": "Patient Name",
            "value": "Alex Patient",
            "page_number": 1,
            "source_text": "Patient Name: Alex Patient",
            "confidence": 0.99,
        }
    ]
    assert extracted == []
    assert others == []


def test_legacy_patient_metadata_is_moved_out_of_unverified_fields() -> None:
    details, remaining = _split_legacy_document_details(
        [
            {
                "field_code": "PATIENT_NAME",
                "field_name": "Patient Name",
                "field_value": "Alex Patient",
                "value": "Alex Patient",
                "page_number": 1,
            },
            {
                "field_code": "SERUM_IRON",
                "field_name": "Serum Iron",
                "field_value": "92 ug/dL",
                "value": 92,
                "page_number": 2,
            },
        ]
    )

    assert details[0]["field_code"] == "PATIENT_NAME"
    assert details[0]["value"] == "Alex Patient"
    assert [field["field_code"] for field in remaining] == ["SERUM_IRON"]


def test_unverified_fields_matching_master_labels_are_always_filtered() -> None:
    master = {
        "fields": [
            {
                "fieldCode": "HB_A1C",
                "fieldName": "Hemoglobin A1c",
                "recognizedNames": ["HbA1c/GHB", "HbA1c"],
            }
        ]
    }
    others = [
        {
            "field_code": "HBA1C",
            "field_name": "HbA1c",
            "field_value": "7.6 %",
            "value": 7.6,
        },
        {
            "field_code": "GLYCOSYLATED_HEMOGLOBIN_HBA1C",
            "field_name": "Glycosylated Hemoglobin (HbA1c)",
            "field_value": "7.6 %",
            "value": 7.6,
        },
        {
            "field_code": "SERUM_IRON",
            "field_name": "Serum Iron",
            "field_value": "92 ug/dL",
            "value": 92,
        },
    ]

    filtered = _filter_duplicate_unverified_fields([], others, master)

    assert [field["field_code"] for field in filtered] == ["SERUM_IRON"]


def test_record_fields_keep_reference_ranges_and_drop_verified_duplicates() -> None:
    master = {
        "fields": [
            {
                "fieldCode": "HBA1C",
                "fieldName": "Hemoglobin A1c",
                "dataType": "NUMBER",
                "recognizedNames": ["HbA1c/GHB", "Hemoglobin A1c", "HB_A1C"],
                "unit": {"standardUnit": "%", "acceptedUnits": []},
            },
            {
                "fieldCode": "ESTIMATED_AVERAGE_GLUCOSE",
                "fieldName": "Estimated Average Glucose",
                "dataType": "NUMBER",
                "recognizedNames": ["eAG", "Estimated Average Glucose"],
                "unit": {"standardUnit": "mg/dL", "acceptedUnits": ["mg/dl"]},
            },
        ]
    }
    selected_fields = {
        "HB_A1C": (
            {
                "fieldCode": "HB_A1C",
                "value": 7.6,
                "unit": "%",
                "sourceText": "HbA1c 7.6 %",
                "referenceInterval": "Normal: 4.0 - 5.6 %",
            },
            True,
            1.0,
        ),
        "HBA1C": (
            {
                "fieldCode": "HBA1C",
                "fieldName": "HbA1c",
                "dataType": "NUMBER",
                "recognizedNames": ["HbA1c"],
                "value": 7.6,
                "unit": "%",
                "unverified": True,
            },
            True,
            1.0,
        ),
        "ESTIMATED_AVERAGE_GLUCOSE": (
            {
                "fieldCode": "ESTIMATED_AVERAGE_GLUCOSE",
                "value": 171.4,
                "unit": "mg/dL",
                "sourceText": "eAG 171.4 mg/dL",
                "referenceInterval": "70 - 140 mg/dL",
            },
            True,
            1.0,
        ),
        "EAG": (
            {
                "fieldCode": "EAG",
                "fieldName": "estimated Average Glucose (eAG)",
                "dataType": "NUMBER",
                "recognizedNames": ["eAG"],
                "value": 171.4,
                "unit": "mg/dL",
                "unverified": True,
            },
            True,
            1.0,
        ),
        "FASTING_PLASMA_GLUCOSE": (
            {
                "fieldCode": "FASTING_PLASMA_GLUCOSE",
                "fieldName": "Fasting Plasma Glucose",
                "dataType": "NUMBER",
                "recognizedNames": ["Fasting Plasma Glucose"],
                "value": 124,
                "unit": "mg/dL",
                "unverified": True,
            },
            True,
            1.0,
        ),
    }

    extracted, others = _build_record_fields(
        [(selected_fields, 1, 0.9)],
        master,
    )

    assert [field["field_code"] for field in extracted] == [
        "HBA1C",
        "ESTIMATED_AVERAGE_GLUCOSE",
    ]
    assert extracted[0]["field_name"] == "HbA1c"
    assert extracted[0]["reference_interval"] == "Normal: 4.0 - 5.6 %"
    assert [field["field_code"] for field in others] == [
        "FASTING_PLASMA_GLUCOSE"
    ]


_ALBUMIN_MASTER = {
    "fields": [
        {
            "fieldCode": "ALBUMIN",
            "fieldName": "Albumin",
            "dataType": "NUMBER",
            "recognizedNames": ["Albumin"],
            "unit": {"standardUnit": "g/dL", "acceptedUnits": []},
        }
    ]
}


def _albumin_page(page_number, value, source_text, unit="g/dL"):
    return (
        {
            "ALBUMIN": (
                {
                    "fieldCode": "ALBUMIN",
                    "value": value,
                    "unit": unit,
                    "sourceText": source_text,
                },
                True,
                0.5,
            )
        },
        page_number,
        0.5,
    )


def test_failed_candidate_on_another_page_does_not_override_a_valid_field() -> None:
    pages = [
        _albumin_page(6, 4.2, "Albumin 4.2 g/dL"),
        _albumin_page(20, "Negative", "Urine Protein (Albumin) Negative", unit=""),
    ]

    extracted, _ = _build_record_fields(pages, _ALBUMIN_MASTER)

    assert len(extracted) == 1
    assert extracted[0]["extracted_value"] == 4.2
    assert extracted[0]["page_number"] == 6
    assert extracted[0]["validation"]["current_status"] == "VALID"
    assert "page_conflict" not in extracted[0]


def test_valid_candidate_replaces_an_earlier_failed_one() -> None:
    pages = [
        _albumin_page(2, "Negative", "Urine Protein (Albumin) Negative", unit=""),
        _albumin_page(6, 4.2, "Albumin 4.2 g/dL"),
    ]

    extracted, _ = _build_record_fields(pages, _ALBUMIN_MASTER)

    assert extracted[0]["extracted_value"] == 4.2
    assert extracted[0]["validation"]["current_status"] == "VALID"


def test_two_valid_readings_with_different_values_record_where_they_conflict() -> None:
    pages = [
        _albumin_page(6, 4.2, "Albumin 4.2 g/dL"),
        _albumin_page(9, 3.9, "Albumin 3.9 g/dL"),
        _albumin_page(12, 4.2, "Albumin 4.2 g/dL"),
        _albumin_page(14, 5.0, "Albumin 5.0 g/dL"),
    ]

    extracted, _ = _build_record_fields(pages, _ALBUMIN_MASTER)

    assert extracted[0]["extracted_value"] == 4.2
    assert extracted[0]["validation"]["current_status"] == "INVALID"
    assert extracted[0]["page_conflict"] is True
    assert extracted[0]["conflicting_values"] == [
        {"page_number": 9, "value": 3.9},
        {"page_number": 14, "value": 5.0},
    ]


def test_pdf_annotation_highlights_the_whole_out_of_range_row() -> None:
    document = fitz.open()
    page = document.new_page()
    page.insert_text((60, 50), "Investigation")
    page.insert_text((280, 50), "Result")
    page.insert_text((390, 50), "Reference Range")
    page.insert_text((60, 90), "Haemoglobin")
    page.insert_text((280, 90), "13.2")
    page.insert_text((390, 90), "12.0 - 13.2")
    source = document.tobytes()
    document.close()

    annotated, marked_fields, marks = annotate_ai_fields_bytes(
        source,
        [
            {
                "extracted_value": 13.2,
                "reference_interval": "12.0 - 13.0 g/dL",
                "page_number": 1,
            }
        ],
    )

    assert marked_fields == 1
    assert marks == 1
    with fitz.open(stream=annotated, filetype="pdf") as result:
        assert len(result[0].get_drawings()) == 1
        highlight = result[0].get_drawings()[0]["rect"]
        assert highlight.x0 < 60
        assert highlight.x1 > 390


def test_pdf_annotation_falls_back_when_result_column_excludes_exact_value() -> None:
    document = fitz.open()
    page = document.new_page()
    page.insert_text((60, 50), "Investigation")
    page.insert_text((200, 50), "Result")
    page.insert_text((380, 50), "Reference Range")
    page.insert_text((60, 90), "Haemoglobin")
    page.insert_text((80, 90), "13.2")
    source = document.tobytes()
    document.close()

    annotated, marked_fields, marks = annotate_ai_fields_bytes(
        source,
        [
            {
                "extracted_value": 13.2,
                "reference_interval": "12.0 - 13.0 g/dL",
                "page_number": 1,
            }
        ],
    )

    assert marked_fields == 1
    assert marks == 1
    with fitz.open(stream=annotated, filetype="pdf") as result:
        assert len(result[0].get_drawings()) == 1
        highlight = result[0].get_drawings()[0]["rect"]
        assert highlight.x0 < 60


def test_pdf_annotation_marks_only_values_outside_the_reference_interval() -> None:
    document = fitz.open()
    page = document.new_page()
    page.insert_text((60, 50), "Investigation")
    page.insert_text((280, 50), "Result")
    page.insert_text((390, 50), "Reference Range")
    page.insert_text((60, 90), "Haemoglobin")
    page.insert_text((280, 90), "13.2")
    page.insert_text((390, 90), "12.0 - 16.0 g/dL")
    page.insert_text((60, 130), "Platelet Count")
    page.insert_text((280, 130), "18")
    page.insert_text((390, 130), "150 - 400 10^3/uL")
    source = document.tobytes()
    document.close()

    annotated, marked_fields, marks = annotate_ai_fields_bytes(
        source,
        [
            {
                "extracted_value": 13.2,
                "reference_interval": "12.0 - 16.0 g/dL",
                "page_number": 1,
            },
            {
                "extracted_value": 18,
                "reference_interval": "150 - 400 10^3/uL",
                "page_number": 1,
            },
        ],
    )

    assert marked_fields == 1
    assert marks == 1
    with fitz.open(stream=annotated, filetype="pdf") as result:
        assert len(result[0].get_drawings()) == 1


def test_field_validation_rejects_mismatched_label() -> None:
    field = {
        "fieldCode": "HAEMOGLOBIN",
        "value": 13.2,
        "unit": "mg/dL",
        "sourceText": "Total Cholesterol 13.2 mg/dL",
        "referenceInterval": "Desirable: <200 mg/dL",
    }
    master_field = {
        "fieldCode": "HAEMOGLOBIN",
        "dataType": "NUMBER",
        "recognizedNames": ["Hemoglobin", "Hb"],
        "unit": {"standardUnit": "g/dL", "acceptedUnits": ["gm/dL"]},
    }

    result = _validate_field(
        field,
        master_field,
        reads_match=True,
        read_score=1.0,
        quality_score=0.5,
    )

    assert result["validation"]["current_status"] == "INVALID"
    assert result["reference_interval"] == "Desirable: <200 mg/dL"


def test_field_validation_ignores_unit_mismatch_when_evidence_matches() -> None:
    result = _validate_field(
        {
            "fieldCode": "HAEMOGLOBIN",
            "value": 13.2,
            "unit": "mg/dL",
            "sourceText": "Hb 13.2 mg/dL",
        },
        {
            "fieldCode": "HAEMOGLOBIN",
            "fieldName": "Haemoglobin",
            "dataType": "NUMBER",
            "recognizedNames": ["Hb", "Hemoglobin"],
            "unit": {"standardUnit": "g/dL", "acceptedUnits": []},
        },
        reads_match=True,
        read_score=0.5,
        quality_score=0.5,
    )

    assert result["validation"]["current_status"] == "VALID"


def test_field_validation_accepts_percent_unit_and_uses_report_label() -> None:
    result = _validate_field(
        {
            "fieldCode": "HB_A1C",
            "value": 7.6,
            "unit": "%",
            "sourceText": "HbA1c/GHB 7.6 %",
            "referenceInterval": "<= 5.7%",
        },
        {
            "fieldCode": "HB_A1C",
            "fieldName": "Hemoglobin A1c",
            "dataType": "NUMBER",
            "recognizedNames": ["HbA1c/GHB", "Hemoglobin A1c"],
            "unit": {"standardUnit": "%", "acceptedUnits": []},
        },
        reads_match=True,
        read_score=0.5,
        quality_score=0.5,
    )

    assert result["validation"]["current_status"] == "VALID"
    assert result["field_name"] == "HbA1c/GHB"


def test_field_validation_rejects_value_not_supported_by_source_text() -> None:
    result = _validate_field(
        {
            "fieldCode": "HB_A1C",
            "value": 7.6,
            "unit": "%",
            "sourceText": "HbA1c 6.7 %",
        },
        {
            "fieldCode": "HB_A1C",
            "fieldName": "Hemoglobin A1c",
            "dataType": "NUMBER",
            "recognizedNames": ["HbA1c/GHB"],
            "unit": {"standardUnit": "%", "acceptedUnits": []},
        },
        reads_match=True,
        read_score=0.5,
        quality_score=0.5,
    )

    assert result["validation"]["current_status"] == "INVALID"


def test_field_validation_accepts_equivalent_wbc_unit_notation() -> None:
    result = _validate_field(
        {
            "fieldCode": "WBC_COUNT",
            "value": 8.14,
            "unit": "10^3/µl",
            "sourceText": "TLC 8.14 10^3/µl",
            "referenceInterval": "4 - 10",
        },
        {
            "fieldCode": "WBC_COUNT",
            "fieldName": "Total Leukocyte Count",
            "dataType": "NUMBER",
            "recognizedNames": ["TLC", "WBC"],
            "unit": {
                "standardUnit": "10³/µL",
                "acceptedUnits": ["X 10³/uL", "10³/uL"],
            },
        },
        reads_match=True,
        read_score=0.5,
        quality_score=0.5,
    )

    assert result["validation"]["current_status"] == "VALID"


def test_usage_summary_aggregates_mongo_token_and_cost_entries(monkeypatch) -> None:
    monkeypatch.setattr(
        usage_ledger,
        "get_job",
        lambda _database, job_id: {
            "file_name": "report.pdf",
            "page_count": 2,
            "created_at": "2026-12-07T03:59:00+00:00",
        }
        if job_id in {"job-a", "job-b"}
        else None,
    )
    entries = []
    entries.append(
        {
            "timestamp": "2026-12-07T04:00:00+00:00",
            "job_id": "job-a",
            "file_name": "report.pdf",
            "page_count": 2,
            "page_number": 1,
            "read_type": "full_page",
            "model": "google/gemma-4-31b-it",
            "generation_id": "generation-a",
            "input_tokens": 120,
            "output_tokens": 30,
            "cost_usd": 0.000036,
            "cost_source": "estimated",
            "latency_ms": 400,
        }
    )
    entries.append(
        {
            "timestamp": "2026-12-07T04:01:00+00:00",
            "job_id": "job-a",
            "file_name": "report.pdf",
            "page_count": 2,
            "page_number": 2,
            "read_type": "full_page",
            "model": "google/gemma-4-31b-it",
            "generation_id": "generation-a-page-2",
            "input_tokens": 80,
            "output_tokens": 20,
            "cost_usd": 0.000024,
            "cost_source": "openrouter",
            "latency_ms": 300,
        }
    )
    entries.append(
        {
            "timestamp": "2026-12-07T04:02:00+00:00",
            "job_id": "job-b",
            "file_name": "report.pdf",
            "page_count": 1,
            "page_number": 1,
            "read_type": "full_page",
            "model": "google/gemma-4-31b-it",
            "generation_id": "generation-b",
            "input_tokens": 50,
            "output_tokens": 10,
            "cost_usd": 0.000012,
            "cost_source": "openrouter",
            "latency_ms": 250,
        }
    )

    summary = usage_ledger._summarize_usage_entries(entries, SimpleNamespace())

    assert summary["calls"] == 3
    assert summary["input_tokens"] == 250
    assert summary["output_tokens"] == 60
    assert summary["cost_usd"] == 0.000072
    assert summary["estimated_cost_calls"] == 1
    assert len(summary["per_file"]) == 2
    first_upload = next(
        file for file in summary["per_file"] if file["job_id"] == "job-a"
    )
    assert first_upload["file_name"] == "report.pdf"
    assert first_upload["page_count"] == 2
    assert first_upload["calls"] == 2
    assert first_upload["input_tokens"] == 200
    assert first_upload["output_tokens"] == 50
    assert first_upload["cost_usd"] == 0.00006


def test_openrouter_call_persists_provider_usage_without_prompt_content(
    monkeypatch,
) -> None:

    class FakeUsage:
        prompt_tokens = 250
        completion_tokens = 40

        def model_dump(self):
            return {
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "cost": 0.000066,
            }

    response = SimpleNamespace(
        usage=FakeUsage(),
        id="generation-test",
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=(
                        '{"fields": ['
                        '{"fieldCode": "FIELD_A", "value": 1, "pageNumber": 1},'
                        '{"fieldCode": "FIELD_B", "value": 2, "pageNumber": 2}'
                        '], "documentDetails": ['
                        '{"fieldCode": "PATIENT_NAME", "fieldName": "Patient Name", '
                        '"value": "Alex Patient", '
                        '"sourceText": "Patient Name: Alex Patient", '
                        '"confidence": 0.99, "pageNumber": 1}'
                        "]}"
                    )
                )
            )
        ],
    )

    class FakeCompletions:
        requests = []

        def create(self, **kwargs):
            self.requests.append(kwargs)
            return response

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=FakeCompletions()),
        close=lambda: None,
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
            openrouter_input_cost_per_million=0.2,
            openrouter_output_cost_per_million=0.4,
        ),
    )
    monkeypatch.setattr(openrouter, "OpenAI", lambda **_: fake_client)
    stored_entries = []
    monkeypatch.setattr(
        openrouter,
        "append_usage",
        lambda database, entry: stored_entries.append(entry),
    )

    client = openrouter.OpenRouterClient(SimpleNamespace())
    result = client.extract(
        system_prompt="private system prompt",
        user_prompt="private patient report",
        page_images=[(1, b"png-page-1"), (2, b"png-page-2")],
        page_texts={1: "Selectable text for page 1"},
        job_id="job-test",
        file_name="report.pdf",
        page_count=2,
        read_type="full_page",
    )

    entry = stored_entries[0]
    assert [field["pageNumber"] for field in result] == [1, 2, 1]
    assert result[2]["fieldCode"] == "DOCUMENT_DETAIL_PATIENT_NAME"
    assert result[2]["documentDetail"] is True
    assert entry["input_tokens"] == 250
    assert entry["output_tokens"] == 40
    assert entry["cost_usd"] == 0.000066
    assert entry["cost_source"] == "openrouter"
    assert entry["file_name"] == "report.pdf"
    assert entry["page_count"] == 2
    assert entry["page_numbers"] == [1, 2]
    assert len(fake_client.chat.completions.requests) == 1
    request_content = fake_client.chat.completions.requests[0]["messages"][1][
        "content"
    ]
    assert sum(part["type"] == "image_url" for part in request_content) == 2
    assert any(
        "Selectable text for page 1" in part.get("text", "")
        for part in request_content
    )
    assert "private patient report" not in json.dumps(entry)

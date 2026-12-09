import { useCallback, useEffect, useMemo, useState } from "react";
import type { FormEvent } from "react";

import { API_BASE_URL, apiRequest } from "../services/api";
import {
  acceptedUnitsPlaceholder,
  hasSuggestions,
  templateFromUnmatched,
} from "../services/fieldSuggestions";

type Master = {
  id: string;
  organization_id?: string;
  documentName: string;
  documentTypeCategory: string;
};

type MasterFieldDraft = {
  fieldCode: string;
  fieldName: string;
  dataType: string;
  recognizedNames: string[];
  unit?: { standardUnit: string; acceptedUnits: string[] } | null;
};

type OtherDocumentField = {
  field_code?: string;
  field_name: string;
  field_value: string;
  data_type?: string;
  recognized_names?: string[];
  suggested_names?: string[];
  suggested_units?: string[];
  unit?: string;
  page_number?: number;
  added_to_master?: boolean;
  name_inferred?: boolean;
};

type ExtractionJob = {
  job_id: string;
  status: "queued" | "running" | "completed" | "failed";
  file_name: string;
  created_at: string;
  updated_at: string;
  pages_completed?: number;
  page_count?: number;
  extraction_id?: string;
  error_message?: string;
};

type ExtractedField = {
  field_code: string;
  field_name?: string;
  extracted_value: unknown;
  data_type?: string;
  unit?: string;
  reference_interval?: string;
  page_number?: number;
  confidence?: number;
  out_of_range?: boolean;
  range_direction?: "HIGH" | "LOW" | null;
  name_inferred?: boolean;
  page_conflict?: boolean;
  conflicting_values?: Array<{ page_number: number; value: unknown }>;
  judge?: {
    status: "JUDGED" | "UNAVAILABLE";
    model?: string;
    decision?: "ACCEPT" | "REJECT";
    observed_value?: string | null;
    reason?: string;
  };
  validation?: {
    current_status?: string;
    updated_status?: string;
    updated_at?: string;
    updated_value?: {
      updated_value?: unknown;
      updated_unit?: string;
    };
  };
};

type DocumentDetail = {
  field_code: string;
  field_name: string;
  value: string;
  page_number?: number;
  source_text?: string;
};

type ExtractionRecord = {
  _id: string;
  master_id?: string;
  document_file: {
    file_name: string;
    file_type: string;
  };
  extracted_field: ExtractedField[];
  document_details?: DocumentDetail[];
  review?: {
    current_status?: string;
    updated_status?: string;
    updated_at?: string;
    notes?: string;
  };
  others?: OtherDocumentField[];
  created_at: string;
};

type UsageSummary = {
  calls: number;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
  estimated_cost_calls: number;
  per_file: Array<{
    job_id: string;
    file_name: string;
    uploaded_at: string;
    page_count: number;
    calls: number;
    input_tokens: number;
    output_tokens: number;
    total_tokens: number;
    cost_usd: number;
    estimated_cost_calls: number;
  }>;
};

const EMPTY_USAGE: UsageSummary = {
  calls: 0,
  input_tokens: 0,
  output_tokens: 0,
  cost_usd: 0,
  estimated_cost_calls: 0,
  per_file: [],
};

function formatNumber(value: number) {
  return new Intl.NumberFormat().format(value);
}

function formatCost(value: number) {
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: 6,
  }).format(value);
}

function formatDate(value: string) {
  return new Date(value).toLocaleString();
}

function isObjectId(value: string) {
  return /^[a-f\d]{24}$/i.test(value);
}

function commaSeparated(value: string) {
  return value
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

function unverifiedSourceFieldCode(
  fieldCode: string | undefined,
  fieldName: string,
) {
  const source = fieldCode?.trim() || fieldName;
  return (
    source.toUpperCase().replace(/[^A-Z0-9]+/g, "_").replace(/^_+|_+$/g, "") ||
    "UNVERIFIED_FIELD"
  );
}

function initialUnverifiedDrafts(
  fields: OtherDocumentField[],
): Record<string, MasterFieldDraft> {
  const drafts: Record<string, MasterFieldDraft> = {};
  for (const other of fields) {
    if (other.added_to_master) continue;
    const sourceCode = unverifiedSourceFieldCode(
      other.field_code,
      other.field_name,
    );
    drafts[sourceCode] = {
      fieldCode: sourceCode,
      fieldName: other.field_name,
      dataType: other.data_type ?? "STRING",
      ...templateFromUnmatched({
        fieldName: other.field_name,
        recognizedNames: other.recognized_names,
        suggestedNames: other.suggested_names,
        unit: other.unit,
        suggestedUnits: other.suggested_units,
      }),
    };
  }
  return drafts;
}

function InferredNameNote({ unmatched }: { unmatched?: boolean }) {
  return (
    <span className="inferred-note" role="note">
      {unmatched
        ? "⚠ AI-inferred name: it isn't printed next to this result. The AI worked it out from other text or the master list. Cross-check the document."
        : "⚠ AI-inferred name: it isn't printed on the page. The AI matched this value from its unit, the reference-range wording and the master list. Cross-check the document."}
    </span>
  );
}

function hasMatchedMasterResult(record: ExtractionRecord) {
  return record.extracted_field.some(
    (field) =>
      field.data_type !== "STRING" ||
      Boolean(field.unit) ||
      Boolean(field.reference_interval),
  );
}

type HomePageProps = {
  organizationId: string;
  onMasterUpdated?: () => void;
  onCreateMaster?: (fields: MasterFieldDraft[], sourceName: string) => void;
};

export default function HomePage({
  organizationId,
  onMasterUpdated,
  onCreateMaster,
}: HomePageProps) {
  const [masters, setMasters] = useState<Master[]>([]);
  const [jobs, setJobs] = useState<ExtractionJob[]>([]);
  const [records, setRecords] = useState<ExtractionRecord[]>([]);
  const [selectedRecord, setSelectedRecord] = useState<ExtractionRecord | null>(
    null,
  );
  const [usage, setUsage] = useState(EMPTY_USAGE);
  const [limits, setLimits] = useState<{
    max_upload_mb: number;
    max_document_pages: number;
  } | null>(null);
  const [userName, setUserName] = useState("");
  const [entityType, setEntityType] = useState("PATIENT");
  const [masterId, setMasterId] = useState("");
  const [reviewerId, setReviewerId] = useState("");
  const [unverifiedDrafts, setUnverifiedDrafts] = useState<
    Record<string, MasterFieldDraft>
  >({});
  const [reviewNotes, setReviewNotes] = useState("");
  const [editingFieldCode, setEditingFieldCode] = useState<string | null>(null);
  const [draftValue, setDraftValue] = useState("");
  const [draftUnit, setDraftUnit] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [recordActionBusy, setRecordActionBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

  const refreshDashboard = useCallback(async () => {
    try {
      const [masterList, jobList, usageSummary] = await Promise.all([
        apiRequest<Master[]>("/masters"),
        apiRequest<ExtractionJob[]>("/jobs"),
        apiRequest<UsageSummary>("/usage"),
      ]);
      setMasters(masterList);
      setJobs(jobList);
      setUsage(usageSummary);
      setMasterId((current) => current || masterList[0]?.id || "");

      if (isObjectId(organizationId)) {
        const recordList = await apiRequest<ExtractionRecord[]>(
          `/extractions?organization_id=${encodeURIComponent(organizationId)}`,
        );
        setRecords(recordList);
      } else {
        setRecords([]);
      }
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : "Could not load the dashboard.",
      );
    }
  }, [organizationId]);

  useEffect(() => {
    void refreshDashboard();
    const timer = window.setInterval(() => void refreshDashboard(), 5000);
    return () => window.clearInterval(timer);
  }, [refreshDashboard]);

  useEffect(() => {
    setSelectedRecord(null);
  }, [organizationId]);

  useEffect(() => {
    apiRequest<{ max_upload_mb: number; max_document_pages: number }>("/limits")
      .then(setLimits)
      .catch(() => setLimits(null));
  }, []);


  const activeJobs = useMemo(
    () => jobs.filter((job) => job.status === "queued" || job.status === "running"),
    [jobs],
  );

  async function submitUpload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    setNotice("");

    if (!file) {
      setError("Choose a PDF, DOCX, PNG, or JPEG file to upload.");
      return;
    }
    if (!isObjectId(organizationId)) {
      setError("Select an organization in the workspace bar.");
      return;
    }
    if (!userName.trim()) {
      setError("Enter a username.");
      return;
    }

    const body = new FormData();
    body.append("file", file);
    body.append("organization_id", organizationId);
    body.append("entity_type", entityType);
    body.append("user_name", userName.trim());
    body.append("master_id", masterId);

    setBusy(true);
    try {
      const job = await apiRequest<{ job_id: string; status: string }>(
        "/extractions",
        { method: "POST", body },
      );
      setNotice(`Upload accepted. Job ${job.job_id.slice(0, 8)} is processing.`);
      setFile(null);
      const fileInput = document.getElementById(
        "document-file",
      ) as HTMLInputElement | null;
      if (fileInput) fileInput.value = "";
      await refreshDashboard();
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : "The upload could not be started.",
      );
    } finally {
      setBusy(false);
    }
  }

  async function openRecord(recordId: string) {
    setError("");
    try {
      const record = await apiRequest<ExtractionRecord>(
        `/extractions/${recordId}?organization_id=${encodeURIComponent(organizationId)}`,
      );
      setSelectedRecord(record);
      setEditingFieldCode(null);
      setReviewNotes(record.review?.notes ?? "");
      setUnverifiedDrafts(initialUnverifiedDrafts(record.others ?? []));
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : "The extraction could not be opened.",
      );
    }
  }

  async function saveField(field: ExtractedField) {
    if (!selectedRecord || !isObjectId(reviewerId)) {
      setError("Enter a valid reviewer MongoDB ObjectId before editing.");
      return;
    }
    setError("");
    try {
      await apiRequest(
        `/extractions/${selectedRecord._id}/fields/${encodeURIComponent(field.field_code)}?organization_id=${encodeURIComponent(organizationId)}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            value: draftValue,
            unit: draftUnit,
            updated_by: reviewerId,
            updated_at: field.validation?.updated_at ?? null,
          }),
        },
      );
      await openRecord(selectedRecord._id);
      setNotice(`${field.field_code} was saved to the review history.`);
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : "The field could not be saved.",
      );
    }
  }

  async function submitReview(status: "APPROVED" | "REJECTED") {
    if (!selectedRecord || !isObjectId(reviewerId)) {
      setError("Enter a valid reviewer MongoDB ObjectId before submitting a review.");
      return;
    }
    setError("");
    try {
      await apiRequest(
        `/extractions/${selectedRecord._id}/review?organization_id=${encodeURIComponent(organizationId)}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            status,
            notes: reviewNotes,
            updated_by: reviewerId,
            updated_at: selectedRecord.review?.updated_at ?? null,
          }),
        },
      );
      await openRecord(selectedRecord._id);
      await refreshDashboard();
      setNotice(`Document ${status.toLowerCase()}.`);
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : "The review could not be submitted.",
      );
    }
  }

  function updateUnverifiedDraft(
    fieldCode: string,
    patch: Partial<MasterFieldDraft>,
  ) {
    setUnverifiedDrafts((current) => ({
      ...current,
      [fieldCode]: { ...current[fieldCode], ...patch },
    }));
  }

  async function addOtherFieldToMaster(
    other: NonNullable<ExtractionRecord["others"]>[number],
  ) {
    if (!selectedRecord) return;
    const sourceCode = unverifiedSourceFieldCode(
      other.field_code,
      other.field_name,
    );
    const field = unverifiedDrafts[sourceCode];
    if (!field) {
      setError("The unverified field details could not be loaded.");
      return;
    }
    if (!isObjectId(reviewerId)) {
      setError("Enter a valid reviewer MongoDB ObjectId before adding a field.");
      return;
    }
    setError("");
    setNotice("");
    setRecordActionBusy(true);
    try {
      await apiRequest(
        `/extractions/${selectedRecord._id}/others/${encodeURIComponent(sourceCode)}/add-to-master?organization_id=${encodeURIComponent(organizationId)}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ updated_by: reviewerId, field }),
        },
      );
      const recordId = selectedRecord._id;
      await openRecord(recordId);
      onMasterUpdated?.();
      await refreshDashboard();
      setNotice(`${field.fieldCode} was added to the document master.`);
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : "The unverified field could not be added to the master.",
      );
    } finally {
      setRecordActionBusy(false);
    }
  }

  const previewUrl = selectedRecord
    ? `${API_BASE_URL.replace(/\/$/, "")}/api/v1/extractions/${selectedRecord._id}/file?organization_id=${encodeURIComponent(organizationId)}`
    : "";
  const isImage = selectedRecord?.document_file.file_type.startsWith("image/");
  const selectedMasterName =
    masters.find((master) => master.id === selectedRecord?.master_id)
      ?.documentName ?? "";
  const unmatchedDrafts = selectedRecord
    ? Object.values(initialUnverifiedDrafts(selectedRecord.others ?? []))
    : [];

  return (
    <div className="dashboard-page">
      <section className="hero">
        <div>
          <p className="eyebrow">DOCUMENT INTELLIGENCE</p>
          <h1>Extraction workspace</h1>
          <p className="hero-copy">
            Upload a report, track the extraction, and review its results.
          </p>
        </div>
        <div className="hero-badge">
          <span className="status-dot" />
          Local workspace
        </div>
      </section>

      <section className="usage-grid" aria-label="Model usage">
        <article className="metric-card">
          <span className="metric-label">MODEL CALLS</span>
          <strong>{formatNumber(usage.calls)}</strong>
          <span className="metric-foot">Recorded in local usage ledger</span>
        </article>
        <article className="metric-card">
          <span className="metric-label">INPUT TOKENS</span>
          <strong>{formatNumber(usage.input_tokens)}</strong>
          <span className="metric-foot">Text and page-image tokens</span>
        </article>
        <article className="metric-card">
          <span className="metric-label">OUTPUT TOKENS</span>
          <strong>{formatNumber(usage.output_tokens)}</strong>
          <span className="metric-foot">Extraction responses</span>
        </article>
        <article className="metric-card metric-cost">
          <span className="metric-label">MODEL SPEND (USD)</span>
          <strong>{formatCost(usage.cost_usd)}</strong>
          <span className="metric-foot">
            {usage.estimated_cost_calls
              ? `${usage.estimated_cost_calls} call(s) priced from configured rates`
              :               "Provider-reported cost or configured token-rate estimate"}
          </span>
        </article>
      </section>

      <details className="panel usage-breakdown">
        <summary className="panel-heading">
          <div>
            <p className="eyebrow">UPLOAD COSTS</p>
            <h2>Usage by file</h2>
          </div>
          <div className="usage-breakdown-toggle">
            <span className="count-pill">{usage.per_file.length} uploads</span>
            <span className="usage-breakdown-chevron" aria-hidden="true">
              ⌄
            </span>
          </div>
        </summary>
        {usage.per_file.length === 0 ? (
          <p className="usage-empty">Per-upload usage will appear after extraction calls.</p>
        ) : (
          <div className="usage-table-scroll">
            <table className="usage-table">
              <thead>
                <tr>
                  <th scope="col">File</th>
                  <th scope="col">Pages</th>
                  <th scope="col">Calls</th>
                  <th scope="col">Input tokens</th>
                  <th scope="col">Output tokens</th>
                  <th scope="col">Cost (USD)</th>
                </tr>
              </thead>
              <tbody>
                {usage.per_file.map((upload) => (
                  <tr key={upload.job_id}>
                    <td>
                      <strong className="usage-file-name" title={upload.file_name}>
                        {upload.file_name}
                      </strong>
                      <small>{formatDate(upload.uploaded_at)}</small>
                    </td>
                    <td>{formatNumber(upload.page_count)}</td>
                    <td>{formatNumber(upload.calls)}</td>
                    <td>{formatNumber(upload.input_tokens)}</td>
                    <td>{formatNumber(upload.output_tokens)}</td>
                    <td className="usage-file-cost">{formatCost(upload.cost_usd)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </details>

      <div className="workspace-grid">
        <section className="panel upload-panel">
          <div className="panel-heading">
            <div>
              <p className="eyebrow">NEW DOCUMENT</p>
              <h2>Start an extraction</h2>
            </div>
            <span className="step-number">01</span>
          </div>

          <form onSubmit={submitUpload}>
            <label className="field-label" htmlFor="document-file">
              Document file
            </label>
            <div className={`file-drop ${file ? "file-selected" : ""}`}>
              <input
                id="document-file"
                type="file"
                accept=".pdf,.docx,.png,.jpg,.jpeg,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document,image/png,image/jpeg"
                onChange={(event) =>
                  setFile(event.currentTarget.files?.[0] ?? null)
                }
              />
              <span className="upload-icon" aria-hidden="true">
                ↑
              </span>
              <strong>{file ? file.name : "Choose a report to upload"}</strong>
              <span>
                PDF, DOCX, PNG or JPEG · up to {limits?.max_upload_mb ?? 20} MB
                {limits ? ` · up to ${limits.max_document_pages} pages` : ""}
              </span>
            </div>

            <label className="field-label" htmlFor="master-id">
              Document master
            </label>
            <select
              id="master-id"
              value={masterId}
              onChange={(event) => setMasterId(event.currentTarget.value)}
              required
            >
              {masters.length === 0 && (
                <option value="">No active masters found</option>
              )}
              {masters.map((master) => (
                <option key={master.id} value={master.id}>
                  {master.documentName} · {master.documentTypeCategory}
                </option>
              ))}
            </select>

            <div className="form-row">
              <div>
                <label className="field-label" htmlFor="entity-type">
                  Entity type
                </label>
                <input
                  id="entity-type"
                  value={entityType}
                  onChange={(event) => setEntityType(event.currentTarget.value)}
                  required
                />
              </div>
              <div>
                <label className="field-label" htmlFor="user-name">
                  Username
                </label>
                <textarea
                  id="user-name"
                  className="username-textarea"
                  value={userName}
                  onChange={(event) => setUserName(event.currentTarget.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") event.preventDefault();
                  }}
                  placeholder="Enter the name of an existing user"
                  rows={1}
                  maxLength={100}
                  autoComplete="off"
                  required
                />
              </div>
            </div>
            <div className="privacy-note">
              <span aria-hidden="true">↗</span>
              <p>
                Page images are sent to OpenRouter for extraction. Keep the
                backend API key private.
              </p>
            </div>

            <button
              className="primary-button"
              type="submit"
              disabled={
                busy || masters.length === 0 || !isObjectId(organizationId)
              }
            >
              {busy ? "Uploading…" : "Upload and extract"}
              <span aria-hidden="true">→</span>
            </button>
          </form>

          {error && <div className="message message-error">{error}</div>}
          {notice && <div className="message message-success">{notice}</div>}
        </section>

        <section className="panel queue-panel">
          <div className="panel-heading">
            <div>
              <p className="eyebrow">PROCESSING</p>
              <h2>Recent jobs</h2>
            </div>
            <span className="count-pill">{activeJobs.length} active</span>
          </div>
          {jobs.length === 0 ? (
            <div className="empty-state">
              <span className="empty-icon">▤</span>
              <strong>No documents yet</strong>
              <p>Your extraction jobs will appear here.</p>
            </div>
          ) : (
            <div className="job-list">
              {jobs.map((job) => (
                <article className="job-row" key={job.job_id}>
                  <span
                    className={`job-icon job-${job.status}`}
                    aria-hidden="true"
                  >
                    {job.status === "completed"
                      ? "✓"
                      : job.status === "failed"
                        ? "!"
                        : "↻"}
                  </span>
                  <div className="job-main">
                    <strong title={job.file_name}>{job.file_name}</strong>
                    <span>
                      {job.status === "running" && job.page_count
                        ? `Page ${job.pages_completed ?? 0} of ${job.page_count}`
                        : formatDate(job.created_at)}
                    </span>
                    {job.error_message && (
                      <span className="job-error">{job.error_message}</span>
                    )}
                  </div>
                  <div className="job-status">
                    <span className={`status-label status-${job.status}`}>
                      {job.status}
                    </span>
                    {job.extraction_id && (
                      <button
                        className="text-button"
                        onClick={() => void openRecord(job.extraction_id!)}
                        type="button"
                      >
                        Review
                      </button>
                    )}
                  </div>
                </article>
              ))}
            </div>
          )}
        </section>
      </div>

      {selectedRecord && (
        <section className="panel review-panel">
          <div className="panel-heading">
            <div>
              <p className="eyebrow">EXTRACTION REVIEW</p>
              <h2>{selectedRecord.document_file.file_name}</h2>
            </div>
            <div className="review-heading-actions">
              <span className="count-pill">
                {selectedRecord.review?.updated_status ??
                  selectedRecord.review?.current_status ??
                  "IN_REVIEW"}
              </span>
              <button
                className="close-button"
                type="button"
                onClick={() => setSelectedRecord(null)}
                aria-label="Close review"
              >
                ×
              </button>
            </div>
          </div>
          {!hasMatchedMasterResult(selectedRecord) &&
            (unmatchedDrafts.length > 0 ? (
              <div className="no-match-banner" role="alert">
                <div>
                  <strong>
                    None of the fields matched the selected document master
                    {selectedMasterName ? ` \u201c${selectedMasterName}\u201d` : ""}.
                  </strong>
                  <span>
                    Create a master for this type of document, pre-filled with
                    the fields found in this report.
                  </span>
                </div>
                <button
                  className="primary-button"
                  type="button"
                  onClick={() =>
                    onCreateMaster?.(
                      unmatchedDrafts,
                      selectedRecord.document_file.file_name,
                    )
                  }
                >
                  Create a master form
                  <span aria-hidden="true">{"\u2192"}</span>
                </button>
              </div>
            ) : (
              <div className="no-match-banner no-results-notice" role="status">
                <div>
                  <strong>No test results could be read from this document.</strong>
                  <span>
                    It may be cropped, blurry or missing the test names, so
                    nothing was extracted. Upload a clearer or complete copy of
                    the report.
                  </span>
                </div>
              </div>
            ))}
          <div className="review-grid">
            <div className="document-preview">
              {isImage ? (
                <img src={previewUrl} alt="Uploaded report page" />
              ) : (
                <iframe title="Uploaded document" src={previewUrl} />
              )}
            </div>
            <div className="results-panel">
              <div className="review-controls">
                <label>
                  Reviewer ID
                  <input
                    value={reviewerId}
                    onChange={(event) => setReviewerId(event.currentTarget.value)}
                    placeholder="24-character MongoDB ObjectId"
                  />
                </label>
                <label>
                  Review notes
                  <input
                    value={reviewNotes}
                    onChange={(event) => setReviewNotes(event.currentTarget.value)}
                    placeholder="Optional notes for the review history"
                  />
                </label>
              </div>
              <section className="document-details">
                <h3>Patient and report details</h3>
                {selectedRecord.document_details?.length ? (
                  <div className="document-details-grid">
                    {selectedRecord.document_details.map((detail, index) => (
                      <div
                        className="document-detail"
                        key={`${detail.field_code}-${detail.page_number ?? 1}-${index}`}
                      >
                        <strong>{detail.field_name}</strong>
                        <span title={detail.source_text || undefined}>
                          {detail.value}
                        </span>
                        <small>Page {detail.page_number ?? 1}</small>
                      </div>
                    ))}
                  </div>
                ) : (
                  <p className="document-details-empty">
                    No patient or report details were identified.
                  </p>
                )}
              </section>
              <div className="results-header">
                <span>EXTRACTED FIELD</span>
                <span>VALUE</span>
                <span>REVIEW</span>
              </div>
              {selectedRecord.extracted_field.map((field) => {
                const status =
                  field.validation?.updated_status ??
                  field.validation?.current_status ??
                  "IN_REVIEW";
                const displayedValue =
                  field.validation?.updated_value?.updated_value ??
                  field.extracted_value;
                const displayedUnit =
                  field.validation?.updated_value?.updated_unit ?? field.unit;
                return (
                  <div
                    className={`result-row${field.out_of_range ? " result-row-out-of-range" : ""}`}
                    key={field.field_code}
                  >
                    <div>
                      <strong>{field.field_name || field.field_code}</strong>
                      {field.field_name &&
                        field.field_name !== field.field_code && (
                          <small>{field.field_code}</small>
                        )}
                      <span>Page {field.page_number ?? 1}</span>
                      {(field.data_type === "NUMBER" ||
                        field.reference_interval) && (
                        <span
                          className="reference-range"
                          title={field.reference_interval || "Not reported"}
                        >
                          Reference: {field.reference_interval || "Not reported"}
                        </span>
                      )}
                      {field.name_inferred && <InferredNameNote />}
                      {field.page_conflict && (
                        <span className="judge-note">
                          Conflicting value on another page
                          {field.conflicting_values?.length
                            ? `: ${field.conflicting_values
                                .map(
                                  (conflict) =>
                                    `${String(conflict.value)} (page ${conflict.page_number})`,
                                )
                                .join(", ")}`
                            : ""}
                          . Check which one is correct.
                        </span>
                      )}
                      {field.judge?.status === "UNAVAILABLE" && (
                        <span className="judge-note" title={field.judge.reason}>
                          Not checked by judge
                        </span>
                      )}
                      {field.judge?.decision === "REJECT" && (
                        <span className="judge-note">
                          Judge: {field.judge.reason || "Does not match source."}
                          {field.judge.observed_value
                            ? ` (page shows ${field.judge.observed_value})`
                            : ""}
                        </span>
                      )}
                    </div>
                    {editingFieldCode === field.field_code ? (
                      <div className="edit-controls">
                        <input
                          aria-label={`${field.field_code} value`}
                          value={draftValue}
                          onChange={(event) =>
                            setDraftValue(event.currentTarget.value)
                          }
                        />
                        <input
                          aria-label={`${field.field_code} unit`}
                          value={draftUnit}
                          onChange={(event) =>
                            setDraftUnit(event.currentTarget.value)
                          }
                        />
                      </div>
                    ) : (
                      <span className="result-value">
                        {String(displayedValue ?? "—")}
                        {displayedUnit ? ` ${displayedUnit}` : ""}
                        {field.out_of_range && (
                          <span
                            className="range-flag"
                            title={`Outside reference range: ${field.reference_interval ?? ""}`}
                          >
                            {field.range_direction === "HIGH"
                              ? "↑ High"
                              : field.range_direction === "LOW"
                                ? "↓ Low"
                                : "Out of range"}
                          </span>
                        )}
                      </span>
                    )}
                    {editingFieldCode === field.field_code ? (
                      <div className="row-actions">
                        <button
                          className="text-button"
                          type="button"
                          onClick={() => void saveField(field)}
                        >
                          Save
                        </button>
                        <button
                          className="text-button muted-button"
                          type="button"
                          onClick={() => setEditingFieldCode(null)}
                        >
                          Cancel
                        </button>
                      </div>
                    ) : (
                      <div className="row-actions">
                        <span
                          className={`confidence-pill ${status === "VALID" ? "confidence-valid" : "confidence-invalid"}`}
                          title={
                            field.judge?.status === "JUDGED"
                              ? `Judge (${field.judge.model}): ${field.judge.reason ?? ""}`
                              : undefined
                          }
                        >
                          {Math.round((field.confidence ?? 0) * 100)}%
                        </span>
                        <button
                          className="text-button"
                          type="button"
                          onClick={() => {
                            setEditingFieldCode(field.field_code);
                            setDraftValue(String(displayedValue ?? ""));
                            setDraftUnit(displayedUnit ?? "");
                          }}
                        >
                          Edit
                        </button>
                      </div>
                    )}
                  </div>
                );
              })}
              {selectedRecord.others?.length ? (
                <div className="others-list">
                  <h3>Unmatched document fields</h3>
                  {selectedRecord.others.map((other, index) => {
                    const sourceCode = unverifiedSourceFieldCode(
                      other.field_code,
                      other.field_name,
                    );
                    const draft = unverifiedDrafts[sourceCode];
                    return (
                    <div
                      className="other-field-card"
                      key={`${sourceCode}-${index}`}
                    >
                      <div className="other-field-summary">
                        <div>
                          <strong>{other.field_name}</strong>
                          <span>{other.field_value}</span>
                          <small>
                            {other.field_code ?? "No field code"} · Page{" "}
                            {other.page_number ?? 1}
                          </small>
                          {other.name_inferred && <InferredNameNote unmatched />}
                        </div>
                        {other.added_to_master && (
                          <span className="count-pill">Added to master</span>
                        )}
                      </div>
                      {!other.added_to_master && (
                        <>
                          <p className="unverified-template-label">
                            Master field template
                          </p>
                          {hasSuggestions({
                            suggestedNames: other.suggested_names,
                            suggestedUnits: other.suggested_units,
                          }) && (
                            <p className="suggestion-note">
                              Recognized names include AI suggestions. Suggested
                              accepted units appear as grey placeholders: type
                              them to use them. Review before adding.
                            </p>
                          )}
                          <div className="unverified-template">
                            <label>
                              Field code
                              <input
                                aria-label={`${other.field_name} master field code`}
                                value={draft?.fieldCode ?? ""}
                                onChange={(event) =>
                                  updateUnverifiedDraft(sourceCode, {
                                    fieldCode: event.currentTarget.value,
                                  })
                                }
                              />
                            </label>
                            <label>
                              Field name
                              <input
                                aria-label={`${other.field_name} master field name`}
                                value={draft?.fieldName ?? ""}
                                onChange={(event) =>
                                  updateUnverifiedDraft(sourceCode, {
                                    fieldName: event.currentTarget.value,
                                  })
                                }
                              />
                            </label>
                            <label>
                              Data type
                              <select
                                aria-label={`${other.field_name} master data type`}
                                value={draft?.dataType ?? "STRING"}
                                onChange={(event) =>
                                  updateUnverifiedDraft(sourceCode, {
                                    dataType: event.currentTarget.value,
                                  })
                                }
                              >
                                {[
                                  "STRING",
                                  "NUMBER",
                                  "BOOLEAN",
                                  "DATE",
                                  "DATETIME",
                                  "ARRAY",
                                  "OBJECT",
                                ].map((dataType) => (
                                  <option key={dataType} value={dataType}>
                                    {dataType}
                                  </option>
                                ))}
                              </select>
                            </label>
                            <label className="template-wide">
                              Recognized names
                              <input
                                aria-label={`${other.field_name} recognized names`}
                                placeholder="Comma-separated names, e.g. Serum Iron, Iron"
                                value={draft?.recognizedNames.join(", ") ?? ""}
                                onChange={(event) =>
                                  updateUnverifiedDraft(sourceCode, {
                                    recognizedNames: commaSeparated(
                                      event.currentTarget.value,
                                    ),
                                  })
                                }
                              />
                            </label>
                            <label>
                              Standard unit
                              <input
                                aria-label={`${other.field_name} standard unit`}
                                value={draft?.unit?.standardUnit ?? ""}
                                onChange={(event) => {
                                  const standardUnit =
                                    event.currentTarget.value;
                                  const acceptedUnits =
                                    draft?.unit?.acceptedUnits ?? [];
                                  updateUnverifiedDraft(sourceCode, {
                                    unit:
                                      standardUnit || acceptedUnits.length
                                        ? { standardUnit, acceptedUnits }
                                        : null,
                                  });
                                }}
                              />
                            </label>
                            <label>
                              Accepted units
                              <input
                                aria-label={`${other.field_name} accepted units`}
                                placeholder={acceptedUnitsPlaceholder(other.suggested_units)}
                                value={draft?.unit?.acceptedUnits.join(", ") ?? ""}
                                onChange={(event) => {
                                  const acceptedUnits = commaSeparated(
                                    event.currentTarget.value,
                                  );
                                  const standardUnit =
                                    draft?.unit?.standardUnit ?? "";
                                  updateUnverifiedDraft(sourceCode, {
                                    unit:
                                      standardUnit || acceptedUnits.length
                                        ? { standardUnit, acceptedUnits }
                                        : null,
                                  });
                                }}
                              />
                            </label>
                          </div>
                          <button
                            className="text-button unmatched-add-button"
                            type="button"
                            disabled={recordActionBusy}
                            onClick={() => void addOtherFieldToMaster(other)}
                          >
                            {recordActionBusy ? "Adding…" : "Add field to master data"}
                          </button>
                        </>
                      )}
                    </div>
                    );
                  })}
                </div>
              ) : null}
              <div className="review-actions">
                <button
                  className="secondary-button"
                  type="button"
                  onClick={() => void submitReview("REJECTED")}
                >
                  Reject
                </button>
                <button
                  className="primary-button"
                  type="button"
                  onClick={() => void submitReview("APPROVED")}
                >
                  Approve document
                  <span aria-hidden="true">→</span>
                </button>
              </div>
            </div>
          </div>
          {error && <div className="message message-error">{error}</div>}
          {notice && <div className="message message-success">{notice}</div>}
        </section>
      )}

      <section className="panel records-panel">
        <div className="panel-heading">
          <div>
            <p className="eyebrow">SAVED RESULTS</p>
            <h2>Recent extractions</h2>
          </div>
          <span className="count-pill">{records.length} records</span>
        </div>
        {records.length === 0 ? (
          <p className="records-empty">
            Set an organization in the workspace bar to view its saved records.
          </p>
        ) : (
          <div className="record-list">
            {records.map((record) => (
              <button
                className="record-row"
                key={record._id}
                type="button"
                onClick={() => void openRecord(record._id)}
              >
                <span className="record-file-icon">PDF</span>
                <span className="record-name">
                  <strong>{record.document_file.file_name}</strong>
                  <small>{formatDate(record.created_at)}</small>
                </span>
                <span className="record-fields">
                  {record.extracted_field.length} fields
                </span>
                <span className="record-review">
                  {record.review?.updated_status ??
                    record.review?.current_status ??
                    "IN_REVIEW"}
                </span>
                <span className="record-arrow">→</span>
              </button>
            ))}
          </div>
        )}
      </section>

      <footer>
        <span>Profserv Document Extraction</span>
        <span>Usage totals are saved locally on the backend.</span>
      </footer>
    </div>
  );
}

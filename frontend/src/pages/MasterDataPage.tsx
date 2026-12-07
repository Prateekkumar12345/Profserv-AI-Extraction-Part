import { useEffect, useMemo, useRef, useState } from "react";

import { API_BASE_URL, apiRequest } from "../services/api";

type Master = {
  id: string;
  organization_id?: string;
  documentName: string;
  documentTypeCategory: string;
};

type MasterField = {
  fieldCode: string;
  fieldName: string;
  dataType: string;
  recognizedNames: string[];
  unit?: { standardUnit: string; acceptedUnits: string[] } | null;
};

type MasterDetail = Master & {
  fields: MasterField[];
};

type MasterFieldRow = MasterField & {
  rowId: string;
};

type UnverifiedField = {
  id: string;
  record_id: string;
  field_code: string;
  field_name: string;
  field_value: string;
  data_type: string;
  recognized_names: string[];
  unit: string;
  page_number: number;
  file_name: string;
  file_type: string;
};

type MasterDataPageProps = {
  organizationId: string;
  refreshToken?: number;
};

const DATA_TYPES = [
  "STRING",
  "NUMBER",
  "BOOLEAN",
  "DATE",
  "DATETIME",
  "ARRAY",
  "OBJECT",
];

function isObjectId(value: string) {
  return /^[a-f\d]{24}$/i.test(value);
}

function commaSeparated(value: string) {
  return value
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

export default function MasterDataPage({
  organizationId,
  refreshToken = 0,
}: MasterDataPageProps) {
  const rowCounter = useRef(0);
  const [activeMasterTab, setActiveMasterTab] = useState<
    "schema" | "unverified"
  >("schema");
  const [masters, setMasters] = useState<Master[]>([]);
  const [masterId, setMasterId] = useState("");
  const [masterName, setMasterName] = useState("");
  const [fields, setFields] = useState<MasterFieldRow[]>([]);
  const [search, setSearch] = useState("");
  const [reviewerId, setReviewerId] = useState("");
  const [editingFieldId, setEditingFieldId] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [unverifiedFields, setUnverifiedFields] = useState<
    UnverifiedField[]
  >([]);
  const [unverifiedSearch, setUnverifiedSearch] = useState("");
  const [selectedUnverified, setSelectedUnverified] =
    useState<UnverifiedField | null>(null);
  const [unverifiedDraft, setUnverifiedDraft] = useState<MasterField>({
    fieldCode: "",
    fieldName: "",
    dataType: "STRING",
    recognizedNames: [],
    unit: null,
  });
  const [unverifiedLoading, setUnverifiedLoading] = useState(false);
  const [unverifiedSaving, setUnverifiedSaving] = useState(false);
  const [unverifiedError, setUnverifiedError] = useState("");
  const [unverifiedNotice, setUnverifiedNotice] = useState("");
  const [unverifiedRefresh, setUnverifiedRefresh] = useState(0);

  function makeRow(field: MasterField): MasterFieldRow {
    rowCounter.current += 1;
    return { ...field, rowId: `master-field-${rowCounter.current}` };
  }

  useEffect(() => {
    let active = true;
    apiRequest<Master[]>("/masters")
      .then((list) => {
        if (!active) return;
        setMasters(list);
        setMasterId((current) =>
          list.some((master) => master.id === current)
            ? current
            : list[0]?.id ?? "",
        );
      })
      .catch((requestError) => {
        if (active) {
          setError(
            requestError instanceof Error
              ? requestError.message
              : "Could not load document masters.",
          );
        }
      });
    return () => {
      active = false;
    };
  }, [refreshToken]);

  useEffect(() => {
    if (!masterId) {
      setMasterName("");
      setFields([]);
      return;
    }

    let active = true;
    setLoading(true);
    setError("");
    apiRequest<MasterDetail>(`/masters/${encodeURIComponent(masterId)}`)
      .then((detail) => {
        if (!active) return;
        setMasterName(detail.documentName ?? "");
        setFields((detail.fields ?? []).map((field) => makeRow(field)));
        setEditingFieldId(null);
      })
      .catch((requestError) => {
        if (active) {
          setError(
            requestError instanceof Error
              ? requestError.message
              : "Could not load the selected master.",
          );
        }
      })
      .finally(() => {
        if (active) setLoading(false);
      });

    return () => {
      active = false;
    };
  }, [masterId, refreshToken]);

  useEffect(() => {
    if (!masterId || !isObjectId(organizationId)) {
      setUnverifiedFields([]);
      setSelectedUnverified(null);
      setUnverifiedLoading(false);
      setUnverifiedError("");
      return;
    }

    let active = true;
    setUnverifiedLoading(true);
    setUnverifiedError("");
    apiRequest<UnverifiedField[]>(
      `/masters/${encodeURIComponent(masterId)}/unverified-fields?organization_id=${encodeURIComponent(organizationId)}`,
    )
      .then((items) => {
        if (!active) return;
        setUnverifiedFields(items);
        setSelectedUnverified((current) =>
          current ? items.find((item) => item.id === current.id) ?? null : null,
        );
      })
      .catch((requestError) => {
        if (!active) return;
        setUnverifiedFields([]);
        setSelectedUnverified(null);
        setUnverifiedError(
          requestError instanceof Error
            ? requestError.message
            : "Could not load unverified fields.",
        );
      })
      .finally(() => {
        if (active) setUnverifiedLoading(false);
      });

    return () => {
      active = false;
    };
  }, [masterId, organizationId, refreshToken, unverifiedRefresh]);

  const visibleFields = useMemo(() => {
    const needle = search.trim().toLowerCase();
    if (!needle) return fields;
    return fields.filter(
      (field) =>
        field.fieldCode.toLowerCase().includes(needle) ||
        field.fieldName.toLowerCase().includes(needle) ||
        field.recognizedNames.some((name) =>
          name.toLowerCase().includes(needle),
        ),
    );
  }, [fields, search]);

  const visibleUnverifiedFields = useMemo(() => {
    const needle = unverifiedSearch.trim().toLowerCase();
    if (!needle) return unverifiedFields;
    return unverifiedFields.filter(
      (field) =>
        field.field_name.toLowerCase().includes(needle) ||
        field.field_code.toLowerCase().includes(needle) ||
        field.file_name.toLowerCase().includes(needle),
    );
  }, [unverifiedFields, unverifiedSearch]);

  function updateField(rowId: string, patch: Partial<MasterField>) {
    setFields((current) =>
      current.map((field) =>
        field.rowId === rowId ? { ...field, ...patch } : field,
      ),
    );
  }

  function addField() {
    const field = makeRow({
      fieldCode: "",
      fieldName: "",
      dataType: "STRING",
      recognizedNames: [],
      unit: null,
    });
    setFields((current) => [...current, field]);
    setEditingFieldId(field.rowId);
  }

  async function saveMaster() {
    if (!masterId || saving) return;
    if (!isObjectId(reviewerId)) {
      setError("Enter a valid user ID before saving master data.");
      return;
    }
    setError("");
    setNotice("");
    setSaving(true);
    try {
      const saved = await apiRequest<MasterDetail>(
        `/masters/${encodeURIComponent(masterId)}`,
        {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            document_name: masterName,
            fields: fields.map(({ rowId: _rowId, ...field }) => field),
            updated_by: reviewerId,
          }),
        },
      );
      setMasterName(saved.documentName ?? "");
      setFields((saved.fields ?? []).map((field) => makeRow(field)));
      setNotice("Master data saved.");
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : "Could not save master data.",
      );
    } finally {
      setSaving(false);
    }
  }

  function selectUnverifiedField(field: UnverifiedField) {
    setSelectedUnverified(field);
    setUnverifiedNotice("");
    setUnverifiedDraft({
      fieldCode: field.field_code,
      fieldName: field.field_name,
      dataType: DATA_TYPES.includes(field.data_type)
        ? field.data_type
        : "STRING",
      recognizedNames: field.recognized_names?.length
        ? field.recognized_names
        : [field.field_name],
      unit: field.unit
        ? { standardUnit: field.unit, acceptedUnits: [] }
        : null,
    });
  }

  async function addUnverifiedToMaster() {
    if (!selectedUnverified || !masterId || unverifiedSaving) return;
    if (!isObjectId(reviewerId)) {
      setUnverifiedError("Enter a valid user ID before adding a field.");
      return;
    }
    setUnverifiedError("");
    setUnverifiedNotice("");
    setUnverifiedSaving(true);
    try {
      const response = await apiRequest<{ field_code: string }>(
        `/extractions/${encodeURIComponent(selectedUnverified.record_id)}/others/${encodeURIComponent(selectedUnverified.field_code)}/add-to-master?organization_id=${encodeURIComponent(organizationId)}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            updated_by: reviewerId,
            field: unverifiedDraft,
          }),
        },
      );
      const promotedField = makeRow({
        ...unverifiedDraft,
        fieldCode: response.field_code,
      });
      setFields((current) =>
        current.some((field) => field.fieldCode === response.field_code)
          ? current
          : [...current, promotedField],
      );
      setSelectedUnverified(null);
      setUnverifiedNotice(`${response.field_code} was added to the master.`);
      setUnverifiedRefresh((current) => current + 1);
    } catch (requestError) {
      setUnverifiedError(
        requestError instanceof Error
          ? requestError.message
          : "The unverified field could not be added to the master.",
      );
    } finally {
      setUnverifiedSaving(false);
    }
  }

  const selectedIsPdf =
    selectedUnverified?.file_type === "application/pdf" ||
    selectedUnverified?.file_name.toLowerCase().endsWith(".pdf");
  const selectedIsImage = selectedUnverified?.file_type.startsWith("image/");
  const selectedFileUrl = selectedUnverified
    ? `${API_BASE_URL.replace(/\/$/, "")}/api/v1/extractions/${encodeURIComponent(selectedUnverified.record_id)}/file?organization_id=${encodeURIComponent(organizationId)}`
    : "";
  const selectedPdfUrl =
    selectedFileUrl && selectedUnverified
      ? `${selectedFileUrl}#page=${selectedUnverified.page_number || 1}`
      : "";

  return (
    <div className="master-page">
      <section className="hero">
        <div>
          <p className="eyebrow">EXTRACTION SCHEMA</p>
          <h1>Master data</h1>
          <p className="hero-copy">
            Manage the fields used to identify and extract document results.
          </p>
        </div>
        {masterId && (
          <span className="count-pill">{fields.length} fields</span>
        )}
      </section>

      <nav className="master-tabs" aria-label="Master data sections">
        <button
          type="button"
          className={activeMasterTab === "schema" ? "master-tab-active" : ""}
          aria-pressed={activeMasterTab === "schema"}
          onClick={() => setActiveMasterTab("schema")}
        >
          Extraction schema <span>{fields.length}</span>
        </button>
        <button
          type="button"
          className={
            activeMasterTab === "unverified" ? "master-tab-active" : ""
          }
          aria-pressed={activeMasterTab === "unverified"}
          onClick={() => setActiveMasterTab("unverified")}
        >
          Unverified fields <span>{unverifiedFields.length}</span>
        </button>
      </nav>

      <section
        className="panel master-data-panel"
        style={{ display: activeMasterTab === "schema" ? undefined : "none" }}
      >
        <div className="panel-heading master-page-heading">
          <div>
            <p className="eyebrow">DOCUMENT MASTER</p>
            <h2>Extraction schema</h2>
          </div>
          <button
            className="outline-button"
            type="button"
            disabled={!masterId || loading}
            onClick={addField}
          >
            + Add field
          </button>
        </div>

        <div className="master-data-controls">
          <label>
            Document master
            <select
              value={masterId}
              onChange={(event) => setMasterId(event.currentTarget.value)}
            >
              {masters.map((master) => (
                <option key={master.id} value={master.id}>
                  {master.documentName} · {master.documentTypeCategory}
                </option>
              ))}
            </select>
          </label>
          <label>
            Document name
            <input
              value={masterName}
              onChange={(event) => setMasterName(event.currentTarget.value)}
              disabled={!masterId || loading}
            />
          </label>
          <label>
            Updated by user ID
            <input
              value={reviewerId}
              onChange={(event) => setReviewerId(event.currentTarget.value)}
              placeholder="24-character MongoDB ObjectId"
            />
          </label>
        </div>

        <div className="master-list-toolbar">
          <label>
            Search fields
            <input
              type="search"
              value={search}
              onChange={(event) => setSearch(event.currentTarget.value)}
              placeholder="Search by name, code, or alias"
            />
          </label>
          <span>{visibleFields.length} shown</span>
        </div>

        {loading ? (
          <p className="master-data-empty">Loading master fields…</p>
        ) : !masterId ? (
          <p className="master-data-empty">No active document masters found.</p>
        ) : visibleFields.length === 0 ? (
          <p className="master-data-empty">
            {fields.length ? "No fields match your search." : "No fields in this master yet."}
          </p>
        ) : (
          <div className="master-schema-list">
            {visibleFields.map((field) => {
              const isEditing = editingFieldId === field.rowId;
              return (
                <article className="master-schema-item" key={field.rowId}>
                  <div className="master-schema-summary">
                    <div className="master-schema-title">
                      <strong>{field.fieldName || "New field"}</strong>
                      <span>{field.fieldCode || "FIELD_CODE"}</span>
                    </div>
                    <span className="master-type-pill">{field.dataType}</span>
                    <button
                      className="text-button"
                      type="button"
                      aria-expanded={isEditing}
                      onClick={() =>
                        setEditingFieldId(isEditing ? null : field.rowId)
                      }
                    >
                      {isEditing ? "Close" : "Edit"}
                    </button>
                  </div>
                  {isEditing && (
                    <div className="master-field-form">
                      <label>
                        Field name
                        <input
                          value={field.fieldName}
                          onChange={(event) =>
                            updateField(field.rowId, {
                              fieldName: event.currentTarget.value,
                            })
                          }
                        />
                      </label>
                      <label>
                        Field code
                        <input
                          value={field.fieldCode}
                          onChange={(event) =>
                            updateField(field.rowId, {
                              fieldCode: event.currentTarget.value,
                            })
                          }
                        />
                      </label>
                      <label>
                        Data type
                        <select
                          value={field.dataType}
                          onChange={(event) =>
                            updateField(field.rowId, {
                              dataType: event.currentTarget.value,
                            })
                          }
                        >
                          {DATA_TYPES.map((dataType) => (
                            <option key={dataType} value={dataType}>
                              {dataType}
                            </option>
                          ))}
                        </select>
                      </label>
                      <label className="master-form-wide">
                        Recognized names
                        <input
                          value={field.recognizedNames.join(", ")}
                          onChange={(event) =>
                            updateField(field.rowId, {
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
                          value={field.unit?.standardUnit ?? ""}
                          onChange={(event) => {
                            const standardUnit = event.currentTarget.value;
                            const acceptedUnits =
                              field.unit?.acceptedUnits ?? [];
                            updateField(field.rowId, {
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
                          value={field.unit?.acceptedUnits.join(", ") ?? ""}
                          onChange={(event) => {
                            const acceptedUnits = commaSeparated(
                              event.currentTarget.value,
                            );
                            const standardUnit =
                              field.unit?.standardUnit ?? "";
                            updateField(field.rowId, {
                              unit:
                                standardUnit || acceptedUnits.length
                                  ? { standardUnit, acceptedUnits }
                                  : null,
                            });
                          }}
                        />
                      </label>
                      <button
                        className="text-button muted-button master-remove-button"
                        type="button"
                        onClick={() => {
                          setFields((current) =>
                            current.filter((item) => item.rowId !== field.rowId),
                          );
                          setEditingFieldId(null);
                        }}
                      >
                        Remove field
                      </button>
                    </div>
                  )}
                </article>
              );
            })}
          </div>
        )}

        <div className="master-data-actions master-save-actions">
          <span>Changes are applied when you save the schema.</span>
          <button
            className="primary-button"
            type="button"
            disabled={saving || loading || !masterId || fields.length === 0}
            onClick={() => void saveMaster()}
          >
            {saving ? "Saving…" : "Save master data"}
          </button>
        </div>
        {error && <div className="message message-error">{error}</div>}
        {notice && <div className="message message-success">{notice}</div>}
      </section>

      <section
        className="panel master-unverified-panel"
        style={{
          display: activeMasterTab === "unverified" ? undefined : "none",
        }}
      >
        <div className="panel-heading master-page-heading">
          <div>
            <p className="eyebrow">UNVERIFIED DOCUMENT FIELDS</p>
            <h2>Fields not in this master</h2>
          </div>
          <span className="count-pill">{unverifiedFields.length} fields</span>
        </div>
        <p className="hero-copy master-unverified-copy">
          Review unmatched fields from the selected organization.
          Select a field to view its source page and add it to this master.
        </p>
        <div className="master-unverified-controls">
          <label>
            Search unverified fields
            <input
              type="search"
              value={unverifiedSearch}
              onChange={(event) =>
                setUnverifiedSearch(event.currentTarget.value)
              }
              placeholder="Search by field or file name"
            />
          </label>
        </div>
        {organizationId && !isObjectId(organizationId) && (
          <p className="master-data-empty">
            Set a valid organization ID in the workspace bar to load its fields.
          </p>
        )}
        {unverifiedError && (
          <div className="message message-error">{unverifiedError}</div>
        )}
        {unverifiedNotice && (
          <div className="message message-success">{unverifiedNotice}</div>
        )}
        <div className="master-unverified-layout">
          <div className="master-unverified-list">
            {unverifiedLoading ? (
              <p className="master-data-empty">Loading unverified fields…</p>
            ) : !masterId || !isObjectId(organizationId) ? (
              <p className="master-data-empty">
                Set an organization ID in the workspace bar to view unmatched fields.
              </p>
            ) : visibleUnverifiedFields.length === 0 ? (
              <p className="master-data-empty">
                {unverifiedFields.length
                  ? "No fields match your search."
                  : "No unverified fields found for this organization and master."}
              </p>
            ) : (
              visibleUnverifiedFields.map((field) => (
                <button
                  className={`master-unverified-item${selectedUnverified?.id === field.id ? " selected" : ""}`}
                  key={field.id}
                  type="button"
                  onClick={() => selectUnverifiedField(field)}
                >
                  <strong>{field.field_name}</strong>
                  <span>{field.field_value || "No value recorded"}</span>
                  <small>
                    {field.file_name} · Page {field.page_number || 1}
                  </small>
                </button>
              ))
            )}
          </div>
          {selectedUnverified && (
            <div className="master-unverified-detail">
              <div className="master-unverified-source">
                <div className="master-unverified-source-heading">
                  <strong>{selectedUnverified.file_name}</strong>
                  <span>Page {selectedUnverified.page_number || 1}</span>
                </div>
                {selectedIsPdf ? (
                  <iframe
                    className="master-source-preview"
                    title={`${selectedUnverified.file_name} page ${selectedUnverified.page_number || 1}`}
                    src={selectedPdfUrl}
                  />
                ) : selectedIsImage ? (
                  <img
                    className="master-source-image"
                    src={selectedFileUrl}
                    alt={`Source for ${selectedUnverified.field_name}`}
                  />
                ) : (
                  <a
                    className="text-button"
                    href={selectedFileUrl}
                    target="_blank"
                    rel="noreferrer"
                  >
                    Open source document
                  </a>
                )}
              </div>
              <div className="master-unverified-form">
                <p className="unverified-template-label">
                  Master field template
                </p>
                <p className="master-unverified-value">
                  Extracted value: <strong>{selectedUnverified.field_value || "—"}</strong>
                </p>
                <div className="unverified-template">
                  <label>
                    Field code
                    <input
                      value={unverifiedDraft.fieldCode}
                      onChange={(event) =>
                        setUnverifiedDraft((current) => ({
                          ...current,
                          fieldCode: event.currentTarget.value,
                        }))
                      }
                    />
                  </label>
                  <label>
                    Field name
                    <input
                      value={unverifiedDraft.fieldName}
                      onChange={(event) =>
                        setUnverifiedDraft((current) => ({
                          ...current,
                          fieldName: event.currentTarget.value,
                        }))
                      }
                    />
                  </label>
                  <label>
                    Data type
                    <select
                      value={unverifiedDraft.dataType}
                      onChange={(event) =>
                        setUnverifiedDraft((current) => ({
                          ...current,
                          dataType: event.currentTarget.value,
                        }))
                      }
                    >
                      {DATA_TYPES.map((dataType) => (
                        <option key={dataType} value={dataType}>
                          {dataType}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="template-wide">
                    Recognized names
                    <input
                      value={unverifiedDraft.recognizedNames.join(", ")}
                      onChange={(event) =>
                        setUnverifiedDraft((current) => ({
                          ...current,
                          recognizedNames: commaSeparated(
                            event.currentTarget.value,
                          ),
                        }))
                      }
                    />
                  </label>
                  <label>
                    Standard unit
                    <input
                      value={unverifiedDraft.unit?.standardUnit ?? ""}
                      onChange={(event) => {
                        const standardUnit = event.currentTarget.value;
                        setUnverifiedDraft((current) => ({
                          ...current,
                          unit:
                            standardUnit || current.unit?.acceptedUnits.length
                              ? {
                                  standardUnit,
                                  acceptedUnits:
                                    current.unit?.acceptedUnits ?? [],
                                }
                              : null,
                        }));
                      }}
                    />
                  </label>
                  <label>
                    Accepted units
                    <input
                      value={unverifiedDraft.unit?.acceptedUnits.join(", ") ?? ""}
                      onChange={(event) => {
                        const acceptedUnits = commaSeparated(
                          event.currentTarget.value,
                        );
                        setUnverifiedDraft((current) => ({
                          ...current,
                          unit:
                            current.unit?.standardUnit || acceptedUnits.length
                              ? {
                                  standardUnit:
                                    current.unit?.standardUnit ?? "",
                                  acceptedUnits,
                                }
                              : null,
                        }));
                      }}
                    />
                  </label>
                </div>
                <button
                  className="primary-button unmatched-add-button"
                  type="button"
                  disabled={unverifiedSaving}
                  onClick={() => void addUnverifiedToMaster()}
                >
                  {unverifiedSaving ? "Adding…" : "Add field to master data"}
                </button>
              </div>
            </div>
          )}
        </div>
      </section>
    </div>
  );
}

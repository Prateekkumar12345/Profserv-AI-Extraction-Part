import { useRef, useState } from "react";
import type { FormEvent } from "react";

import { apiRequest } from "../services/api";
import MasterFieldEditor, { DATA_TYPES } from "./MasterFieldEditor";
import type { MasterField } from "./MasterFieldEditor";

export type CreatedMaster = {
  id: string;
  organization_id?: string;
  documentName: string;
  documentTypeCategory: string;
};

type FieldRow = MasterField & { rowId: number };

type NewMasterFormProps = {
  organizationId: string;
  organizationName: string;
  createdBy: string;
  onCreatedByChange: (value: string) => void;
  onCreated: (master: CreatedMaster) => void;
  onCancel: () => void;
  initialFields?: MasterField[];
  prefillNote?: string;
};

function isObjectId(value: string) {
  return /^[a-f\d]{24}$/i.test(value);
}

function toCode(value: string) {
  return value
    .trim()
    .toUpperCase()
    .replace(/[^A-Z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
}

export default function NewMasterForm({
  organizationId,
  organizationName,
  createdBy,
  onCreatedByChange,
  onCreated,
  onCancel,
  initialFields,
  prefillNote,
}: NewMasterFormProps) {
  const rowCounter = useRef(0);
  const makeRow = (field?: MasterField): FieldRow => {
    rowCounter.current += 1;
    return {
      rowId: rowCounter.current,
      fieldCode: field?.fieldCode ?? "",
      fieldName: field?.fieldName ?? "",
      dataType: DATA_TYPES.includes(field?.dataType ?? "")
        ? (field?.dataType as string)
        : "STRING",
      recognizedNames: field?.recognizedNames ?? [],
      unit: field?.unit ?? null,
    };
  };

  const [documentName, setDocumentName] = useState("");
  const [category, setCategory] = useState("");
  const [categoryEdited, setCategoryEdited] = useState(false);
  const [fields, setFields] = useState<FieldRow[]>(() =>
    initialFields?.length
      ? initialFields.map((field) => makeRow(field))
      : [makeRow()],
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  function changeDocumentName(value: string) {
    setDocumentName(value);
    if (!categoryEdited) setCategory(toCode(value));
  }

  function changeField(rowId: number, patch: Partial<MasterField>) {
    setFields((current) =>
      current.map((field) => {
        if (field.rowId !== rowId) return field;
        const next = { ...field, ...patch };
        if (
          patch.fieldName !== undefined &&
          (!field.fieldCode || field.fieldCode === toCode(field.fieldName))
        ) {
          next.fieldCode = toCode(patch.fieldName);
        }
        return next;
      }),
    );
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setError("");

    if (!isObjectId(organizationId)) {
      setError("Select an organization in the workspace bar first.");
      return;
    }
    if (!isObjectId(createdBy)) {
      setError("Enter a valid user ID before creating a master.");
      return;
    }
    if (!documentName.trim()) {
      setError("Enter a document name.");
      return;
    }
    if (!category.trim()) {
      setError("Enter a document type category.");
      return;
    }
    const filledFields = fields.filter(
      (field) => field.fieldCode.trim() || field.fieldName.trim(),
    );
    if (filledFields.length === 0) {
      setError("Add at least one field to the master.");
      return;
    }

    setBusy(true);
    try {
      const created = await apiRequest<CreatedMaster>("/masters", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          organization_id: organizationId,
          document_name: documentName,
          document_type_category: category,
          created_by: createdBy,
          fields: filledFields.map(({ rowId: _rowId, ...field }) => field),
        }),
      });
      onCreated(created);
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : "Could not create the master.",
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="master-create" onSubmit={(event) => void submit(event)}>
      <div className="panel-heading master-page-heading">
        <div>
          <p className="eyebrow">NEW DOCUMENT MASTER</p>
          <h2>Create a master from scratch</h2>
        </div>
        {organizationName && (
          <span className="count-pill">{organizationName}</span>
        )}
      </div>

      {prefillNote && <p className="master-create-note">{prefillNote}</p>}

      <div className="master-data-controls">
        <label>
          Document name
          <input
            value={documentName}
            onChange={(event) => changeDocumentName(event.currentTarget.value)}
            placeholder="For example, Lipid Profile"
            maxLength={100}
            required
          />
        </label>
        <label>
          Document type category
          <input
            value={category}
            onChange={(event) => {
              setCategoryEdited(true);
              setCategory(event.currentTarget.value);
            }}
            placeholder="For example, MEDICAL_LIPID_REPORT"
            required
          />
        </label>
        <label>
          Created by user ID
          <input
            value={createdBy}
            onChange={(event) => onCreatedByChange(event.currentTarget.value)}
            placeholder="24-character MongoDB ObjectId"
          />
        </label>
      </div>

      <div className="master-create-fields-heading">
        <strong>Fields to extract</strong>
        <button
          className="outline-button"
          type="button"
          onClick={() => setFields((current) => [...current, makeRow()])}
        >
          + Add field
        </button>
      </div>
      <div className="master-schema-list master-create-fields">
        {fields.map((field, index) => (
          <article className="master-schema-item" key={field.rowId}>
            <div className="master-schema-summary">
              <div className="master-schema-title">
                <strong>{field.fieldName || `New field ${index + 1}`}</strong>
                <span>{field.fieldCode || "FIELD_CODE"}</span>
              </div>
              <span className="master-type-pill">{field.dataType}</span>
            </div>
            <MasterFieldEditor
              field={field}
              onChange={(patch) => changeField(field.rowId, patch)}
              onRemove={() =>
                setFields((current) =>
                  current.length > 1
                    ? current.filter((item) => item.rowId !== field.rowId)
                    : [makeRow()],
                )
              }
            />
          </article>
        ))}
      </div>

      <div className="master-data-actions master-save-actions">
        <span>
          The master is created in {organizationName || "the selected organization"}{" "}
          and is active immediately.
        </span>
        <div className="master-create-buttons">
          <button
            className="outline-button"
            type="button"
            disabled={busy}
            onClick={onCancel}
          >
            Cancel
          </button>
          <button className="primary-button" type="submit" disabled={busy}>
            {busy ? "Creating…" : "Create master"}
          </button>
        </div>
      </div>
      {error && <div className="message message-error">{error}</div>}
    </form>
  );
}

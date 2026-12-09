export type MasterField = {
  fieldCode: string;
  fieldName: string;
  dataType: string;
  recognizedNames: string[];
  unit?: { standardUnit: string; acceptedUnits: string[] } | null;
};

export const DATA_TYPES = [
  "STRING",
  "NUMBER",
  "BOOLEAN",
  "DATE",
  "DATETIME",
  "ARRAY",
  "OBJECT",
];

export function commaSeparated(value: string) {
  return value
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

type MasterFieldEditorProps = {
  field: MasterField;
  onChange: (patch: Partial<MasterField>) => void;
  onRemove: () => void;
};

export default function MasterFieldEditor({
  field,
  onChange,
  onRemove,
}: MasterFieldEditorProps) {
  return (
    <div className="master-field-form">
      <label>
        Field name
        <input
          value={field.fieldName}
          onChange={(event) =>
            onChange({ fieldName: event.currentTarget.value })
          }
        />
      </label>
      <label>
        Field code
        <input
          value={field.fieldCode}
          onChange={(event) =>
            onChange({ fieldCode: event.currentTarget.value })
          }
        />
      </label>
      <label>
        Data type
        <select
          value={field.dataType}
          onChange={(event) => onChange({ dataType: event.currentTarget.value })}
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
            onChange({
              recognizedNames: commaSeparated(event.currentTarget.value),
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
            const acceptedUnits = field.unit?.acceptedUnits ?? [];
            onChange({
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
            const acceptedUnits = commaSeparated(event.currentTarget.value);
            const standardUnit = field.unit?.standardUnit ?? "";
            onChange({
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
        onClick={onRemove}
      >
        Remove field
      </button>
    </div>
  );
}

# Backend

This local FastAPI service uses MongoDB `ProfServ`, the active document master,
and the image extraction prompt in `app/prompts/blood_report_extraction.json`.
It calls `google/gemma-4-31b-it` through OpenRouter using the backend-only
`OPENROUTER_API_KEY`.

## Import the blood-report master

The complete `MEDICAL_BLOOD_REPORT` master, including all 41 fields, is stored
in `data/medical_blood_report_master.json` as MongoDB Extended JSON. To upsert
it into the configured database by `_id` (replacing the existing master with
this complete definition), run this from `backend/`. The seed includes the
organization ID associated with the existing development records; replace that
`organization_id` with the target organization's ObjectId before importing it
for another organization:

```powershell
mongoimport --uri "<your MongoDB URI>" --db ProfServ --collection document_masters --mode=upsert --upsertFields=_id --jsonArray --file .\data\medical_blood_report_master.json
```

The `MEDICAL_THYROID_REPORT` master (T3, T4, TSH and the lab name) is in
`data/medical_thyroid_report_master.json` and imports the same way.

For a non-default database, replace `ProfServ` with the configured database
name. The service reads the master from MongoDB when each extraction starts.

## Run locally

1. Copy `.env.example` to `.env` and replace the OpenRouter API key placeholder
   with your key. The example file does not contain a real key.
2. Keep `OPENROUTER_DATA_PROCESSING_APPROVED=true` only while the organization
   has approved sending real document page images to OpenRouter.
3. Install and start MongoDB, then install the Python requirements and start
   the API:

   ```powershell
   py -3.12 -m venv .venv
   .venv\Scripts\Activate.ps1
   pip install -r requirements-dev.txt
   uvicorn app.main:app --reload
   ```

4. In `frontend/`, run `npm install` and `npm run dev`. The app expects the API
   at `http://localhost:8000` by default.

Validated original uploads are stored in MongoDB GridFS in the bucket selected
by `GRIDFS_BUCKET_NAME` (default `document_files`). The worker downloads a
temporary processing copy; saved records retain the GridFS file ID, and
`/extractions/{id}/file` serves that original, and the review screen previews
that unmodified file. Numeric results outside their captured reference interval
are flagged in the extracted-field list instead: `GET /extractions/{id}` adds a
computed `out_of_range` boolean and a `range_direction` (`HIGH`, `LOW`, or null
when it can't be told) to each field (using the reviewer's edited value when
there is one, and never stored), and the UI softly highlights the complete row
with a small High/Low tag.
Results without a usable interval are never flagged. The older
`/extractions/{id}/annotated-pdf` endpoint, which draws the same highlights onto
the PDF, is still available but the UI no longer uses it.
Older records with `local://` file URLs remain readable from `local_data/uploads`.

Recent extraction job state is stored in the `extraction_jobs` collection in
MongoDB. Existing JSON files under `local_data/jobs` are imported idempotently
at startup and retained as a backup; later job updates are written to MongoDB.
Per-call model, upload filename, page count, page/read, input/output token
counts, cost source, cost and latency are stored in the `model_usage` collection.
Existing entries in `local_data/usage/openrouter_calls.jsonl` are migrated
idempotently at startup. The usage API groups calls by upload job so the
dashboard can compare calls, pages, tokens and cost for each file. No prompt,
image, report text or extracted values are written to the usage collection.
Provider-reported cost is used when available; otherwise cost is estimated
using the configured per-token rates.

On startup, existing documents in `document_masters` are reordered so their
identifier fields appear first and audit fields appear last. The master seed
uses the same field order.
The separate Master data workspace lets users search, add, view and edit active
master fields, and create a new master from scratch (`POST /api/v1/masters`:
organization, document name, document type category, at least one field and the
creator's user ID; names must be unique per organization, and the standard
heading hints are applied unless custom ones are sent). Unmatched fields in a review show an editable master-field
template (code, name, data type, recognized names and units); the reviewed
definition is saved when the field is promoted into the master and extraction.
All `local_data` content is gitignored.

## LLM judge

After extraction, a second model (`JUDGE_MODEL`, default `qwen/qwen3.8-27b`,
via the same OpenRouter key) audits every extracted field. Set
`JUDGE_ENABLED=false` to skip it. It must be a vision-capable model from a
different family than the extractor.

- The judge gets one call per page: the original page image, the page's
  selectable PDF text (supporting evidence only) and the fields extracted from
  that page. It never sees the extractor's confidence or status.
- For each field it returns whether the evidence was found, the field mapping
  is right, the value matches the page and the unit matches, plus an observed
  value, a 0-100 score and a one-sentence reason.
- The field is `VALID` only when evidence is found, the mapping is correct and
  the value matches (a unit mismatch is reported but does not change the
  status, as before). A field stays `INVALID` when two readings that each passed
  validation disagree across pages (the other pages and values are kept in
  `conflicting_values`); a reading that failed validation, such as the word
  "Negative" for a numeric field, never overrides a good one. The judge's score becomes `confidence` (capped at 0.49 for
  `INVALID` fields), and the full verdict is stored under `judge` on the field.
- The judge also answers `labelPrinted`: whether the test's name is actually
  printed on the page, as opposed to being worked out from the value, unit,
  reference-range wording or the master list (for example a cropped photo with
  the name column cut off). When it says no, the field gets `name_inferred: true`
  and the UI shows an "AI-inferred name" note so the reviewer cross-checks the
  document. The judge also receives the unmatched (`others`) fields for this one
  question; their confidence and status never change. If the judge gave no
  answer, the check falls back to whether a recognized name appears in the text
  the extractor quoted. Letterhead-style fields (plain text, no unit) are not
  flagged.
- The judge model's reasoning is capped by `JUDGE_REASONING_EFFORT` (default
  `low`). A thinking model at its default effort can use the whole token budget
  and return nothing on dense pages.
- If a judge call fails or omits a field, the field keeps the pipeline's own
  confidence and status and gets `judge.status = "UNAVAILABLE"`.
- Judge calls appear in the usage ledger with `read_type = "judge"` and the
  judge model, and count towards each upload's cost. Only `extracted_field`
  entries are judged, not `others` or `document_details`.

## Page limit

Documents may have at most `MAX_DOCUMENT_PAGES` pages (default 75). The page
count is the first intake check, so a longer PDF or DOCX is rejected at upload
with `422 TOO_MANY_PAGES` before anything is stored or sent to a model. The
extraction job checks the stored page count again before it reads the file or
calls any model, so nothing over the limit is ever extracted. `GET /api/v1/limits`
returns the active limits, and the upload box shows them.

## Suggestions for unmatched fields

For every unmatched (`others`) field the extractor also returns `suggestedNames`
(other names laboratories use for the same test) and `suggestedUnits` (other
spellings of the unit it saw). They are stored as `suggested_names` and
`suggested_units`, separate from `recognized_names` so they never affect the
duplicate filtering. Suggestions containing a comma are dropped (the UI lists
names comma-separated). Unit suggestions are kept only when code confirms they
are the same unit written differently (case, µ/`u`/`mc`, `gm`/`g`), so a
different unit such as ng/dL for ng/mL is dropped.

In the Master field template the recognized names are pre-filled with the
suggested names. Suggested accepted units are shown only as a grey placeholder
in the Accepted units box, so just what the reviewer types is saved.

If the model returns a placeholder such as `"unverified"` as an unmatched field's
code, a code is derived from its name so several unmatched fields on a page are
no longer collapsed into one.

## Users

An extraction must belong to an existing user in the `Users` collection. The
upload takes `user_name` (or `entity_id`) and looks the user up by organization
and entity type, ignoring case and extra spaces, among active, non-deleted users.
Nothing is created: an unknown name returns `404 USER_NOT_FOUND` before the file
is read, stored or sent to a model. Users have to be added to the `Users`
collection separately.

## Current local-development limits

- Jobs use FastAPI background tasks in one process, not a durable Redis/RabbitMQ
  queue. Restarting the process stops in-flight work.
- Authentication, RBAC, tenant authorization, malware scanning, cross-field
  medical checks and image-quality scoring are not implemented. Original and
  annotated files are stored in MongoDB GridFS; an external object storage/CDN
  is not configured.
  The organization ID is a filter, not an authorization boundary. Do not expose
  this development service to the public internet or treat it as production
  compliant.
- DOCX conversion requires LibreOffice (`soffice`) installed on the backend
  host. PDF and single-page PNG/JPEG files work without it.
- The default `BATCHED_SINGLE_READ` mode sends up to four page images in one
  model call, with at most two primary calls running concurrently. Routine
  calls omit selectable PDF text to avoid duplicating image content. Searchable
  text is used locally to detect recognized labels missing from the first
  response; only those pages and fields are sent in a combined, focused re-check
  with text as supporting evidence. Each result retains its source page number. Set
  `VERIFICATION_MODE=DUAL_READ` to use the slower full-page/strip verification
  and tie-break flow instead.

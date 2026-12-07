import { useState } from "react";
import type { FormEvent } from "react";

import HomePage from "./pages/HomePage";
import MasterDataPage from "./pages/MasterDataPage";

export default function App() {
  const [section, setSection] = useState<"extraction" | "master-data">(
    "extraction",
  );
  const [masterRefreshToken, setMasterRefreshToken] = useState(0);
  const [organizationId, setOrganizationId] = useState(
    () => window.localStorage.getItem("profserv.organizationId") ?? "",
  );
  const [organizationDraft, setOrganizationDraft] = useState(organizationId);
  const [organizationError, setOrganizationError] = useState("");

  function applyOrganization(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = organizationDraft.trim();
    if (!/^[a-f\d]{24}$/i.test(value)) {
      setOrganizationError("Enter a valid 24-character MongoDB ObjectId.");
      return;
    }

    window.localStorage.setItem("profserv.organizationId", value);
    setOrganizationId(value);
    setOrganizationDraft(value);
    setOrganizationError("");
  }

  return (
    <div className="app-shell">
      <header className="topbar">
        <a
          className="brand"
          href="/"
          onClick={(event) => {
            event.preventDefault();
            setSection("extraction");
          }}
        >
          <span className="brand-mark">P</span>
          <span>Profserv</span>
        </a>
        <nav className="section-nav" aria-label="Workspace sections">
          <button
            type="button"
            className={section === "extraction" ? "section-nav-active" : ""}
            aria-current={section === "extraction" ? "page" : undefined}
            onClick={() => setSection("extraction")}
          >
            Extraction workspace
          </button>
          <button
            type="button"
            className={section === "master-data" ? "section-nav-active" : ""}
            aria-current={section === "master-data" ? "page" : undefined}
            onClick={() => setSection("master-data")}
          >
            Master data
          </button>
        </nav>
        <div className="model-indicator">
          <span className="status-dot" />
          <span>Gemma 4 · 31B</span>
          <span className="model-via">via OpenRouter</span>
        </div>
      </header>
      <section className="workspace-context" aria-label="Workspace organization">
        <div className="workspace-context-title">
          <span className="context-icon" aria-hidden="true">⌂</span>
          <div>
            <p className="eyebrow">WORKSPACE CONTEXT</p>
            <strong>Organization</strong>
            <span>Set once for extraction and master data.</span>
          </div>
        </div>
        <form className="organization-form" onSubmit={applyOrganization}>
          <label htmlFor="workspace-organization-id">Organization ID</label>
          <div className="organization-input-row">
            <input
              id="workspace-organization-id"
              value={organizationDraft}
              onChange={(event) => {
                setOrganizationDraft(event.currentTarget.value);
                setOrganizationError("");
              }}
              placeholder="24-character MongoDB ObjectId"
              aria-describedby={
                organizationError ? "organization-error" : "organization-help"
              }
            />
            <button
              className="organization-apply-button"
              type="submit"
              disabled={organizationDraft.trim() === organizationId}
            >
              Apply
            </button>
          </div>
          {organizationError ? (
            <span className="organization-error" id="organization-error">
              {organizationError}
            </span>
          ) : (
            <span className="organization-help" id="organization-help">
              {organizationId
                ? `Active · ${organizationId}`
                : "Required to view organization records"}
            </span>
          )}
        </form>
      </section>
      <main className="app-main">
        <div
          className="app-section"
          style={{ display: section === "extraction" ? undefined : "none" }}
        >
          <HomePage
            organizationId={organizationId}
            onMasterUpdated={() =>
              setMasterRefreshToken((current) => current + 1)
            }
          />
        </div>
        <div
          className="app-section"
          style={{ display: section === "master-data" ? undefined : "none" }}
        >
          <MasterDataPage
            organizationId={organizationId}
            refreshToken={masterRefreshToken}
          />
        </div>
      </main>
    </div>
  );
}

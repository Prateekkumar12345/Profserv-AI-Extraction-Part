import { useEffect, useState } from "react";

import HomePage from "./pages/HomePage";
import MasterDataPage from "./pages/MasterDataPage";
import type { NewMasterRequest } from "./pages/MasterDataPage";
import { apiRequest } from "./services/api";

type Organization = {
  organization_id: string;
  organization_name: string;
};

const ORGANIZATION_STORAGE_KEY = "profserv.organizationId";

export default function App() {
  const [section, setSection] = useState<"extraction" | "master-data">(
    "extraction",
  );
  const [masterRefreshToken, setMasterRefreshToken] = useState(0);
  const [newMasterRequest, setNewMasterRequest] =
    useState<NewMasterRequest | null>(null);
  const [organizations, setOrganizations] = useState<Organization[]>([]);
  const [organizationsLoaded, setOrganizationsLoaded] = useState(false);
  const [organizationId, setOrganizationId] = useState(
    () => window.localStorage.getItem(ORGANIZATION_STORAGE_KEY) ?? "",
  );
  const [organizationError, setOrganizationError] = useState("");

  useEffect(() => {
    let cancelled = false;
    apiRequest<Organization[]>("/organizations")
      .then((list) => {
        if (cancelled) return;
        setOrganizations(list);
        setOrganizationId((current) =>
          list.some((organization) => organization.organization_id === current)
            ? current
            : (list[0]?.organization_id ?? ""),
        );
        setOrganizationError("");
      })
      .catch((requestError: unknown) => {
        if (cancelled) return;
        setOrganizationError(
          requestError instanceof Error
            ? requestError.message
            : "Could not load organizations.",
        );
      })
      .finally(() => {
        if (!cancelled) setOrganizationsLoaded(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (organizationId) {
      window.localStorage.setItem(ORGANIZATION_STORAGE_KEY, organizationId);
    }
  }, [organizationId]);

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
        <div className="organization-form">
          <label htmlFor="workspace-organization">Organization</label>
          <select
            id="workspace-organization"
            value={organizationId}
            onChange={(event) => setOrganizationId(event.currentTarget.value)}
            disabled={organizations.length === 0}
            aria-describedby={
              organizationError ? "organization-error" : "organization-help"
            }
          >
            {organizations.length === 0 && (
              <option value="">
                {organizationsLoaded
                  ? "No organizations found"
                  : "Loading organizations…"}
              </option>
            )}
            {organizations.map((organization) => (
              <option
                key={organization.organization_id}
                value={organization.organization_id}
              >
                {organization.organization_name}
              </option>
            ))}
          </select>
          {organizationError ? (
            <span className="organization-error" id="organization-error">
              {organizationError}
            </span>
          ) : (
            organizationsLoaded &&
            organizations.length === 0 && (
              <span className="organization-help" id="organization-help">
                Add an active document master with an organization to get
                started.
              </span>
            )
          )}
        </div>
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
            onCreateMaster={(fields, sourceName) => {
              setNewMasterRequest((current) => ({
                id: (current?.id ?? 0) + 1,
                fields,
                sourceName,
              }));
              setSection("master-data");
              window.scrollTo({ top: 0 });
            }}
          />
        </div>
        <div
          className="app-section"
          style={{ display: section === "master-data" ? undefined : "none" }}
        >
          <MasterDataPage
            organizationId={organizationId}
            organizationName={
              organizations.find(
                (organization) => organization.organization_id === organizationId,
              )?.organization_name ?? ""
            }
            newMasterRequest={newMasterRequest}
            refreshToken={masterRefreshToken}
          />
        </div>
      </main>
    </div>
  );
}

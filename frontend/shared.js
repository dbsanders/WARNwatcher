// Local copies must never submit test credentials or watchlists to production.
const isDemo = !location.hostname || /^(?:.*\.)?localhost\.?$|^127\.|^0\.0\.0\.0$|^\[::1\]$/i.test(location.hostname);
const apiBase = isDemo ? "/api" : "https://api.warnwatcher.com";

if (isDemo) {
  document.querySelectorAll("[data-demo]").forEach((element) => { element.hidden = false; });
}

function validCoverageDate(value) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}(?:T|$)/.test(value) || !Number.isFinite(Date.parse(value))) {
    return false;
  }
  // Date.parse can roll an invalid calendar day into the following month.
  const day = value.slice(0, 10);
  return new Date(day).toISOString().slice(0, 10) === day;
}

function isCollectionScheduled(state) {
  return state?.collection_enabled === true
    && !["demo", "shadow", "staging", "research", "inactive", "disabled"].includes(state.status);
}

function coverageMode(state) {
  if (isCollectionScheduled(state) && state.alerts_enabled === false) return "collection";
  if (!["healthy", "retrying", "overdue", "failing"].includes(state?.status)
      || !validCoverageDate(state.last_success)) return null;
  // Older alert snapshots lack collection_enabled. Never infer collection from a test run.
  if (state.alerts_enabled === true && (state.collection_enabled === undefined || state.collection_enabled === true)) {
    return "alerts";
  }
  return null;
}

// Only alert feeds belong in the watch picker.
function isLiveCoverage(state) {
  return coverageMode(state) === "alerts";
}

function displayDemoLink(status, value, reset = false) {
  if (!isDemo || !value) return;
  const url = new URL(value, location.href);
  const page = reset ? "/reset-password.html" : "/verify-email.html";
  if (url.pathname !== page || !url.searchParams.has("token")) return;
  const link = document.createElement("a");
  link.id = "demo-link";
  link.href = page + url.search;
  link.textContent = reset ? "Reset your password" : "Verify email and sign in";
  status.textContent = "Local inbox · ";
  status.append(link);
  link.focus();
}

// These exact agency pages are approved only for the corresponding state's coverage details.
const coverageSources = {
  GA: "https://www.tcsg.edu/warn-public-view/",
  KS: "https://www.kansasworks.com/search/warn_lookups/new",
  ND: "https://www.jobsnd.com/documents",
  SC: "https://scworks.org/employer/employer-programs/risk-closing/layoff-notification-reports",
  VT: "https://www.vermontjoblink.com/search/warn_lookups/new",
};

// Individual agency records have different paths from the state directories.
const filingSources = {
  GA: /^https:\/\/www\.tcsg\.edu\/warn-public-view\/entry\/[0-9]+\/?$/,
  KS: /^https:\/\/www\.kansasworks\.com\/search\/warn_lookups\/[0-9]+$/,
  SC: /^https:\/\/scworks\.org\/sites\/scworks\/files\/[A-Za-z0-9_%.-]+\.pdf$/i,
  VT: /^https:\/\/www\.vermontjoblink\.com\/search\/warn_lookups\/[0-9]+$/,
};

function officialLink(value, text = "Official source", coverageCode) {
  if (!value) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password) return null;
    if (!url.hostname.endsWith(".gov") && value !== coverageSources[coverageCode]
        && !filingSources[coverageCode]?.test(url.href)) return null;
    const link = document.createElement("a");
    link.href = url.href;
    link.rel = "noopener noreferrer";
    link.target = "_blank";
    link.textContent = text;
    return link;
  } catch {
    return null;
  }
}

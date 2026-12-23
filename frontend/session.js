const authToken = localStorage.getItem("warnwatcher_auth_token");
const authEmail = localStorage.getItem("warnwatcher_auth_email");
const authSummary = document.getElementById("auth-summary");
const logoutButton = document.getElementById("logout");
let roleRequest;

function currentSession() {
  return authToken && localStorage.getItem("warnwatcher_auth_token") === authToken;
}

function clearSessionView() {
  roleRequest?.abort();
  document.getElementById("admin-link")?.remove();
  authSummary.textContent = "";
  window.dispatchEvent(new Event("session-cleared"));
}

function handleUnauthorized() {
  clearSessionView();
  // A slow 401 or a restored page must not sign out a replacement session.
  if (localStorage.getItem("warnwatcher_auth_token") === authToken) {
    localStorage.removeItem("warnwatcher_auth_token");
    localStorage.removeItem("warnwatcher_auth_email");
  }
  window.location.replace("./signup.html");
}

async function showSession() {
  if (!currentSession()) return handleUnauthorized();
  authSummary.textContent = authEmail ? `Signed in as ${authEmail}` : "Signed in";
  // The users endpoint checks the role itself on every page.
  if (document.getElementById("admin-users")) return;
  const request = roleRequest = new AbortController();
  const timeout = setTimeout(() => request.abort(), 10000);
  try {
    const response = await fetch(apiBase + "/me", {
      headers: {Authorization: `Bearer ${authToken}`},
      cache: "no-store", redirect: "error", credentials: "omit", signal: request.signal,
    });
    if (request.signal.aborted || !currentSession()) return;
    if (response.status === 401) return handleUnauthorized();
    if (!response.ok || (await response.json()).role !== "admin") return;
    if (request.signal.aborted || !currentSession()) return;
    const link = document.createElement("a");
    link.id = "admin-link";
    link.href = "./admin.html";
    link.textContent = "Administration";
    logoutButton.before(link);
  } catch {
    // Keep watch tools available without granting a link on a failed role check.
  } finally {
    clearTimeout(timeout);
  }
}

logoutButton.addEventListener("click", handleUnauthorized);
window.addEventListener("storage", event => {
  if ((event.key === null || event.key === "warnwatcher_auth_token") && !currentSession()) {
    handleUnauthorized();
  }
});
window.addEventListener("pagehide", clearSessionView);
window.addEventListener("pageshow", event => {
  if (event.persisted) void showSession();
});
void showSession();

async function loadAlertStates() {
  if (isDemo) return [["CA", "California"], ["NC", "North Carolina"]];
  try {
    const response = await fetch("./coverage.json", {cache: "no-cache", signal: AbortSignal.timeout(5000)});
    if (!response.ok) throw new Error();
    const {jurisdictions} = await response.json();
    return jurisdictions.filter(isLiveCoverage).map(({code, name}) => [code, name]);
  } catch {
    // Offer ALL and any saved selection until specific states can be confirmed.
    return [];
  }
}

function stateControl(current, alertStates) {
  const select = document.createElement("select");
  select.name = "state";
  const states = new Map([["ALL", "All monitored states"], ...alertStates]);
  // Keep a legacy selection visible without offering it on other watches.
  if (current && !states.has(current)) states.set(current, current + " (saved)");
  for (const [code, label] of states) {
    const selected = code === (current || "ALL");
    select.add(new Option(label, code, selected, selected));
  }
  return select;
}

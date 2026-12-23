const table = document.getElementById("admin-users");
const rows = table.tBodies[0];
const statusEl = document.getElementById("status");
const refresh = document.getElementById("refresh");
const pagination = document.getElementById("pagination");
const pageNumber = document.getElementById("page-number");
const previous = document.getElementById("previous");
const next = document.getElementById("next");
const sections = document.getElementById("admin-sections");
const usersButton = document.getElementById("show-users");
const collectorsButton = document.getElementById("show-collectors");
const dateFormat = new Intl.DateTimeFormat("en-US", {
  dateStyle: "medium", timeStyle: "short", hourCycle: "h23", timeZone: "UTC",
});

// Retain only cursors in memory. Each page, including Previous, rechecks access.
let cursors = [null];
let page = 0;
let refreshPage = 0;
let pending;

function timestamp(value) {
  const time = document.createElement("time");
  if (validCoverageDate(value)) {
    time.dateTime = value;
    time.textContent = dateFormat.format(new Date(value));
  } else {
    time.textContent = "Unknown";
  }
  return time;
}

function userRow(user) {
  const row = document.createElement("tr");
  row.setAttribute("role", "row");
  const email = document.createElement("th");
  email.setAttribute("role", "rowheader");
  email.scope = "row";
  email.textContent = user.email;
  row.append(email);

  function addCell(content) {
    const cell = row.insertCell();
    cell.setAttribute("role", "cell");
    cell.dataset.label = table.tHead.rows[0].cells[cell.cellIndex].textContent;
    cell.append(content);
  }
  addCell(user.role === "admin" ? "Admin" : "User");
  addCell(timestamp(user.created_at));
  const verification = document.createElement("div");
  const badge = document.createElement("span");
  const verified = user.email_verified;
  badge.textContent = verified === true ? "Verified" : verified === false ? "Unverified" : "Unknown";
  badge.className = "verification " + badge.textContent.toLowerCase();
  verification.append(badge);
  if (verified === true && validCoverageDate(user.email_verified_at)) {
    verification.append(timestamp(user.email_verified_at));
  }
  addCell(verification);
  addCell(`${user.active_company_count} of ${user.company_count} active`);
  return row;
}

function clearList() {
  pending?.abort();
  pending = null;
  table.hidden = pagination.hidden = refresh.hidden = true;
  rows.replaceChildren();
  statusEl.textContent = pageNumber.textContent = "";
  cursors = [null];
  page = refreshPage = 0;
}

function selectView(health) {
  usersButton.setAttribute("aria-pressed", String(!health));
  collectorsButton.setAttribute("aria-pressed", String(health));
}

function clearAdmin() {
  clearList();
  collectorHealth.clear();
  sections.hidden = true;
  selectView(false);
}

async function adminRequest(path, body, request) {
  const response = await fetch(apiBase + "/admin/" + path, {
    method: "POST",
    headers: {"Content-Type": "application/json", Authorization: `Bearer ${authToken}`},
    body: JSON.stringify(body),
    cache: "no-store", redirect: "error", credentials: "omit", signal: request.signal,
  });
  if (request.signal.aborted || !currentSession()) throw new Error();
  if (response.status === 401) handleUnauthorized();
  if (response.status === 403) {
    clearAdmin();
    statusEl.textContent = "Administrator access is required.";
  }
  if (!response.ok) {
    const error = new Error();
    error.status = response.status;
    if (response.status === 503) error.disabled = (await response.json()).code === "disabled";
    throw error;
  }
  return response.json();
}

async function loadPage(target, focus = true) {
  if (!currentSession() || pending) return;
  const cursor = cursors[target];
  const request = pending = new AbortController();
  const timeout = setTimeout(() => request.abort(), 15000);
  table.hidden = pagination.hidden = true;
  rows.replaceChildren();
  refresh.disabled = true;
  statusEl.textContent = "Loading accounts…";
  if (focus) statusEl.focus();

  try {
    const {users, next_cursor} = await adminRequest("users", cursor ? {cursor} : {}, request);
    if (pending !== request || !currentSession()) return;
    sections.hidden = false;
    rows.replaceChildren(...users.map(userRow));
    page = target;
    cursors.length = page + 1;
    if (next_cursor) cursors.push(next_cursor);
    previous.disabled = page === 0;
    next.disabled = !next_cursor;
    table.hidden = !users.length;
    pagination.hidden = previous.disabled && next.disabled;
    pageNumber.textContent = "Page " + (page + 1);
    const count = users.length + (users.length === 1 ? " account" : " accounts");
    statusEl.textContent = users.length || !pagination.hidden
      ? pageNumber.textContent + " · " + count
      : "No accounts found.";
    refresh.textContent = "Refresh list";
    refreshPage = 0;
    refresh.hidden = false;
  } catch {
    if (pending !== request || !currentSession()) return;
    statusEl.textContent = "Couldn’t load accounts. Please try again.";
    refresh.textContent = "Try again";
    refresh.hidden = false;
    refreshPage = target;
  } finally {
    clearTimeout(timeout);
    if (pending === request) {
      pending = null;
      refresh.disabled = false;
    }
  }
}

previous.addEventListener("click", () => loadPage(page - 1));
next.addEventListener("click", () => loadPage(page + 1));
refresh.addEventListener("click", () => loadPage(refreshPage));
usersButton.addEventListener("click", () => {
  if (usersButton.getAttribute("aria-pressed") === "true") return;
  collectorHealth.clear();
  selectView(false);
  void loadPage(0);
});
collectorsButton.addEventListener("click", () => {
  if (collectorsButton.getAttribute("aria-pressed") === "true") return;
  clearList();
  selectView(true);
  void collectorHealth.load();
});
window.addEventListener("session-cleared", clearAdmin);
window.addEventListener("pageshow", event => {
  if (event.persisted) void loadPage(0, false);
});
void loadPage(0, false);

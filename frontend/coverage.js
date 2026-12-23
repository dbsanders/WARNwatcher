const table = document.getElementById("coverage-table");
const search = document.getElementById("state-search");
const message = document.querySelector("#coverage-list [role=status]");
const statuses = {
  demo: "Demo only",
  shadow: "Testing",
  healthy: "Healthy",
  retrying: "Check delayed",
  overdue: "Check overdue",
  failing: "Repeated failures",
  unverified: "Unverified",
  disabled: "Alerts off",
  research: "Not monitored",
};
const calendarDate = new Intl.DateTimeFormat("en-US", {
  month: "short", day: "numeric", year: "numeric", timeZone: "UTC",
});
const filingDates = new Map([
  ["notice", {description: "Notice date"}],
  ["received", {label: "Received", description: "Received by agency"}],
  ["submitted", {label: "Submitted", description: "Submitted to agency"}],
  ["posted", {label: "Posted", description: "Posted by agency"}],
  ["processed", {label: "Processed", description: "Processed by agency"}],
]);

function dateValue(value, includeTime = false) {
  if (!validCoverageDate(value)) return null;
  const date = new Date(value);
  const time = document.createElement("time");
  const iso = date.toISOString();
  const timestamp = includeTime && value.length > 10;
  time.dateTime = timestamp ? iso : iso.slice(0, 10);
  time.textContent = calendarDate.format(date);
  if (timestamp) time.textContent += " · " + iso.slice(11, 16) + " UTC";
  return time;
}

function sourceDetails(state, mode) {
  const row = document.createElement("tr");
  row.id = "details-" + state.code;
  row.hidden = true;
  const cell = row.insertCell();
  cell.colSpan = 4;
  cell.className = "source-details";
  const details = document.createElement("dl");
  const fields = [
    ["Expected cadence", state.cadence || "Unknown"],
    ["Coverage start", dateValue(state.coverage_start)],
    ["Agency", officialLink(state.source_url, "Official source ↗", state.code) || "No verified source"],
    ["Last attempt", dateValue(state.last_attempt, true)],
    ["Last successful validation", dateValue(state.last_success, true)],
    ["Last data change", dateValue(state.last_change, true)],
  ];
  if (mode) {
    details.dataset.mode = mode;
    fields.unshift(["Email alerts", mode === "alerts" ? "On" : "Off"]);
    fields.push(["Filing date type", filingDates.get(state.filing_date_basis)?.description]);
  }
  for (const [name, value] of fields) {
    const pair = document.createElement("div");
    const term = document.createElement("dt");
    term.textContent = name;
    const description = document.createElement("dd");
    description.append(value ?? "—");
    pair.append(term, description);
    details.append(pair);
  }
  cell.append(details);
  return row;
}

function note(text) {
  const label = document.createElement("span");
  label.className = "source-note";
  label.textContent = text;
  return label;
}

function renderState(state) {
  const mode = coverageMode(state);
  const group = document.createElement("tbody");
  const row = group.insertRow();
  row.id = "state-" + state.code;
  row.dataset.code = state.code;
  const heading = document.createElement("th");
  heading.scope = "row";
  row.append(heading);

  const name = document.createElement("span");
  name.className = "state-name";
  name.textContent = state.name;
  const code = document.createElement("span");
  code.className = "state-code";
  code.setAttribute("aria-hidden", "true");
  code.textContent = state.code;
  if (state.status === "research") {
    heading.append(name, code);
  } else {
    const details = sourceDetails(state, mode);
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.append(name, code);
    toggle.setAttribute("aria-controls", details.id);
    toggle.setAttribute("aria-expanded", "false");
    toggle.addEventListener("click", () => {
      details.hidden = !details.hidden;
      toggle.setAttribute("aria-expanded", String(!details.hidden));
    });
    heading.append(toggle);
    group.append(details);
  }

  // A successful collection can return unchanged data. A failed attempt can't advance this date.
  const collected = dateValue(state.last_success);
  row.insertCell().append(collected ?? "—");
  const filing = row.insertCell();
  const date = dateValue(state.newest_notice_date);
  filing.append(date ?? "—");
  const basis = filingDates.get(state.filing_date_basis);
  if (date && basis?.label) filing.append(note(basis.label));
  const label = document.createElement("span");
  label.className = "source-status";
  label.dataset.status = state.status;
  if (mode) label.dataset.mode = mode;
  if (state.status === "healthy" && !collected) {
    label.dataset.status = "unverified";
  } else if (["healthy", "retrying", "overdue", "failing"].includes(state.status) && !mode) {
    label.dataset.status = state.alerts_enabled === false && state.collection_enabled === undefined ? "disabled" : "unverified";
  }
  label.textContent = statuses[label.dataset.status] || statuses.unverified;
  if (["demo", "shadow"].includes(state.status) && state.check_status) {
    const health = state.check_status === "healthy" && !collected ? "unverified" : state.check_status;
    if (["overdue", "failing"].includes(health)) label.dataset.status = health;
    label.textContent += " · " + (statuses[health] || statuses.unverified);
  }
  const status = row.insertCell();
  status.append(label);
  if (mode && state.collection_enabled) status.append(note(mode === "alerts" ? "Alerts on" : "Alerts off"));
  return group;
}

function filterStates() {
  const query = search.value.trim().toLowerCase();
  const exactCode = /^[a-z]{2}$/.test(query) && document.getElementById("state-" + query.toUpperCase());
  let matches = 0;
  for (const group of table.tBodies) {
    const state = group.rows[0];
    group.hidden = exactCode ? state !== exactCode
      : !state.querySelector(".state-name").textContent.toLowerCase().includes(query);
    if (!group.hidden) matches++;
  }
  table.hidden = !matches;
  message.textContent = matches ? "" : "No states found. Try a state name or two-letter abbreviation.";
}

function showLinkedState() {
  if (!/^#state-[A-Z]{2}$/.test(location.hash)) return;
  const row = document.getElementById(location.hash.slice(1));
  if (!row) return;
  search.value = "";
  filterStates();
  const toggle = row.querySelector("button");
  if (toggle) {
    if (toggle.getAttribute("aria-expanded") === "false") toggle.click();
    toggle.focus({preventScroll: true});
  }
  // Keep both the linked state and its newly opened source details in view.
  row.closest("tbody").scrollIntoView({block: "nearest"});
}

async function loadCoverage() {
  try {
    const response = await fetch("./coverage.json", {cache: "no-cache"});
    if (!response.ok) throw new Error();
    const { jurisdictions } = await response.json();
    if (jurisdictions.length !== 51 || new Set(jurisdictions.map(state => state.code)).size !== 51) throw new Error();
    // Show available states first, then other sources with details, preserving alphabetical order.
    const rank = state => {
      const mode = coverageMode(state);
      if (mode) return mode === "alerts" ? 0 : 1;
      return state.status === "research" ? 3 : 2;
    };
    jurisdictions.sort((a, b) => rank(a) - rank(b));
    table.append(...jurisdictions.map(renderState));
    search.hidden = false;
    search.addEventListener("input", filterStates);
    filterStates();
    // Map links can arrive before the asynchronous table has been populated.
    window.addEventListener("hashchange", showLinkedState);
    showLinkedState();
  } catch {
    message.textContent = "Coverage is unavailable. Please try again later.";
  }
}

void loadCoverage();

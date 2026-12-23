// Private, on-demand view. The directory and health views discard their data
// on every switch, sign-out, navigation and change of account.
const collectorHealth = (() => {
  const byId = id => document.getElementById(id);
  const panel = byId("collector-health");
  const summary = byId("health-summary");
  const refreshButton = byId("refresh-health");
  const results = byId("collector-results");
  const table = byId("collector-table");
  const header = table.tHead.rows[0];
  const sort = byId("health-sort");
  const direction = byId("health-direction");
  const dialog = byId("incident-dialog");
  const title = byId("incident-title");
  const message = byId("incident-message");
  const fields = byId("incident-fields");
  const close = byId("close-incident");
  const retry = byId("retry-repair");
  const confirmation = byId("retry-confirmation");
  const confirm = byId("confirm-retry");
  const reasons = new Map([
    ["MANUAL_REVIEW", "This collector needs manual review."],
    ["FAILURE_CHANGED", "The failure changed during investigation. Review the latest report."],
    ["OPERATOR_SUPPRESSED", "An administrator paused automated repairs and notifications for this incident."],
    ["DRY_RUN_COMPLETE", "The repair simulation finished. No changes were published."],
    ["INELIGIBLE", "This incident does not qualify for automated repair."],
    ["ATTEMPT_LIMIT", "This incident reached its repair attempt limit."],
    ["DISABLED", "A change to the repair settings stopped this attempt."],
    ["WORKFLOW_TIMEOUT", "The repair ran out of time."],
    ["WORKFLOW_DELAYED", "The repair workflow started too late to run safely."],
    ["DISPATCH_FAILED", "The service couldn’t confirm that GitHub received the repair request."],
    ["VALIDATION_OR_WORKFLOW_FAILED", "The repair workflow or its validation checks failed."],
    ["AMBIGUOUS_CHANGE", "The report changed in a way that needs human review."],
    ["REPRODUCTION_FAILED", "The repair workflow couldn’t reproduce the collector failure."],
    ["VALIDATION_FAILED", "The proposed repair failed validation."],
    ["OUT_OF_SCOPE", "The proposed repair would change files or behavior outside the approved scope."],
    ["PROPOSAL_FAILED", "The workflow couldn’t produce a repair proposal."],
    ["PUBLICATION_FAILED", "The workflow couldn’t confirm publication of the draft pull request."],
  ]);
  const metrics = [
    ["parsed", "Rows parsed"], ["previous_accepted", "Previously accepted"],
    ["accepted", "Filings accepted"], ["rejected", "Filings rejected"],
    ["input_tokens", "Input tokens"], ["output_tokens", "Output tokens"],
    ["repair_attempts", "Repair attempts"], ["estimated_micro_usd", "Estimated API cost"],
  ];
  const dollars = new Intl.NumberFormat("en-US", {style: "currency", currency: "USD", maximumFractionDigits: 6});
  const columns = [
    ["state", "State"], ["status", "Status"], ["last_success", "Last success"],
    ["last_attempt", "Last attempt"], ["failures", "Consecutive failures"], ["records_accepted", "Last record count"],
    ["failure_category", "Failure category"], ["incident_id", "Active incident"],
    ["repair_status", "Repair status"], ["pr_url", "Pull request"], ["last_recovery", "Last recovery"],
  ];
  let collectors = [];
  let selected;
  let pending;
  let sortKey = "state";
  let ascending = true;

  function clearDialog() {
    dialog.close();
    fields.replaceChildren();
    title.textContent = message.textContent = "";
    retry.hidden = confirmation.hidden = true;
    close.disabled = false;
    selected = null;
  }

  function clear() {
    pending?.abort();
    pending = null;
    clearDialog();
    panel.hidden = refreshButton.hidden = summary.hidden = results.hidden = true;
    delete statusEl.dataset.tone;
    summary.replaceChildren();
    table.tBodies[0].replaceChildren();
    collectors = [];
  }

  async function request(operation, body) {
    if (pending || !currentSession()) return;
    const controller = pending = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    refreshButton.disabled = true;
    try {
      const result = await adminRequest("collectors" + operation, body, controller);
      if (pending === controller && currentSession()) return result;
    } catch (error) {
      if (pending === controller && currentSession()) throw error;
    } finally {
      clearTimeout(timeout);
      if (pending === controller) {
        pending = null;
        refreshButton.disabled = false;
      }
    }
  }

  function label(value) {
    if (!value) return "—";
    if (value === "INVESTIGATING") return "Queued";
    return value.toLowerCase().replaceAll("_", " ").replace(/^(?:http|dns|tls|captcha|pr)\b|^.|5xx/g,
      word => word.toUpperCase());
  }

  function github(value, type) {
    if (typeof value !== "string") return "—";
    const match = /^https:\/\/github\.com\/dbsanders\/WARNwatcher\/(pull|actions\/runs)\/([1-9]\d{0,18})$/.exec(value);
    if (!match || match[1] !== type) return "—";
    const link = document.createElement("a");
    link.href = value;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = type === "pull" ? "#" + match[2] : "View run";
    return link;
  }

  function pair(name, value) {
    const item = document.createElement("div");
    const term = document.createElement("dt");
    const detail = document.createElement("dd");
    term.textContent = name;
    detail.append(value);
    item.append(term, detail);
    return item;
  }

  function summarize(recovered) {
    const count = predicate => collectors.filter(predicate).length;
    summary.replaceChildren(
      pair("Healthy", count(row => row.status === "healthy")),
      pair("Delayed", count(row => row.status === "delayed")),
      pair("Failed", count(row => row.status === "failed")),
      pair("Open incidents", count(row => row.incident_id)),
      pair("Repairs in progress", count(row => ["REPAIR_REQUESTED", "REPAIR_IN_PROGRESS"].includes(row.repair_status))),
      pair("Awaiting review", count(row => ["PR_CREATED", "AWAITING_REVIEW"].includes(row.repair_status))),
      pair("Recovered incidents", recovered),
    );
    summary.hidden = false;
  }

  function content(row, key) {
    const value = row[key];
    if (value == null) return "—";
    if (key.startsWith("last_")) return timestamp(value);
    if (key === "status") {
      const badge = document.createElement("span");
      badge.className = "verification health-" + value;
      badge.textContent = label(value);
      return badge;
    }
    if (key === "pr_url") return github(value, "pull");
    if (key === "incident_id") {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "text-button";
      button.textContent = value;
      button.setAttribute("aria-haspopup", "dialog");
      button.addEventListener("click", () => inspect(row.state, value));
      return button;
    }
    if (key === "failure_category" || key === "repair_status") return label(value);
    return value;
  }

  function renderRow(row) {
    const tr = document.createElement("tr");
    tr.setAttribute("role", "row");
    for (const [key, name] of columns) {
      const cell = document.createElement(key === "state" ? "th" : "td");
      if (key === "state") cell.scope = "row";
      cell.setAttribute("role", key === "state" ? "rowheader" : "cell");
      cell.dataset.label = name;
      cell.append(content(row, key));
      tr.append(cell);
    }
    return tr;
  }

  function sortBy(key, asc = true) {
    ascending = asc;
    sort.value = sortKey = key;
    direction.textContent = ascending ? "Ascending" : "Descending";
    for (const th of header.cells) {
      if (th.dataset.key === key) th.setAttribute("aria-sort", ascending ? "ascending" : "descending");
      else th.removeAttribute("aria-sort");
    }
    // Unknown values stay last in either direction. Use the underlying UTC
    // instant and numeric counts rather than the formatted labels.
    collectors.sort((a, b) => {
      let left = a[key], right = b[key];
      const tie = a.state.localeCompare(b.state);
      if (left == null || right == null) return left == null ? (right == null ? tie : 1) : -1;
      if (key.startsWith("last_")) {
        left = Date.parse(left);
        right = Date.parse(right);
      }
      const order = typeof left === "number" ? left - right : left.localeCompare(right, "en", {numeric: true});
      return (ascending ? order : -order) || tie;
    });
    table.tBodies[0].replaceChildren(...collectors.map(renderRow));
  }

  function displayTable() {
    if (!header.cells.length) {
      for (const [key, name] of columns) {
        const th = document.createElement("th");
        th.scope = "col";
        th.dataset.key = key;
        th.setAttribute("role", "columnheader");
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = name;
        button.addEventListener("click", () => sortBy(key, key === sortKey ? !ascending : true));
        th.append(button);
        header.append(th);
        sort.add(new Option(name, key));
      }
    }
    sortBy(sortKey, ascending);
    results.hidden = !collectors.length;
  }

  async function load(notice = "") {
    if (pending || !currentSession()) return;
    clear();
    panel.hidden = refreshButton.hidden = false;
    statusEl.textContent = "Loading collector health…";
    statusEl.focus();
    try {
      const response = await request("", {});
      if (!response) return;
      collectors = response.collectors;
      summarize(response.recovered_incidents);
      displayTable();
      statusEl.textContent = notice || (collectors.length ? "" : "No collectors are enabled.");
    } catch (error) {
      statusEl.dataset.tone = error.disabled ? "neutral" : "warning";
      statusEl.textContent = error.disabled ? "Collector monitoring is disabled."
        : [notice, "Couldn’t load collector health. Try refreshing."].filter(Boolean).join(" ");
    }
  }

  async function inspect(state, incident_id) {
    if (pending || !currentSession()) return;
    selected = {state, incident_id};
    title.textContent = incident_id;
    message.textContent = "Loading incident…";
    dialog.showModal();
    try {
      const data = await request("/detail", selected);
      if (!data) return;
      const item = data.incident;
      if (item.incident_id !== incident_id || item.state !== state) throw new Error();
      fields.replaceChildren(
        pair("State", item.state), pair("Incident status", label(item.status)),
        pair("Failure category", label(item.failure_category)), pair("Failures", item.failures),
        pair("First seen", timestamp(item.first_seen)), pair("Last seen", timestamp(item.last_seen)),
      );
      for (const [key, name] of metrics) {
        const value = item[key];
        if (!Number.isSafeInteger(value) || value < 0) continue;
        fields.append(pair(name, key === "estimated_micro_usd"
          ? dollars.format(value / 1_000_000) : value.toLocaleString("en-US")));
      }
      if (item.last_recovery) fields.append(pair("Last recovery", timestamp(item.last_recovery)));
      const workflow = github(item.workflow_url, "actions/runs");
      const pull = github(item.pr_url, "pull");
      if (workflow !== "—") fields.append(pair("Workflow", workflow));
      if (pull !== "—") fields.append(pair("Pull request", pull));
      retry.hidden = item.can_retry !== true;
      message.textContent = reasons.get(item.reason) || "";
    } catch (error) {
      message.textContent = error.status === 404 ? "Incident unavailable. Refresh collector health."
        : "Couldn’t load this incident. Please try again.";
    }
  }

  function dismiss() {
    if (close.disabled) return;
    pending?.abort();
    pending = null;
    refreshButton.disabled = false;
    clearDialog();
  }

  async function requestRetry() {
    if (!selected || pending || confirmation.hidden || !currentSession()) return;
    close.disabled = confirmation.hidden = true;
    message.textContent = "Requesting a repair retry…";
    try {
      const response = await request("/retry", selected);
      if (!response) return;
      if (response.accepted !== true) throw new Error();
      await load("Repair retry requested for " + selected.incident_id + ".");
    } catch (error) {
      close.disabled = false;
      close.focus();
      message.textContent = error.status === 409 || error.status === 404 || error.disabled
        ? "This incident can’t be retried now. Refresh collector health for its latest status."
        : "Couldn’t confirm the retry. Refresh collector health before trying again.";
    }
  }

  refreshButton.addEventListener("click", () => load());
  sort.addEventListener("change", () => sortBy(sort.value));
  direction.addEventListener("click", () => sortBy(sortKey, !ascending));
  close.addEventListener("click", dismiss);
  dialog.addEventListener("cancel", event => {
    event.preventDefault();
    dismiss();
  });
  retry.addEventListener("click", () => {
    retry.hidden = true;
    byId("retry-description").textContent = isDemo
      ? "Simulate a repair retry? This changes only the sample incident in memory."
      : "Request another automated repair? This can use API credits and GitHub Actions minutes. You’ll review any proposed changes.";
    confirmation.hidden = false;
    byId("cancel-retry").focus();
  });
  byId("cancel-retry").addEventListener("click", () => {
    confirmation.hidden = true;
    retry.hidden = false;
    retry.focus();
  });
  confirm.addEventListener("click", requestRetry);

  return {clear, load};
})();

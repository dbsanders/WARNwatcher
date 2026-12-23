const listEl = document.getElementById("subscriptions-list");
const statusEl = document.getElementById("status");
const refreshBtn = document.getElementById("refresh");

const subscriptionsForm = document.getElementById("subscriptions-form");
const saveAllBtn = document.getElementById("save-all");

let originalByWatchId = new Map();

refreshBtn.addEventListener("click", () => {
  void loadSubscriptions();
});

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function normalizeSubscription(subscription) {
  return {
    watch_id: String(subscription.watch_id || ""),
    company: String(subscription.company || "").trim(),
    state: String(subscription.state || "CA").trim().toUpperCase(),
    min_employees: Number(subscription.min_employees || 0),
    is_enabled: Boolean(subscription.is_enabled),
  };
}

function setSaveEnabled(enabled) {
  saveAllBtn.disabled = !enabled;
}

function getCurrentRows() {
  const rows = Array.from(listEl.querySelectorAll("tbody tr"));
  return rows.map((row) => ({
    watch_id: String(row.dataset.watchId || ""),
    company: String(row.querySelector('input[name="company"]')?.value || "").trim(),
    state: String(row.querySelector('[name="state"]')?.value || "CA").trim().toUpperCase(),
    min_employees: Number(row.querySelector('input[name="min_employees"]')?.value || 0),
    is_enabled: Boolean(row.querySelector('input[name="is_enabled"]')?.checked),
  }));
}

function getChangedRows() {
  const rows = getCurrentRows();
  return rows.filter((row) => {
    const original = originalByWatchId.get(row.watch_id);
    if (!original) {
      return false;
    }
    return (
      row.company !== original.company ||
      row.state !== original.state ||
      row.min_employees !== original.min_employees ||
      row.is_enabled !== original.is_enabled
    );
  });
}

function handleEdit() {
  setSaveEnabled(getChangedRows().length > 0);
}

function renderTable(subscriptions, alertStates) {
  if (!subscriptions.length) {
    listEl.innerHTML = '<p class="muted">No subscriptions yet.</p>';
    setSaveEnabled(false);
    return;
  }

  const rows = subscriptions
    .map(
      (sub) => `
      <tr data-watch-id="${escapeHtml(sub.watch_id)}">
        <td><label>Company<input name="company" type="text" required value="${escapeHtml(sub.company)}" /></label></td>
        <td><label>State${stateControl(sub.state, alertStates).outerHTML}</label></td>
        <td><label>Min employees<input name="min_employees" type="number" min="0" value="${Number(sub.min_employees)}" /></label></td>
        <td><label class="enabled-cell">Enabled<input name="is_enabled" type="checkbox" ${sub.is_enabled ? "checked" : ""} /></label></td>
        <td><button type="button" class="danger row-delete-btn">Delete</button></td>
      </tr>
    `,
    )
    .join("");

  listEl.innerHTML = `
    <div class="subscriptions-table-wrap">
      <table class="subscriptions-table">
        <tbody>${rows}</tbody>
      </table>
    </div>
  `;

  listEl.querySelectorAll("input, select").forEach((input) => {
    input.addEventListener("input", handleEdit);
    input.addEventListener("change", handleEdit);
  });

  listEl.querySelectorAll(".row-delete-btn").forEach((button) => {
    button.addEventListener("click", async (event) => {
      const row = event.target.closest("tr");
      const watchId = String(row?.dataset.watchId || "");
      if (!watchId) {
        return;
      }
      await deleteSubscription(watchId);
    });
  });

  setSaveEnabled(false);
}

async function loadSubscriptions() {
  statusEl.textContent = "Loading subscriptions...";
  try {
    const [res, alertStates] = await Promise.all([
      fetch(`${apiBase}/subscriptions`, {headers: {Authorization: `Bearer ${authToken}`}}),
      loadAlertStates(),
    ]);
    const body = await res.json();
    if (res.status === 401) {
      handleUnauthorized();
      return;
    }
    if (!res.ok) {
      statusEl.textContent = `Error: ${body.message || "request failed"}`;
      return;
    }

    const subscriptions = (Array.isArray(body.subscriptions) ? body.subscriptions : []).map(normalizeSubscription);
    originalByWatchId = new Map(subscriptions.map((sub) => [sub.watch_id, sub]));
    renderTable(subscriptions, alertStates);
    statusEl.textContent = `${subscriptions.length} ${subscriptions.length === 1 ? "watch" : "watches"} loaded.`;
  } catch (_err) {
    statusEl.textContent = "Network error. Try again.";
  }
}

subscriptionsForm.addEventListener("submit", async (event) => {
  event.preventDefault();

  const changedRows = getChangedRows();
  if (!changedRows.length) {
    statusEl.textContent = "No changes to save.";
    return;
  }

  statusEl.textContent = "Saving changes...";
  saveAllBtn.disabled = true;

  try {
    for (const row of changedRows) {
      // A pause or threshold edit must not replace legacy patterns or state lists.
      const original = originalByWatchId.get(row.watch_id);
      const edits = Object.fromEntries(Object.entries(row).filter(([key, value]) => original[key] !== value));
      const res = await fetch(`${apiBase}/subscriptions/${encodeURIComponent(row.watch_id)}`, {
        method: "PUT",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${authToken}`,
        },
        body: JSON.stringify(edits),
      });

      const body = await res.json();
      if (res.status === 401) {
        handleUnauthorized();
        return;
      }
      if (!res.ok) {
        statusEl.textContent = `Error: ${body.message || "request failed"}`;
        return;
      }
    }

    statusEl.textContent = `Saved ${changedRows.length} subscription(s).`;
    await loadSubscriptions();
  } catch (_err) {
    statusEl.textContent = "Network error. Try again.";
  } finally {
    handleEdit();
  }
});

async function deleteSubscription(watchId) {
  statusEl.textContent = "Deleting subscription...";
  try {
    const res = await fetch(`${apiBase}/subscriptions/${encodeURIComponent(watchId)}`, {
      method: "DELETE",
      headers: {
        Authorization: `Bearer ${authToken}`,
      },
    });
    const body = await res.json();
    if (res.status === 401) {
      handleUnauthorized();
      return;
    }
    if (!res.ok) {
      statusEl.textContent = `Error: ${body.message || "request failed"}`;
      return;
    }
    statusEl.textContent = "Subscription deleted.";
    await loadSubscriptions();
  } catch (_err) {
    statusEl.textContent = "Network error. Try again.";
  }
}

if (authToken) void loadSubscriptions();

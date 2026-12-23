const listEl = document.getElementById("notices-list");
const statusEl = document.getElementById("status");
const refreshBtn = document.getElementById("refresh");

async function loadNotices() {
  statusEl.textContent = "Loading notices...";
  try {
    const res = await fetch(`${apiBase}/notices`, {
      method: "GET",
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

    const notices = Array.isArray(body.notices) ? body.notices : [];
    listEl.replaceChildren(...notices.map(item => renderFiling(item, true)));
    const truncated = body.truncated ? " Showing first 2000." : "";
    statusEl.textContent = `${notices.length} ${notices.length === 1 ? "notice" : "notices"} loaded.${truncated}`;
  } catch (_err) {
    statusEl.textContent = "Network error. Try again.";
  }
}

refreshBtn.addEventListener("click", () => {
  void loadNotices();
});

if (authToken) void loadNotices();

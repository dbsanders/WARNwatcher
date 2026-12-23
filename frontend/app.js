const form = document.getElementById("subscribe-form");
const statusEl = document.getElementById("status");
const preview = document.getElementById("preview");
const demoAlert = document.getElementById("demo-alert");
const inbox = document.getElementById("demo-inbox");

// Append choices without resetting the form or changing the user's selection.
void loadAlertStates().then(states => {
  for (const [code, name] of states) form.elements.state.add(new Option(name, code));
});

async function post(path, payload) {
  const result = await fetch(`${apiBase}/${path}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${authToken}`,
    },
    body: JSON.stringify(payload),
  });
  if (result.status === 401) {
    handleUnauthorized();
    return null;
  }
  const body = await result.json();
  if (!result.ok) {
    statusEl.textContent = body.message || "Request failed. Please try again.";
    return null;
  }
  return body;
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = form.querySelector("button");
  submit.disabled = true;
  statusEl.textContent = "Creating watch…";
  inbox.hidden = demoAlert.hidden = preview.hidden = true;
  const { company, state, min_employees } = form.elements;
  try {
    const body = await post("subscribe", {
      company: company.value.trim(),
      state: state.value.trim().toUpperCase() || "CA",
      min_employees: Number(min_employees.value),
    });
    if (!body) return;
    const count = body.existing_match_count;
    const result = count ? `${count} past ${count === 1 ? "match" : "matches"}.` : "No past matches.";
    statusEl.textContent = `Watch created for ${company.value.trim()}. ${result}`;
    if (body.immediate_email_sent) statusEl.textContent += " An email alert was sent.";
    if (body.immediate_email_error) statusEl.textContent += " The email alert failed.";
    const matches = body.existing_matches || [];
    document.getElementById("preview-title").textContent = matches.length === 1 ? "Latest past match" : "Past matches";
    document.getElementById("past-matches").replaceChildren(...matches.map(item => renderFiling(item)));
    preview.hidden = !matches.length;
    if (isDemo) {
      demoAlert.dataset.watchId = body.watch_id;
      demoAlert.hidden = false;
    }
    form.reset();
    statusEl.scrollIntoView({ block: "start" });
  } catch {
    statusEl.textContent = "Couldn’t confirm creation. Check Manage watches before trying again.";
  } finally {
    submit.disabled = false;
  }
});

if (isDemo) {
  demoAlert.addEventListener("click", async () => {
    demoAlert.disabled = true;
    try {
      const result = await post("demo/alert", { watch_id: demoAlert.dataset.watchId });
      if (!result) return;
      document.getElementById("demo-subject").textContent = result.subject;
      const message = document.getElementById("demo-body");
      message.replaceChildren();
      for (const part of result.body.split(/(https:\/\/[^\s]+)/g)) {
        const link = part.startsWith("https://") && officialLink(part, part);
        message.append(link || part);
      }
      inbox.hidden = false;
      inbox.focus();
    } catch {
      statusEl.textContent = "Couldn’t preview this email. Please try again.";
    } finally {
      demoAlert.disabled = false;
    }
  });
}

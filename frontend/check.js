// No form submission, URL parameters, analytics or storage of the input list.
// The same public sample loads once for every visitor, before any comparison.
const byId = id => document.getElementById(id);
const names = byId("names");
const csv = byId("csv");
const results = byId("results");
const defaultFileHint = byId("file-info").textContent;
let notices;
let matches = [];
let review;
let saving = false;

function count(n, single, plural = single + "s") {
  return n.toLocaleString("en-US") + " " + (n === 1 ? single : plural);
}

async function loadSample() {
  try {
    const response = await fetch("./checker-notices.json", {credentials: "omit"});
    if (!response.ok) throw new Error();
    const data = await response.json();
    if (!Array.isArray(data.notices) || !data.notices.length || !data.notices.every(item =>
      item?.state === "NC" && item.notice_id && typeof item.company === "string" && item.company &&
      item.source_url?.startsWith("https://www.commerce.nc.gov/"))) throw new Error();
    const date = new Intl.DateTimeFormat("en-US", {dateStyle: "medium", timeZone: "UTC"}).format(new Date(data.as_of));
    notices = data.notices;
    byId("sample-scope").textContent =
      "Historical sample · " + count(notices.length, "North Carolina filing") +
      " as of " + date + ". This sample is separate from live alert coverage.";
    byId("compare").disabled = false;
  } catch {
    byId("sample-scope").textContent = "The filing sample is unavailable. Reload the page to try again.";
  }
}

function closeReview() {
  review = null;
  byId("review-panel").hidden = true;
  byId("choices").replaceChildren();
  byId("review").hidden = !localStorage.getItem("warnwatcher_auth_token");
  byId("review").disabled = false;
}

function discardResults() {
  closeReview();
  results.hidden = true;
  matches = [];
  byId("matches").replaceChildren();
  byId("unmatched").querySelector("ul").replaceChildren();
  byId("unmatched").open = false;
  byId("input-error").textContent = byId("import-status").textContent = "";
  byId("manage").hidden = true;
}

function resetInput(value = "") {
  discardResults();
  csv.value = "";
  byId("file-info").textContent = defaultFileHint;
  names.value = value;
}

names.addEventListener("input", () => {
  csv.value = "";
  byId("file-info").textContent = defaultFileHint;
  discardResults();
});
byId("choose").addEventListener("click", () => csv.click());
csv.addEventListener("change", () => {
  discardResults();
  if (csv.files.length) names.value = "";
  byId("file-info").textContent = csv.files[0]?.name || defaultFileHint;
});
byId("clear").addEventListener("click", () => {
  resetInput();
  names.focus();
});
byId("example").addEventListener("click", () => {
  resetInput("Family Dollar\nLowe’s\nNorthwind Foods\nLowe’s Companies, Inc.");
  names.focus();
});
window.addEventListener("pagehide", () => resetInput());

function renderComparison(parsed) {
  matches = CompanyList.match(parsed.companies, notices);
  const filings = matches.flatMap(match => match.notices);
  const missing = matches.filter(match => !match.notices.length);
  const found = matches.length - missing.length;
  byId("result-title").textContent = matches.length === 1
    ? (found ? "Company found in the sample" : "No match in the sample")
    : found + " of " + count(matches.length, "company", "companies") + " matched the sample";
  const closures = filings.filter(n => n.notice_label?.endsWith("closure")).length;
  const layoffs = filings.filter(n => n.notice_label?.toLowerCase().endsWith("layoff")).length;
  const totals = [count(closures, "site closure"), count(layoffs, "layoff")];
  if (filings.length > closures + layoffs) totals.push(count(filings.length - closures - layoffs, "other filing"));
  if (filings.length && filings.every(n => Number.isSafeInteger(n.employees_affected))) {
    const total = filings.reduce((sum, n) => sum + n.employees_affected, 0);
    totals.push(count(total, "employee") + " affected");
  }
  byId("totals").textContent = totals.join(" · ");
  byId("duplicates").textContent = parsed.duplicates ? count(parsed.duplicates, "duplicate name") + " combined." : "";
  byId("matches").replaceChildren(...filings.map(item => renderFiling(item)));
  const unmatched = byId("unmatched");
  unmatched.hidden = !missing.length;
  unmatched.querySelector("summary").textContent = count(missing.length, "company", "companies") + " without a match";
  unmatched.querySelector("ul").replaceChildren(...missing.map(({name}) => {
    const li = document.createElement("li");
    li.textContent = name;
    return li;
  }));
  results.hidden = false;
  byId("result-title").focus();
}

byId("compare").addEventListener("click", async () => {
  discardResults();
  const file = csv.files[0];
  if (file && (file.size > 1024 * 1024 || !/\.csv$/i.test(file.name))) {
    byId("input-error").textContent = "Choose a CSV file of 1 MiB or less.";
    return;
  }
  try {
    const text = file ? await file.text() : names.value;
    if (file !== csv.files[0]) return;
    renderComparison(CompanyList.parse(text, {csv: Boolean(file)}));
  } catch (error) {
    byId("input-error").textContent = error instanceof DOMException
      ? "Couldn’t read this file. Choose another CSV." : error.message;
  }
});

// Sign-in opens a separate tab so this page never needs to persist the list.
const tokenKey = "warnwatcher_auth_token";
function showAccount() {
  const signedIn = Boolean(localStorage.getItem(tokenKey));
  const link = byId("sign-in");
  link.textContent = signedIn ? "My watches" : "Sign in";
  link.href = signedIn ? "./subscriptions.html" : "./signup.html";
  byId("need-account").hidden = signedIn;
  byId("import-status").textContent = "";
  byId("manage").hidden = true;
  closeReview();
}

function expired(token) {
  if (localStorage.getItem(tokenKey) === token) {
    localStorage.removeItem(tokenKey);
    localStorage.removeItem("warnwatcher_auth_email");
  }
  showAccount();
  byId("import-status").textContent = "Your session expired. Sign in again to review watches.";
}

function updateSelection() {
  const n = review.options.filter(({box}) => box.checked).length;
  const available = review.options.filter(({box}) => !box.disabled).length;
  byId("select-all").hidden = available === 0 || available > review.remaining;
  byId("select-all").textContent = n === available ? "Deselect all" : "Select all available companies";
  byId("selection").textContent = n + " selected · " + review.remaining + " spaces available" +
    (n > review.remaining ? ". Select fewer names to continue." : "");
  byId("selection").classList.toggle("exceeded", n > review.remaining);
  byId("save-watches").disabled = !n || n > review.remaining;
}

byId("select-all").addEventListener("click", () => {
  const select = review.options.some(({box}) => !box.disabled && !box.checked);
  for (const {box} of review.options) if (!box.disabled) box.checked = select;
  updateSelection();
});
byId("cancel").addEventListener("click", closeReview);

byId("review").addEventListener("click", async () => {
  if (saving) return;
  const token = localStorage.getItem(tokenKey);
  if (!token) return showAccount();
  const current = {token, options: []};
  review = current;
  byId("review").disabled = true;
  byId("manage").hidden = true;
  byId("import-status").textContent = "Checking available watch slots…";
  try {
    const response = await fetch(apiBase + "/subscriptions", {headers: {Authorization: "Bearer " + token}});
    const data = await response.json();
    if (current !== review || token !== localStorage.getItem(tokenKey)) return;
    if (response.status === 401) return expired(token);
    if (!response.ok || !Number.isInteger(data.company_limit) || !Array.isArray(data.subscriptions)) throw new Error();
    const existing = new Set(data.subscriptions.map(sub => CompanyList.companyKey(sub.company)));
    review.remaining = Math.max(0, data.company_limit - existing.size);
    byId("account-limit").textContent = (localStorage.getItem("warnwatcher_auth_email") || "Your account") +
      " · " + existing.size + " of " + data.company_limit + " companies watched";
    for (const {name, key, notices} of matches) {
      const label = document.createElement("label");
      const box = document.createElement("input");
      box.type = "checkbox";
      box.disabled = existing.has(key) || review.remaining === 0;
      box.addEventListener("change", updateSelection);
      const info = document.createElement("span");
      info.textContent = existing.has(key) ? "Already watched" : count(notices.length, "past filing");
      label.append(box, name, info);
      byId("choices").append(label);
      review.options.push({name, box});
    }
    updateSelection();
    byId("import-status").textContent = "";
    byId("review").hidden = true;
    byId("review-panel").hidden = false;
    byId("review-heading").focus();
  } catch {
    if (current !== review) return;
    closeReview();
    byId("import-status").textContent = "Watch import is unavailable. Your list is still private.";
  }
});

// Each selected name is a separate, idempotent import. Stop at the first error.
// Never retry through ordinary signup or a legacy subscription endpoint.
byId("save-watches").addEventListener("click", async () => {
  if (!review || saving) return;
  const current = review;
  const selected = current.options.filter(({box}) => box.checked && !box.disabled);
  if (!selected.length || selected.length > current.remaining) return;
  saving = true;
  const controls = [names, csv, ...document.querySelectorAll(".check-input button, #review-panel button, #choices input")];
  const enabled = controls.filter(control => !control.disabled);
  enabled.forEach(control => { control.disabled = true; });
  const status = byId("import-status");
  let added = 0, skipped = 0;
  try {
    for (const {name} of selected) {
      if (review !== current || localStorage.getItem(tokenKey) !== current.token) return;
      status.textContent = "Saving watch " + (added + skipped + 1) + " of " + selected.length + "…";
      const response = await fetch(apiBase + "/subscribe", {
        method: "POST",
        headers: {"Content-Type": "application/json", Authorization: "Bearer " + current.token},
        body: JSON.stringify({company: name, state: "ALL", min_employees: 0, import_watch: true}),
      });
      if (review !== current) return;
      if (response.status === 401) return expired(current.token);
      if (response.status === 201) added++;
      else if (response.status === 200 && (await response.json()).already_watched) skipped++;
      else throw new Error();
    }
    status.textContent = count(added, "watch", "watches") + " saved." +
      (skipped ? " " + skipped + " already watched." : "") + " No past alerts sent.";
  } catch {
    if (review === current) status.textContent = added + " confirmed saved. Import stopped. Review existing watches before retrying.";
  } finally {
    saving = false;
    enabled.forEach(control => { control.disabled = false; });
    if (review === current) {
      closeReview();
      byId("manage").hidden = false;
      status.scrollIntoView({block: "center"});
    }
  }
});

window.addEventListener("storage", event => {
  if (event.key === tokenKey || event.key === null) showAccount();
});
showAccount();
void loadSample();

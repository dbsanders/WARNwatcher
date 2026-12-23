// Fully intercepted Playwright fixtures. No live API, AWS, or real user data.
const assert = require("node:assert/strict");
const {join} = require("node:path");
const {chromium} = require("playwright");

const tokenKey = "warnwatcher_auth_token";
const emailKey = "warnwatcher_auth_email";
const first = {
  email: "member@example.invalid", role: "user", email_verified: true,
  created_at: "2026-01-02T00:05:00Z", email_verified_at: "2026-01-02T01:00:00Z",
  company_count: 3, active_company_count: 2,
};
const pages = {
  start: {
    users: [
      first,
      {...first, email: "other@example.invalid", role: "admin", email_verified: false, email_verified_at: null},
      {...first, email: "<img src=x>@example.invalid", email_verified: null, created_at: null},
      ...Array.from({length: 22}, (_, n) => ({...first, email: "account" + n + "@example.invalid"})),
    ],
    next_cursor: "opaque-one",
  },
  "opaque-one": {users: [], next_cursor: "opaque-two"},
  "opaque-two": {users: [{...first, email: "last@example.invalid"}], next_cursor: null},
};
const incident = {state: "NC", incident_id: "WW-NC-20261222-001"};
const repo = "https://github.com/dbsanders/WARNwatcher";
const health = [
  {...incident, status: "failed", failures: 3, records_accepted: 63, last_success: "2026-12-19T15:00:00Z",
    last_attempt: "2026-12-22T15:00:00Z", failure_category: "MISSING_REQUIRED_COLUMNS",
    repair_status: "ESCALATED", incident_status: "ESCALATED"},
  {state: "CA", status: "healthy", failures: 0, records_accepted: 0, last_success: "2026-12-22T17:15:00Z",
    last_attempt: "2026-12-22T17:15:00Z", last_recovery: "2026-12-17T17:15:00Z"},
  {state: "TX", status: "delayed", failures: 1, records_accepted: null, last_attempt: "2026-12-22T14:00:00Z",
    failure_category: "HTTP_5XX", pr_url: "javascript:alert(1)"},
  {state: "OR", status: "failed", failures: 2, records_accepted: 7, last_success: "2026-12-21T11:30:00Z",
    last_attempt: "2026-12-22T11:30:00Z", failure_category: "DOCUMENT_CORRUPT",
    incident_id: "WW-OR-20261221-001", repair_status: "REPAIR_IN_PROGRESS", incident_status: "REPAIR_IN_PROGRESS"},
  {state: "FL", status: "failed", failures: 10, records_accepted: 122, last_success: "2026-11-28T11:00:00Z",
    last_attempt: "2026-12-22T11:00:00Z", failure_category: "SCHEMA_CHANGED", pr_url: repo + "/pull/12",
    incident_id: "WW-FL-20261221-001", repair_status: "AWAITING_REVIEW", incident_status: "AWAITING_REVIEW"},
];

async function fixture(browser, {local = false, signedIn = true, width = 1240} = {}) {
  const origin = local ? "http://127.0.0.1:8765" : "https://site.example.invalid";
  const api = local ? origin + "/api" : "https://api.warnwatcher.com";
  const storage = [{name: "warnwatcher_api_base", value: "https://untrusted.example.invalid"}];
  if (signedIn) storage.push({name: tokenKey, value: "fixture"}, {name: emailKey, value: "operator@example.invalid"});
  const context = await browser.newContext({
    serviceWorkers: "block", viewport: {width, height: 850}, timezoneId: "America/Los_Angeles",
    storageState: {cookies: [], origins: [{origin, localStorage: storage}]},
  });
  context.setDefaultTimeout(5000);
  const errors = [];
  context.on("page", page => page.on("pageerror", err => errors.push(err.message)));
  const state = {role: "admin", status: 200, me: 0, bodies: [], empty: false, token: "fixture",
    collectorCalls: [], collectorStatus: 200, retried: false};
  await context.route("**/*", async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.search || url.hash) errors.push("Unexpected query or fragment");
    if (url.origin === origin && /^\/[\w-]+\.(?:js|html|svg|css)$/.test(url.pathname)) {
      return route.fulfill({path: join(__dirname, "../frontend", url.pathname)});
    }
    if (url.href === origin + "/coverage.json") return route.fulfill({json: {jurisdictions: []}});
    const headers = {
      "Access-Control-Allow-Origin": origin,
      "Access-Control-Allow-Headers": "Authorization, Content-Type",
      "Access-Control-Allow-Methods": "GET, POST",
    };
    if (url.href === api + "/me" || url.href === api + "/admin/users" || url.href.startsWith(api + "/admin/collectors")) {
      if (request.method() === "OPTIONS") return route.fulfill({headers, status: 204});
      if (request.headers().authorization !== "Bearer " + state.token) errors.push("Unexpected credentials");
      if (url.href === api + "/me" && request.method() === "GET") {
        state.me++;
        return route.fulfill({headers, json: {role: state.role}});
      }
      if (url.href === api + "/admin/users" && request.method() === "POST") {
        const body = request.postDataJSON();
        state.bodies.push(body);
        const json = state.status !== 200 ? {message: "do not display this"}
          : state.empty ? {users: [], next_cursor: null} : pages[body.cursor || "start"];
        return route.fulfill({headers, status: state.status, json});
      }
      if (request.method() === "POST" && url.href.startsWith(api + "/admin/collectors")) {
        const operation = url.href.slice((api + "/admin/collectors").length);
        const body = request.postDataJSON();
        state.collectorCalls.push([operation, body]);
        if (state.collectorStatus !== 200) {
          return route.fulfill({headers, status: state.collectorStatus,
            json: {message: "do not display this", code: state.disabled ? "disabled" : undefined}});
        }
        const nextStatus = state.queued ? "INVESTIGATING" : "REPAIR_REQUESTED";
        const collectors = health.map(row => state.retried && row.state === "NC"
          ? {...row, incident_status: nextStatus, repair_status: nextStatus} : row);
        if (operation === "") return route.fulfill({headers, json: {collectors, recovered_incidents: 4}});
        if (operation === "/detail") {
          const row = collectors.find(r => r.incident_id === body.incident_id);
          const detail = row.state === "NC" ? {
            reason: state.retried ? null : "VALIDATION_FAILED", previous_accepted: 63, parsed: 72, accepted: 69,
            rejected: 0, input_tokens: 1800, output_tokens: 125, estimated_micro_usd: 12345,
          } : {reason: "<img src=x>do not display this", input_tokens: "do not display this",
            output_tokens: -1, estimated_micro_usd: false};
          return route.fulfill({headers, json: {incident: {
            ...row, ...detail, status: row.incident_status, first_seen: "2026-12-20T15:00:00Z", last_seen: row.last_attempt,
            repair_attempts: 1, can_retry: row.incident_status === "ESCALATED",
            workflow_url: row.state === "NC" ? repo + "/actions/runs/34" : "https://github.com/other/repo/actions/runs/1",
          }}});
        }
        if (operation === "/retry") {
          state.retried = true;
          return route.fulfill({headers, status: 202, json: {accepted: true}});
        }
      }
    }
    errors.push("Unexpected request to " + url.origin);
    return route.abort();
  });
  const page = await context.newPage();
  const close = async () => {
    await context.close();
    assert.deepEqual(errors, []);
  };
  return {context, page, state, origin, close};
}

async function checkAdmin(browser, width) {
  const {page, state, origin, close} = await fixture(browser, {width});
  const noOverflow = async () => assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.goto(origin + "/watch.html");
  await page.waitForSelector(".account-bar #admin-link + #logout");
  assert.equal(await page.textContent("#admin-link"), "Administration");
  await noOverflow();
  await page.click("#admin-link");
  const rows = page.getByRole("rowheader");
  await rows.first().waitFor();
  assert.equal(page.url(), origin + "/admin.html");
  assert.equal(await rows.count(), 25);
  assert.equal(state.me, 1);
  assert.equal(await page.locator("#admin-link, table img, table a, table button, table input").count(), 0);
  assert.deepEqual(await page.locator("thead th").allTextContents(),
    ["Email", "Role", "Signed up", "Email verification", "Companies"]);
  assert.equal(await rows.nth(2).textContent(), "<img src=x>@example.invalid");
  const row = page.locator("tbody tr");
  assert.match(await row.nth(0).textContent(), /Jan 2, 2026.*00:05.*Verified.*01:00.*2 of 3 active/);
  assert.match(await row.nth(1).textContent(), /Admin.*Unverified/);
  assert.match(await row.nth(2).textContent(), /UnknownUnknown/);
  assert(await page.isDisabled("#previous"));
  assert(!await page.evaluate(() => /member@|opaque-one/.test(JSON.stringify([localStorage, sessionStorage]))));
  await noOverflow();
  if (process.env.SCREENSHOTS) await page.screenshot({path: "build/browser/admin-" + width + ".png"});
  await page.click("#next");
  await page.getByText("Page 2 · 0 accounts").waitFor();
  assert.equal(await rows.count(), 0);
  await page.click("#next");
  await page.getByText("last@example.invalid").waitFor();
  assert(await page.isDisabled("#next"));
  await page.click("#previous");
  await page.getByText("Page 2 · 0 accounts").waitFor();
  await page.click("#previous");
  await rows.first().waitFor();
  assert.deepEqual(state.bodies, [{}, {cursor: "opaque-one"}, {cursor: "opaque-two"}, {cursor: "opaque-one"}, {}]);

  state.status = 500;
  await page.click("#next");
  await page.getByText("Try again", {exact: true}).waitFor();
  assert.equal(await rows.count(), 0);
  assert.doesNotMatch(await page.innerText("body"), /do not display this/);
  state.status = 200;
  await page.click("#refresh");
  await page.getByText("Page 2 · 0 accounts").waitFor();
  await page.click("#refresh");
  await rows.first().waitFor();
  assert.deepEqual(state.bodies.slice(-3), [{cursor: "opaque-one"}, {cursor: "opaque-one"}, {}]);
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pagehide", {persisted: true})));
  assert.doesNotMatch(await page.textContent("body"), /@example.invalid/);
  state.status = 403;
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted: true})));
  await page.getByText(/Administrator access is required/).waitFor();
  assert.equal(await rows.count(), 0);
  assert.equal(state.me, 1);
  assert(await page.isHidden("#refresh"));
  await page.click("#logout");
  await page.waitForURL("**/signup.html");
  assert.equal(await page.evaluate(key => localStorage.getItem(key), tokenKey), null);
  await close();
}

async function checkAccess(browser) {
  const user = await fixture(browser, {local: true});
  user.state.role = "user";
  const roleChecked = user.page.waitForResponse("**/api/me");
  await user.page.goto(user.origin + "/watch.html");
  await roleChecked;
  assert.equal(await user.page.locator("#admin-link").count(), 0);
  user.state.status = 403;
  await user.page.goto(user.origin + "/admin.html");
  await user.page.getByText(/Administrator access is required/).waitFor();
  assert.equal(await user.page.locator("tbody tr").count(), 0);
  assert.equal(user.state.me, 1);
  user.state.status = 401;
  await user.page.reload();
  await user.page.waitForURL("**/signup.html");
  assert.equal(await user.page.evaluate(key => localStorage.getItem(key), tokenKey), null);
  await user.close();

  const guest = await fixture(browser, {signedIn: false});
  await guest.page.goto(guest.origin + "/admin.html");
  await guest.page.waitForURL("**/signup.html");
  assert.equal(guest.state.me + guest.state.bodies.length, 0);
  await guest.close();

  const admin = await fixture(browser, {local: true});
  admin.state.empty = true;
  await admin.page.goto(admin.origin + "/admin.html");
  await admin.page.getByText("No accounts found.").waitFor();
  admin.state.empty = false;
  await admin.page.click("#refresh");
  await admin.page.getByText(first.email).waitFor();
  const other = await admin.context.newPage();
  await other.goto(admin.origin + "/mark.svg");
  await other.evaluate(key => localStorage.removeItem(key), tokenKey);
  await admin.page.waitForURL("**/signup.html");
  assert.doesNotMatch(await admin.page.textContent("body"), /member@example.invalid/);
  await admin.close();

  const replacement = await fixture(browser);
  await replacement.page.goto(replacement.origin + "/admin.html");
  await replacement.page.getByText(first.email).waitFor();
  const second = await replacement.context.newPage();
  await second.goto(replacement.origin + "/mark.svg");
  replacement.state.role = "user";
  replacement.state.token = "replacement";
  await second.evaluate(([key, token]) => localStorage.setItem(key, token), [tokenKey, replacement.state.token]);
  await replacement.page.waitForURL("**/watch.html");
  assert.equal(await replacement.page.evaluate(key => localStorage.getItem(key), tokenKey), "replacement");
  assert.doesNotMatch(await replacement.page.textContent("body"), /member@example.invalid/);
  await replacement.close();
}

async function checkCollectors(browser, width) {
  const {page, state, origin, close} = await fixture(browser, {width});
  const noOverflow = async () => {
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    assert(await page.locator("#collector-table").evaluate(el => el.scrollWidth <= el.clientWidth + 1));
    assert(await page.locator("#incident-dialog").evaluate(el => !el.open ||
      (el.scrollWidth <= el.clientWidth + 1 && el.getBoundingClientRect().height <= innerHeight)));
  };
  await page.goto(origin + "/admin.html");
  await page.getByText(first.email).waitFor();
  assert.deepEqual(state.collectorCalls, []);
  await page.click("#show-collectors");
  await page.locator("#collector-table tbody tr").first().waitFor();
  assert.doesNotMatch(await page.textContent("body"), /member@example.invalid/);
  assert.deepEqual(await page.locator("#health-summary dd").allTextContents(), ["1", "1", "3", "3", "1", "1", "4"]);
  assert.equal(await page.locator("#collector-table thead button").count(), 11);
  assert.equal(await page.locator("#collector-table a").count(), 1);
  assert.equal(await page.locator("#collector-table a").getAttribute("href"), repo + "/pull/12");
  const row = page.locator("#collector-table tbody tr");
  const states = () => row.locator("th").allTextContents();
  assert.deepEqual(await states(), ["CA", "FL", "NC", "OR", "TX"]);
  assert.match(await row.first().textContent(), /Healthy.*Dec 22, 2026.*17:15.*Dec 17, 2026/);
  assert.equal(await row.first().locator("td").nth(4).textContent(), "0");
  await noOverflow();
  if (process.env.SCREENSHOTS) await page.screenshot({path: "build/browser/collectors-" + width + ".png", fullPage: true});
  if (width >= 1160) {
    const column = page.getByRole("columnheader", {name: /Consecutive failures/});
    await column.getByRole("button").click();
    assert.equal(await column.getAttribute("aria-sort"), "ascending");
    await column.getByRole("button").click();
    assert.equal(await column.getAttribute("aria-sort"), "descending");
  } else {
    await page.selectOption("#health-sort", "failures");
    await page.click("#health-direction");
  }
  assert.deepEqual(await states(), ["FL", "NC", "OR", "TX", "CA"]);
  await page.click("#refresh-health");
  await row.first().waitFor();
  assert.deepEqual(await states(), ["FL", "NC", "OR", "TX", "CA"]);
  assert.deepEqual(state.collectorCalls, [["", {}], ["", {}]]);

  await page.getByRole("button", {name: incident.incident_id}).click();
  await page.getByText("View run").waitFor();
  assert.equal(await page.locator("#incident-dialog a").getAttribute("rel"), "noopener noreferrer");
  assert.equal(await page.locator("#incident-dialog a").getAttribute("href"), repo + "/actions/runs/34");
  assert.match(await page.locator("#incident-fields").innerText(), /Missing required columns/);
  assert.equal(await page.textContent("#incident-message"), "The proposed repair failed validation.");
  const details = await page.locator("#incident-fields > div").evaluateAll(items => Object.fromEntries(
    items.map(el => [el.querySelector("dt").textContent, el.querySelector("dd").textContent])
  ));
  assert.equal(details["Rows parsed"], "72");
  assert.equal(details["Previously accepted"], "63");
  assert.equal(details["Filings accepted"], "69");
  assert.equal(details["Filings rejected"], "0");
  assert.equal(details["Input tokens"], "1,800");
  assert.equal(details["Output tokens"], "125");
  assert.equal(details["Estimated API cost"], "$0.012345");
  await noOverflow();
  if (process.env.SCREENSHOTS) await page.screenshot({path: "build/browser/incident-details-" + width + ".png"});
  if (width === 320) await page.setViewportSize({width, height: 568});
  await page.click("#retry-repair");
  assert.match(await page.textContent("#retry-description"), /API credits/);
  assert(await page.evaluate(() => {
    const dialog = document.getElementById("incident-dialog").getBoundingClientRect();
    return document.getElementById("incident-title").getBoundingClientRect().top >= dialog.top &&
      document.getElementById("cancel-retry").getBoundingClientRect().bottom <= dialog.bottom;
  }));
  await noOverflow();
  if (process.env.SCREENSHOTS) await page.screenshot({path: "build/browser/incident-" + width + ".png"});
  await page.click("#cancel-retry");
  assert.equal(state.retried, false);
  assert(await page.isVisible("#incident-fields"));
  state.queued = true;
  await page.click("#retry-repair");
  await page.click("#confirm-retry");
  await page.locator("#collector-table").getByText("Queued", {exact: true}).waitFor();
  assert.deepEqual(state.collectorCalls.slice(2), [["/detail", incident], ["/retry", incident], ["", {}]]);
  await page.getByRole("button", {name: incident.incident_id}).click();
  await page.locator("#incident-fields").getByText("Queued", {exact: true}).waitFor();
  assert(await page.isHidden("#retry-repair"));
  await page.click("#close-incident");
  state.queued = false;
  await page.click("#refresh-health");
  await page.getByText("Repair requested", {exact: true}).waitFor();
  assert.equal(await page.locator("#health-summary dd").nth(4).textContent(), "2");
  await page.getByRole("button", {name: incident.incident_id}).click();
  await page.getByText("View run").waitFor();
  assert(await page.isHidden("#retry-repair"));
  assert.equal(await page.textContent("#incident-message"), "");
  await page.keyboard.press("Escape");
  await page.getByRole("button", {name: "WW-FL-20261221-001"}).click();
  await page.locator("#incident-fields a").waitFor();
  assert.equal(await page.locator("#incident-fields a").count(), 1);
  assert(await page.isHidden("#retry-repair"));
  assert.doesNotMatch(await page.textContent("#incident-dialog"),
    /do not display this|Input tokens|Output tokens|Estimated API cost|Previously accepted|Rows parsed|VALIDATION_FAILED/);
  await page.click("#close-incident");
  await page.click("#show-users");
  await page.getByText(first.email).waitFor();
  assert.doesNotMatch(await page.textContent("body"), /WW-NC-|View run/);
  assert(!await page.evaluate(() => /WW-|MISSING_REQUIRED_COLUMNS/.test(JSON.stringify([localStorage, sessionStorage]))));
  await close();
}

async function checkCollectorErrors(browser) {
  const {page, state, origin, close} = await fixture(browser, {local: true});
  await page.goto(origin + "/admin.html");
  state.collectorStatus = 503;
  state.disabled = true;
  await page.click("#show-collectors");
  await page.getByText("Collector monitoring is disabled.").waitFor();
  assert(await page.isHidden("#health-summary"));
  state.disabled = false;
  await page.click("#refresh-health");
  await page.getByText(/Couldn’t load collector health/).waitFor();
  state.collectorStatus = 200;
  await page.click("#refresh-health");
  const open = page.getByRole("button", {name: incident.incident_id});
  await open.click();
  await page.click("#retry-repair");
  assert.match(await page.textContent("#retry-description"), /sample incident/);
  state.collectorStatus = 409;
  await page.click("#confirm-retry");
  await page.getByText(/can’t be retried now/).waitFor();
  assert.equal(state.retried, false);
  assert(await page.isHidden("#retry-repair"));
  await page.click("#close-incident");
  state.collectorStatus = 200;
  await open.click();
  await page.click("#retry-repair");
  state.collectorStatus = 403;
  await page.click("#confirm-retry");
  await page.getByText(/Administrator access is required/).waitFor();
  assert.doesNotMatch(await page.textContent("body"), /WW-NC-|member@example.invalid|do not display this/);
  assert(await page.isHidden("#admin-sections"));
  assert(await page.isHidden("#incident-dialog"));
  await close();
}

(async () => {
  const browser = await chromium.launch();
  try {
    for (const width of [1240, 320]) await checkAdmin(browser, width);
    await checkAccess(browser);
    for (const width of [1240, 320]) await checkCollectors(browser, width);
    await checkCollectorErrors(browser);
    console.log("Passed admin browser checks for access, pagination, privacy, collector health, retries and session changes");
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});

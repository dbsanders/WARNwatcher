// Local-only end-to-end checks. Start a fresh demo process for each run.
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const { mkdirSync } = require("node:fs");
const { join } = require("node:path");
const { chromium } = require("playwright");
const snapshot = process.env.NC_SAMPLE ? require("../build/nc-sample.json") : require("../frontend/checker-notices.json");

async function checkPrivateList(page, check) {
  await page.click("#check-list");
  await page.waitForSelector("#compare:enabled");
  assert((await page.innerText("#sample-scope")).includes(snapshot.notices.length + " North Carolina filings"));
  await check("checker");
  const traffic = [];
  const track = request => traffic.push(request.method());
  page.on("request", track);
  await page.click("#example");
  await page.click("#compare");
  assert.equal(await page.innerText("#result-title"), "2 of 3 companies matched the sample");
  assert.equal(await page.innerText("#totals"), "1 site closure · 1 layoff · 600 employees affected");
  assert.match(await page.innerText("#duplicates"), /1 duplicate/);
  assert.equal(await page.locator("#matches a").count(), 2);
  assert(await page.isVisible("#need-account"));
  await check("list-results");
  await page.fill("#names", "Private Example\nAcme Logistics\n<img src=x>");
  assert(await page.isHidden("#results"));
  await page.click("#compare");
  assert.match(await page.innerText("#result-title"), /0 of 3/);
  assert.equal(await page.locator("#unmatched img").count(), 0);
  await page.click("#clear");
  assert.equal(await page.inputValue("#names"), "");
  assert.equal(await page.textContent("#unmatched ul"), "");
  await page.setInputFiles("#csv", {name: "private.csv", mimeType: "text/csv",
    buffer: Buffer.from('Company,Notes\n"Unclosed,private')});
  await page.click("#compare");
  await page.waitForSelector("#input-error:not(:empty)");
  assert(await page.isHidden("#results"));
  assert.equal(await page.evaluate(() => localStorage.length + sessionStorage.length), 0);
  assert.deepEqual(traffic, []);
  page.off("request", track);
  await page.click(".brand");
}

async function checkImports(page, check) {
  await page.click("a[href='./check.html']");
  await page.waitForSelector("#compare:enabled");
  const requests = [];
  page.on("request", request => {
    if (request.method() === "POST") requests.push(request.postDataJSON());
  });
  await page.setInputFiles("#csv", {name: "clients.csv", mimeType: "text/csv",
    buffer: Buffer.from('Notes,Company\r\nSecret,"Lowe\'s Companies, Inc."\r\nSecret,New One\r\nSecret,New Two\r\nSecret,New Three\r\nSecret,New Four\r\nSecret,New One LLC\r\n')});
  await page.click("#compare");
  await page.waitForSelector("#results");
  assert.match(await page.innerText("#result-title"), /1 of 5/);
  // An earlier deployment would ignore the new flag and might email old matches.
  await page.route("**/api/subscriptions", route => route.fulfill({json: {subscriptions: []}}), {times: 1});
  await page.click("#review");
  await page.getByText(/Watch import is unavailable/).waitFor();
  assert(await page.isHidden("#review-panel"));
  await page.click("#review");
  await page.waitForSelector("#review-panel");
  assert.equal(await page.locator("#review-panel input:not([type=checkbox])").count(), 0);
  assert.match(await page.innerText("#account-limit"), /2 of 5/);
  const boxes = page.locator("#choices input");
  assert.equal(await boxes.count(), 5);
  assert(await boxes.nth(0).isDisabled());
  assert(await page.isDisabled("#save-watches"));
  assert(await page.isHidden("#select-all"));
  for (const box of (await boxes.all()).slice(1)) await box.check();
  assert(await page.isDisabled("#save-watches"));
  await boxes.nth(3).uncheck();
  await boxes.nth(4).uncheck();
  await check("watch-review");
  assert.deepEqual(requests, []);
  // A conflict on the second name must leave the confirmed first watch intact.
  let attempts = 0;
  await page.route("**/api/subscribe", route => ++attempts === 2
    ? route.fulfill({status: 409, json: {}})
    : route.fallback(), {times: 2});
  await page.click("#save-watches");
  await page.waitForSelector("#manage");
  assert.match(await page.innerText("#import-status"), /1 confirmed saved/);
  await page.click("#review");
  await page.waitForSelector("#review-panel");
  assert(await boxes.nth(1).isDisabled());
  await boxes.nth(2).check();
  await page.click("#save-watches");
  await page.waitForSelector("#manage");
  assert.match(await page.innerText("#import-status"), /1 watch saved/);
  assert.deepEqual(requests, ["New One", "New Two", "New Two"].map(company =>
    ({company, state: "ALL", min_employees: 0, import_watch: true})));
  await page.click("#review");
  await page.waitForSelector("#review-panel");
  assert.match(await page.innerText("#account-limit"), /4 of 5/);
  assert(await boxes.nth(1).isDisabled());
  await page.click("#cancel");
  await page.click("#clear");
  assert.equal(await page.inputValue("#csv"), "");
  assert.equal(await page.textContent("#choices"), "");
  assert(!await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]).includes("New One")));
}

async function checkFallbacks(browser, base) {
  const page = await browser.newPage({viewport: {width: 320, height: 800}});
  page.setDefaultTimeout(6000);
  await page.route("**/*", route => new URL(route.request().url()).origin === base ? route.continue() : route.abort());
  // The static prelaunch file must never light up unverified jurisdictions.
  const coverage = structuredClone(require("../frontend/coverage.json"));
  await page.route("**/coverage.json", route => route.fulfill({json: coverage}));
  await page.goto(base + "/");
  await page.waitForSelector("#us-map path");
  assert.equal(await page.locator("#us-map a").count(), 0);
  assert.match(await page.innerText("#map-summary"), /No confirmed coverage/);
  const state = code => coverage.jurisdictions.find(s => s.code === code);
  const lit = () => page.locator("#us-map a path").evaluateAll(paths => paths.map(p => p.dataset.state));
  const active = {status: "healthy", alerts_enabled: true, last_success: "2026-12-22"};
  Object.assign(state("TX"), {status: "healthy", alerts_enabled: true});
  Object.assign(state("IA"), {...active, status: "shadow", check_status: "healthy"});
  Object.assign(state("WA"),
    {status: "shadow", check_status: "overdue", last_success: "2026-12-19"});
  Object.assign(state("OH"), {...active, alerts_enabled: "true"});
  Object.assign(state("PA"), {...active, last_success: "2026-02-30"});
  Object.assign(state("IN"), {...active, last_success: "unknown"});
  Object.assign(state("KS"), {...active, status: "unverified"});
  Object.assign(state("AL"), {...active, alerts_enabled: false});
  await page.reload();
  await page.waitForSelector("#us-map path");
  assert.deepEqual(await lit(), []);
  state("AL").alerts_enabled = true;
  await page.reload();
  await page.waitForSelector("#us-map a");
  assert.deepEqual(await lit(), ["AL"]);
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  await page.locator("#us-map a[aria-label='Alabama · Coverage details']").press("Enter");
  await page.waitForURL("**/coverage.html#state-AL");
  await page.waitForSelector("#state-AL button:focus");
  assert.equal(await page.innerText("#state-AL .source-status"), "Healthy");
  assert.equal(await page.innerText("#state-PA .source-status"), "Unverified");
  assert.equal(await page.innerText("#state-OH .source-status"), "Unverified");
  state("AL").alerts_enabled = false;
  Object.assign(state("NC"), {
    alerts_enabled: true, status: "overdue", last_attempt: "2026-09-24T16:00:00Z",
    last_success: "2026-09-21T23:45:00-07:00", last_change: "2026-08-21T16:00:00Z", newest_notice_date: "2026-08-19",
  });
  Object.assign(state("NY"), {...active, status: "failing"});
  Object.assign(state("UT"), {...active, status: "retrying"});
  Object.assign(state("VT"), {alerts_enabled: true, status: "retrying"});
  await page.goto(base + "/");
  await page.waitForSelector("#us-map a");
  assert.deepEqual(await lit(), ["NY", "NC", "UT"]);
  assert.match(await page.innerText("#map-summary"), /3 states monitored/);
  assert.doesNotMatch(await page.innerText("#map-summary"), /alert|delay/i);
  const all = coverage.jurisdictions.map(s => ({code: s.code, name: s.name, ...active}));
  await page.route("**/coverage.json", route => route.fulfill({json: {jurisdictions: all}}), {times: 1});
  await page.reload();
  await page.waitForSelector("#us-map a");
  assert.deepEqual(await lit(), all.map(s => s.code));
  assert.match(await page.innerText("#map-summary"), /51 jurisdictions/);
  assert.deepEqual(await page.locator("#us-map text").evaluateAll(labels => labels.filter(label => {
    const bounds = label.getBBox();
    const center = new DOMPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2);
    return !label.parentNode.querySelector("path").isPointInFill(center);
  }).map(label => label.textContent)), []);
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  await page.route("**/coverage.json", route => route.fulfill({status: 503}), {times: 1});
  await page.reload();
  await page.getByText(/Map unavailable/).waitFor();
  assert.deepEqual(await lit(), []);
  await page.route("**/us-states.json", route => route.abort());
  await page.reload();
  await page.getByText(/Map unavailable/).waitFor();
  assert(await page.isVisible(".coverage-map a"));
  await page.route("**/checker-notices.json", route => route.fulfill({json: {notices: []}}));
  await page.click("#check-list");
  await page.getByText(/filing sample is unavailable/).waitFor();
  assert(await page.isDisabled("#compare"));

  await page.goto(base + "/coverage.html");
  await page.waitForSelector("#coverage-table");
  assert.equal(await page.innerText("#state-TX .source-status"), "Unverified");
  assert.equal(await page.textContent("#state-IA .source-status"), "Testing · Healthy");
  assert.equal(await page.textContent("#state-WA .source-status"), "Testing · Check overdue");
  assert.equal(await page.innerText("#state-CA .source-status"), "Unverified");
  assert.equal(await page.innerText("#state-AL .source-status"), "Alerts off");
  assert.equal(await page.innerText("#state-NY .source-status"), "Repeated failures");
  assert.equal(await page.innerText("#state-UT .source-status"), "Check delayed");
  assert.equal(await page.innerText("#state-VT .source-status"), "Unverified");
  assert.deepEqual(await page.locator("#state-NC td").allTextContents(), ["Sep 22, 2026", "Aug 19, 2026", "Check overdue"]);
  await page.click("#state-NC button");
  assert.match(await page.innerText("#details-NC"), /Sep 24, 2026[\s\S]*Sep 22, 2026[\s\S]*Aug 21, 2026/);
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  await page.route("**/coverage.json", route => route.fulfill({status: 503}));
  await page.reload();
  await page.getByText(/Coverage is unavailable/).waitFor();
  assert(await page.isHidden("#coverage-table"));
  assert(await page.isHidden("#state-search"));
  await page.close();
  console.log("Passed coverage, missing data and fallback checks");
}

// Intercept every request so the production map and picker run without external services.
async function checkProductionCoverage(browser) {
  const origin = "https://site.example.invalid";
  const page = await browser.newPage({timezoneId: "America/Los_Angeles"});
  page.setDefaultTimeout(6000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const coverage = structuredClone(require("../frontend/coverage.json"));
  const state = code => coverage.jurisdictions.find(s => s.code === code);
  const collected = "AL AK AR CO CT FL GA ID IL IN KS KY MD MI MN MO NC NE NJ NY OH OR PA SC TN TX VT VA WA WI".split(" ");
  const feed = {
    collection_enabled: true, alerts_enabled: false, status: "healthy", cadence: "Daily",
    last_success: "2026-12-21T23:15:00-08:00", last_attempt: "2026-12-22T07:15:00Z",
    newest_notice_date: "2026-12-18", filing_date_basis: "notice",
  };
  Object.assign(state("CA"), feed, {alerts_enabled: true});
  for (const code of collected) Object.assign(state(code), feed);
  const sources = {
    GA: "https://www.tcsg.edu/warn-public-view/",
    KS: "https://www.kansasworks.com/search/warn_lookups/new",
    SC: "https://scworks.org/employer/employer-programs/risk-closing/layoff-notification-reports",
    VT: "https://www.vermontjoblink.com/search/warn_lookups/new",
  };
  for (const [code, url] of Object.entries(sources)) state(code).source_url = url;
  state("GA").filing_date_basis = "submitted";
  Object.assign(state("AL"), {filing_date_basis: "received", source_url: sources.GA});
  Object.assign(state("AK"), {filing_date_basis: "posted", status: "overdue", source_url: sources.GA + "other"});
  Object.assign(state("AR"), {filing_date_basis: "processed", status: "retrying"});
  Object.assign(state("TX"), {status: "failing", newest_notice_date: null});
  Object.assign(state("DE"), feed, {status: "unverified", last_success: null, newest_notice_date: null});
  Object.assign(state("OK"), feed, {status: "shadow", check_status: "healthy"});
  Object.assign(state("RI"), feed, {collection_enabled: "true"});
  Object.assign(state("ND"), feed, {alerts_enabled: "false"});
  Object.assign(state("SD"), feed, {status: "failing", last_success: null, newest_notice_date: null});
  Object.assign(state("AZ"), feed, {status: "demo"});
  Object.assign(state("NH"), feed, {status: "staging"});
  Object.assign(state("UT"), feed, {collection_enabled: false, alerts_enabled: true});
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.href === origin + "/coverage.json") return route.fulfill({json: coverage});
    if (url.origin === origin && /^\/[\w-]+\.(js|css|html|svg|json)$/.test(url.pathname)) {
      return route.fulfill({path: join(__dirname, "../frontend", url.pathname)});
    }
    if (url.href === "https://api.warnwatcher.com/me") {
      const headers = {"Access-Control-Allow-Origin": origin, "Access-Control-Allow-Headers": "Authorization"};
      return route.fulfill({headers, json: {role: "user"}});
    }
    errors.push("Unexpected request " + url.href);
    return route.abort();
  });
  for (const width of [1240, 390, 320]) {
    await page.setViewportSize({width, height: 960});
    async function inspect(name) {
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), name + " overflows");
      if (process.env.SCREENSHOTS) {
        await page.screenshot({path: `build/browser/rollout-${name}-${width}.png`});
      }
    }
    await page.goto(origin + "/index.html");
    await page.waitForSelector("#us-map a");
    const links = await page.locator("#us-map a path").evaluateAll(paths => paths.map(p => p.dataset.state));
    assert.deepEqual(links.sort(), [...collected, "CA", "DE", "ND", "SD"].sort());
    assert.match(await page.innerText("#map-summary"), /34 states monitored\s+Not monitored/);
    assert.doesNotMatch(await page.textContent(".coverage-map"), /alert|delay|overdue|failing/i);
    for (const [selector, color] of [["a path", "rgb(7, 89, 70)"], ["> path", "rgba(0, 0, 0, 0)"]]) {
      const fills = await page.locator("#us-map " + selector).evaluateAll(paths => paths.map(p => getComputedStyle(p).fill));
      assert.deepEqual([...new Set(fills)], [color]);
    }
    await inspect("map");
    await page.locator("#us-map a[aria-label='Delaware · Coverage details']").press("Enter");
    await page.waitForSelector("#state-DE button:focus");
    assert(await page.isVisible("#details-DE"));
    assert.match(await page.innerText("#state-DE"), /Unverified\s+Alerts off/);
    assert.match(await page.innerText("#details-DE"), /Email alerts\s+Off/);
    assert.match(await page.innerText("#state-SD"), /Repeated failures\s+Alerts off/);
    await page.goto(origin + "/index.html");
    await page.locator("#us-map a[aria-label='Alabama · Coverage details']").press("Enter");
    await page.waitForSelector("#state-AL button:focus");
    assert(await page.isVisible("#details-AL"));
    assert.deepEqual(await page.locator("#coverage-table [data-code]").evaluateAll(rows => rows.slice(0, 3).map(r => r.dataset.code)),
      ["CA", "AL", "AK"]);
    assert.deepEqual(await page.locator("#state-AL time").evaluateAll(times => times.map(t => t.dateTime)),
      ["2026-12-22", "2026-12-18"]);
    assert.match(await page.innerText("#state-CA"), /Healthy\s+Alerts on/);
    assert.match(await page.innerText("#state-AL"), /Received[\s\S]+Healthy\s+Alerts off/);
    assert.match(await page.innerText("#state-AK"), /Posted[\s\S]+Check overdue\s+Alerts off/);
    assert.match(await page.innerText("#state-AR"), /Processed[\s\S]+Check delayed\s+Alerts off/);
    assert.match(await page.innerText("#state-GA"), /Submitted[\s\S]+Healthy\s+Alerts off/);
    assert.match(await page.textContent("#details-GA"), /Submitted to agency/);
    assert.match(await page.innerText("#state-TX"), /—[\s\S]+Repeated failures\s+Alerts off/);
    assert.match(await page.innerText("#details-AL"), /Email alerts\s+Off[\s\S]+Received by agency/);
    assert.equal(await page.locator("#details-AL a, #details-AK a").count(), 0);
    for (const [code, url] of Object.entries(sources)) assert.equal(await page.getAttribute("#details-" + code + " a", "href"), url);
    assert.equal(await page.evaluate(url => officialLink(url), sources.KS), null);
    assert.equal(await page.innerText("#state-DE .source-status"), "Unverified");
    assert.equal(await page.innerText("#state-OK .source-status"), "Testing · Healthy");
    await inspect("table");
    await page.goto(origin + "/coverage.html#state-TX");
    await page.waitForSelector("#state-TX button:focus");
    assert(await page.evaluate(() => {
      const heading = document.querySelector("#coverage-table thead th");
      const row = document.querySelector("#state-TX");
      const details = document.querySelector("#details-TX");
      return row.getBoundingClientRect().top >= heading.getBoundingClientRect().bottom
        && details.getBoundingClientRect().bottom <= innerHeight + 1;
    }), "Linked state and source details should be visible together");
  }
  await page.evaluate(() => localStorage.setItem("warnwatcher_auth_token", "fixture"));
  await page.goto(origin + "/watch.html");
  await page.waitForSelector("#state option[value=CA]", {state: "attached"});
  assert.deepEqual(await page.locator("#state option").evaluateAll(options => options.map(o => o.value)), ["ALL", "CA"]);
  const active = require("../lambda/ingest/alert_states.json");
  for (const code of active) Object.assign(state(code), feed, {alerts_enabled: true});
  const newFeeds = "AL CT KY MT NC ND RI VA WI".split(" ");
  for (const code of newFeeds) Object.assign(state(code), feed);
  state("ND").source_url = "https://www.jobsnd.com/documents";
  await page.reload();
  await page.waitForSelector("#state option[value=VT]", {state: "attached"});
  assert.deepEqual(await page.locator("#state option").evaluateAll(options => options.map(o => o.value)), ["ALL", ...active]);
  const entry = "https://www.tcsg.edu/warn-public-view/entry/1234/";
  assert.equal(await page.evaluate(value => renderFiling({state:"GA",source_url:value}).querySelector("a")?.href, entry), entry);
  assert.equal(await page.evaluate(value => officialLink(value, "Source", "KS"), entry), null);
  assert.equal(await page.evaluate(value => officialLink(value + "?unexpected", "Source", "GA"), entry), null);
  await page.goto(origin + "/coverage.html#state-ND");
  await page.waitForSelector("#details-ND a");
  assert.equal(await page.getAttribute("#details-ND a", "href"), state("ND").source_url);
  assert.equal(await page.locator('.source-status[data-mode="alerts"]').count(), active.length);
  for (const code of newFeeds) assert.match(await page.innerText("#state-" + code), /Alerts off/);
  assert.deepEqual(errors, []);
  await page.close();
  console.log("Passed mixed production coverage and alert picker checks");
}

async function checkNewAccount(browser, base) {
  const context = await browser.newContext();
  await context.route("**/*", route => new URL(route.request().url()).origin === base ? route.continue() : route.abort());
  context.setDefaultTimeout(6500);
  const page = await context.newPage();
  await page.goto(base + "/check.html");
  await page.click("#example");
  await page.click("#compare");
  const [other] = await Promise.all([context.waitForEvent("page"), page.click("#need-account .button-link")]);
  await other.fill("#signup-email", "checker@example.invalid");
  await other.fill("#signup-password", "test-only-pass");
  await other.click("#signup-form button");
  await other.click("#demo-link");
  await other.waitForURL("**/watch.html");
  await page.click("#review");
  await page.click("#select-all");
  await page.click("#save-watches");
  await page.getByText(/3 watches saved/).waitFor();
  await page.click("#manage");
  await page.waitForSelector("#subscriptions-list select");
  assert.equal(await page.locator("#subscriptions-list select").count(), 3);
  await page.goto(base + "/admin.html");
  await page.getByText(/Administrator access is required/).waitFor();
  assert.equal(await page.locator("#admin-users tbody tr").count(), 0);
  await page.click("#logout");
  await page.waitForURL("**/signup.html");
  await page.click("#signup-tab");
  await page.fill("#signup-email", "admin@example.invalid");
  await page.fill("#signup-password", "test-only-pass");
  await page.click("#signup-form button");
  await page.click("#demo-link");
  await page.waitForURL("**/watch.html");
  await page.click("#admin-link");
  await page.waitForSelector("#admin-users tbody tr");
  const row = email => page.locator("#admin-users tbody tr").filter({hasText: email});
  assert.match(await row("checker@example.invalid").innerText(), /User[\s\S]*Verified[\s\S]*3 of 3 active/);
  assert.match(await row("admin@example.invalid").innerText(), /Admin[\s\S]*Verified[\s\S]*0 of 0 active/);
  await context.close();
  console.log("Passed cross-tab import and signed-in user and admin flows");
}

async function exercise(browser, base, width) {
  const mobile = width < 600;
  const context = await browser.newContext({ viewport: {width, height: 900}, isMobile: mobile, hasTouch: mobile });
  const page = await context.newPage();
  page.setDefaultTimeout(6500);
  const problems = [];
  page.on("pageerror", e => problems.push(e.name));
  await context.route("**/*", route => {
    if (new URL(route.request().url()).origin === base) return route.continue();
    problems.push("Unexpected outbound request");
    return route.abort();
  });
  async function check(name) {
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), name + " overflows");
    if (process.env.SCREENSHOTS) {
      mkdirSync("build/browser", {recursive: true});
      await page.screenshot({path: `build/browser/${name}-${width}.png`, fullPage: true});
    }
  }
  await page.goto(base + "/watch.html");
  await page.waitForURL("**/signup.html");
  await page.goto(base + "/");
  assert.equal(await page.textContent("h1"), "Get notified when companies have layoffs or site closures");
  assert.deepEqual(await page.locator("h1 em").allTextContents(), ["layoffs", "site closures"]);
  assert.deepEqual(await page.locator("h1 em").evaluateAll(nodes => nodes.map(n => getComputedStyle(n).fontStyle)), ["italic", "italic"]);
  assert.equal(await page.locator("#pilot-open, #pilot-inquiry").count(), 0);
  const closure = page.getByRole("button", {name: "Site closure", exact: true});
  const layoff = page.getByRole("button", {name: "Layoff", exact: true});
  assert.equal(await closure.getAttribute("aria-pressed"), "true");
  assert.match(await page.innerText(".sample-content"), /Family Dollar[\s\S]+373[\s\S]+Matthews/);
  assert(await page.isHidden("#layoff-example"));
  await page.waitForSelector("#us-map a");
  assert.equal(await page.locator("#us-map path").count(), 51);
  assert.deepEqual(await page.locator("#us-map a path").evaluateAll(paths => paths.map(p => p.dataset.state)), ["CA", "NC"]);
  assert.match(await page.innerText("#map-summary"), /Demo data.*California and North Carolina/);
  assert.notEqual(await page.locator('[data-state="CA"]').evaluate(p => getComputedStyle(p).fill),
                  await page.locator('[data-state="TX"]').evaluate(p => getComputedStyle(p).fill));
  await check("landing");
  await layoff.click();
  assert.equal(await layoff.getAttribute("aria-pressed"), "true");
  assert.match(await page.innerText(".sample-content"), /Lowe’s[\s\S]+227[\s\S]+Mooresville/);
  assert(await page.isHidden("#closure-example"));
  await check("layoff");
  await closure.click();
  assert(await page.isVisible("#closure-example"));
  await page.locator("#us-map a[aria-label^='North Carolina']").press("Enter");
  await page.waitForURL("**/coverage.html#state-NC");
  await page.waitForSelector("#state-NC button:focus");
  assert.deepEqual(await page.getByRole("columnheader").allTextContents(),
    ["State", "Last data collected", "Last filing date", "Data feed status"]);
  assert.equal(await page.getByRole("rowheader").count(), 51);
  assert.equal(await page.locator(".source-status[data-status=demo]").count(), 2);
  assert.deepEqual(await page.locator("#state-AL td").allTextContents(), ["—", "—", "Not monitored"]);
  assert.deepEqual(await page.locator("#state-NC time").evaluateAll(dates => dates.map(date => date.dateTime)),
    [snapshot.as_of.slice(0, 10), snapshot.notices.map(n => n.notice_date).sort().at(-1)]);
  assert(await page.isVisible("#details-NC"));
  assert.match(await page.getAttribute("#details-NC a", "href"), /^https:\/\/www\.commerce\.nc\.gov\//);
  await check("coverage-details");
  await page.locator("#state-NC button").press("Enter");
  assert(await page.isHidden("#details-NC"));
  assert.equal(await page.getAttribute("#state-NC button", "aria-expanded"), "false");
  await check("coverage");
  await page.fill("#state-search", "ca");
  assert.equal(await page.getByRole("rowheader").count(), 1);
  assert(await page.isVisible("#state-CA"));
  await page.fill("#state-search", "Carolina");
  assert.equal(await page.getByRole("rowheader").count(), 2);
  await page.fill("#state-search", "columbia");
  assert(await page.isVisible("#state-DC"));
  await page.fill("#state-search", "missing");
  assert(await page.isHidden("#coverage-table"));
  assert.match(await page.innerText("#coverage-list [role=status]"), /No states found/);
  await page.fill("#state-search", "");
  assert.equal(await page.getByRole("rowheader").count(), 51);
  await page.click(".brand");
  await checkPrivateList(page, check);
  await page.click("#start-watch");
  await page.waitForSelector("#signup-email");
  await check("signup");
  const email = `browser-${width}@example.invalid`;
  await page.fill("#signup-email", email);
  await page.fill("#signup-password", "test-only-pass");
  await page.click("#signup-form button");
  await page.click("#demo-link");
  await page.waitForURL("**/watch.html");
  assert.match(await page.locator("meta[name=robots]").getAttribute("content"), /noindex/);
  assert.equal(await page.locator("input[name=labels], a[href='./team.html']").count(), 0);
  assert.equal(await page.inputValue("#state"), "ALL");
  await check("watch");
  await page.fill("#company", "Lowe’s");
  await page.click("#subscribe-form button");
  await page.waitForSelector("#preview .filing");
  assert.match(await page.innerText("#preview"), /227/);
  assert.equal(await page.innerText("#preview .notice-label"), "Permanent layoff");
  await page.click("#demo-alert");
  await page.waitForSelector("#demo-inbox a");
  assert.match(await page.getAttribute("#demo-inbox a", "href"), /^https:\/\/www\.commerce\.nc\.gov\//);
  for (const fact of ["202600014", "227", "Charlotte", "Mooresville", "49", "178", "2026-05-01"]) {
    assert((await page.innerText("#demo-body")).includes(fact), "Missing filing fact");
  }
  await check("inbox");
  await page.click("a[href='./subscriptions.html']");
  await page.waitForSelector("#subscriptions-list select");
  await check("watches");
  await page.selectOption("#subscriptions-list select", "NC");
  await Promise.all([page.waitForResponse(r => r.request().method() === "PUT" && r.status() === 200),
                     page.click("#save-all")]);
  await page.reload();
  assert.equal(await page.inputValue("#subscriptions-list select"), "NC");
  await page.click("a[href='./notices.html']");
  await page.waitForSelector("#notices-list .filing");
  assert.equal(await page.locator("#notices-list .filing").count(), snapshot.notices.length + 1);
  const familyDollar = page.locator("#notices-list .filing").filter({hasText: "202600024"});
  assert.equal(await familyDollar.locator(".notice-label.closure").innerText(), "Permanent site closure");
  await check("notices");
  await page.click("#logout");
  await page.click("a[href='./forgot-password.html']");
  await page.fill("#email", email);
  await page.click("#forgot-password-form button");
  await page.click("#demo-link");
  await page.fill("#password", "new-test-only");
  await page.fill("#confirm-password", "new-test-only");
  await page.click("#reset-password-form button");
  await page.waitForURL("**/signup.html");
  await page.fill("#login-email", email);
  await page.fill("#login-password", "new-test-only");
  await page.click("#login-form button");
  await page.waitForURL("**/watch.html");
  await page.click(".brand");
  await page.click("#sign-in");
  await page.waitForSelector("#subscriptions-list select");
  assert.equal(await page.inputValue("#subscriptions-list select"), "NC");
  await page.click("a[href='./watch.html']");
  await page.fill("#company", "Family Dollar");
  await page.click("#subscribe-form button");
  await page.waitForSelector("#preview .notice-label.closure");
  assert.match(await page.innerText("#preview"), /Permanent site closure[\s\S]+373[\s\S]+Matthews/);
  await page.click("#demo-alert");
  await page.waitForSelector("#demo-inbox a");
  assert.match(await page.innerText("#demo-subject"), /Permanent site closure · Family Dollar/);
  assert.match(await page.innerText("#demo-body"), /10401 Monroe Road, Matthews/);
  await check("closure");
  await checkImports(page, check);
  assert.deepEqual(problems, []);
  await context.close();
  console.log(`Passed at ${width}px`);
}

async function main() {
  const args = ["-B", "scripts/demo.py", "--port", "0", "--admin"];
  if (process.env.NC_SAMPLE) args.push("--nc-sample");
  const demo = spawn(process.env.PYTHON || "python3", args,
                     {stdio: ["ignore", "pipe", "inherit"]});
  let browser;
  try {
    const [line] = await Promise.race([once(demo.stdout, "data"), once(demo, "exit")]);
    const base = String(line).match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
    assert(base, "Demo did not start");
    browser = await chromium.launch();
    for (const width of [1440, 390]) await exercise(browser, base, width);
    await checkFallbacks(browser, base);
    await checkProductionCoverage(browser);
    await checkNewAccount(browser, base);
  } finally {
    demo.kill("SIGINT");
    if (browser) await browser.close();
  }
}

main().catch(error => {
  console.error(error.message.replace(/token=[^\s"]+/g, "token=[redacted]"));
  process.exitCode = 1;
});

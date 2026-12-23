// Read the public EmployOklahoma grid through its visible pagination. No API
// replay, modified browser identity, accounts, launch state or cookies needed.
const { chromium } = require("playwright");
const { setTimeout: wait } = require("node:timers/promises");

const listing = "https://www.employoklahoma.gov/Participants/s/warnnotices";
const headers = ["Employer", "City", "Zip Code", "Local Workforce Board", "Notice Date", "Notice Type"];

async function capture(page, pageDelayMs = 0) {
  const response = await page.goto(listing, {waitUntil: "domcontentloaded"});
  if (!response.ok() || page.url() !== listing) throw new Error("Oklahoma listing not available");
  const table = page.getByRole("grid");
  await table.waitFor();
  const columns = await table.getByRole("columnheader").allInnerTexts();
  if (columns.length !== headers.length ||
      !headers.every((h, i) => columns[i].split("\n").map(x => x.trim()).includes(h))) {
    throw new Error("Oklahoma columns changed");
  }
  const result = [];
  const keys = new Set();
  let total;
  for (let p = 1; ; p++) {
    const offset = result.length + 1;
    // The visible counter spans multiple Salesforce web components.
    const counter = await page.waitForFunction(start => {
      const match = document.body.innerText.match(/Displaying\s+(\d+)\s+to\s+(\d+)\s+of Total Records\s+(\d+)/);
      return match && Number(match[1]) === start && match.slice(1).map(Number);
    }, offset);
    const numbers = await counter.jsonValue();
    const [, end, count] = numbers;
    if (!total) total = count;
    if (total !== count || end < offset || end > count || total > 1000) throw new Error("Inconsistent Oklahoma pagination");
    const rows = table.getByRole("row");
    if (await rows.count() !== end - offset + 2) throw new Error("Truncated Oklahoma page");
    for (let i = 1; i <= end - offset + 1; i++) {
      const row = rows.nth(i);
      const key = await row.getAttribute("data-row-key-value");
      const cells = (await row.innerText()).split("\t").map(s => s.trim());
      if (!key || keys.has(key) || cells.length !== headers.length) throw new Error("Invalid Oklahoma row");
      keys.add(key);
      result.push([key, ...cells]);
    }
    if (result.length === total) return {headers, total, rows: result};
    if (p >= 40) throw new Error("Exceeded Oklahoma pagination limit");
    const next = page.getByRole("button", {name: "Next", exact: true});
    if (!(await next.isEnabled())) throw new Error("Oklahoma Next missing");
    if (pageDelayMs) await wait(pageDelayMs);
    await next.click();
  }
}

async function main() {
  // The Python review command checks the live policy before opening the grid.
  const delay = Number(process.argv[2]);
  if (!Number.isFinite(delay) || delay < 1 || delay > 120) throw new Error("Missing Oklahoma policy delay");
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({serviceWorkers: "block", locale: "en-US", timezoneId: "America/Chicago"});
    await context.route("**/*", route => {
      const url = new URL(route.request().url());
      const permitted = ["employoklahoma.gov", "salesforce.com", "force.com", "sfdcstatic.com"]
        .some(host => url.hostname === host || url.hostname.endsWith("." + host));
      if (url.protocol !== "https:" || url.port || url.username || url.password || !permitted) return route.abort();
      return route.continue();
    });
    const page = await context.newPage();
    page.setDefaultTimeout(20000);
    const result = await capture(page, Math.ceil(delay * 1000));
    process.stdout.write(JSON.stringify(result));
  } finally {
    await browser.close();
  }
}

module.exports = {capture};
if (require.main === module) main().catch(e => {
  console.error(e.name === "Error" && /^[a-z ]*Oklahoma[a-z ]*$/i.test(e.message)
    ? e.message : "Oklahoma listing could not be read");
  process.exitCode = 1;
});

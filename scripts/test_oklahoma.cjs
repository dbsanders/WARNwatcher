// A synthetic copy of the public grid. Chromium never contacts the agency.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {chromium} = require("playwright");
const {capture} = require("./oklahoma.cjs");

const columns = ["Employer", "City", "Zip Code", "Local Workforce Board", "Notice Date", "Notice Type"];
function listing(nextKey="k2", count=2) {
  return `<!doctype html><body>
    <span>Displaying 1 to 1 of Total Records 2</span>
    <table role="grid"><thead><tr>${columns.map(x => "<th>"+x+"</th>").join("")}</tr></thead>
    <tbody><tr data-row-key-value="k1"><td>Example</td><td>City</td><td>12345</td>
    <td>Board</td><td>12/01/2026</td><td>Plant Closing</td></tr></tbody></table>
    <button onclick="document.querySelector('span').textContent='Displaying 2 to 2 of Total Records ${count}';
    document.querySelector('tbody tr').setAttribute('data-row-key-value','${nextKey}')">Next</button>
    </body>`;
}

test("read Oklahoma across visible pages and reject partial or changing grids", async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({serviceWorkers:"block"});
    page.setDefaultTimeout(2500);
    let body = listing();
    await page.route("**/*", route => route.fulfill({status:200, contentType:"text/html", body}));
    const result = await capture(page);
    assert.equal(result.total, 2);
    assert.deepEqual(result.headers, columns);
    assert.deepEqual(result.rows.map(row=>row[0]), ["k1","k2"]);
    assert.equal(result.rows[1].at(-1), "Plant Closing");
    for (body of [listing("k1"), listing("k2", 3), listing().replace("<th>Employer", "<th>Employer name"),
                  listing().replace("<button", "<button disabled"),
                  listing().replace("1 to 1", "1 to 2")]) {
      await assert.rejects(capture(page), /Oklahoma/);
    }
  } finally {
    await browser.close();
  }
});

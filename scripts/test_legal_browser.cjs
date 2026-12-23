// Exercise the static links even when a bundle fails or a visitor blocks JavaScript.
const assert = require("node:assert/strict");
const {readdirSync} = require("node:fs");
const {join} = require("node:path");
const {chromium} = require("playwright");

const dir = join(__dirname, "../frontend");
const pages = readdirSync(dir).filter(file => file.endsWith(".html"));
const policies = new Map([["privacy.html", "Privacy Policy"], ["terms.html", "Terms of Use"]]);

async function check(browser, width) {
  const origin = "https://site.example.invalid";
  const page = await browser.newPage({javaScriptEnabled: false, viewport: {width, height: 800}});
  page.setDefaultTimeout(5000);
  const unexpected = [];
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin === origin && /^\/[\w-]+\.(?:html|css|svg)$/.test(url.pathname)) {
      return route.fulfill({path: join(dir, url.pathname)});
    }
    unexpected.push(url.href);
    return route.abort();
  });

  for (const file of pages) {
    await page.goto(origin + "/" + file);
    const footer = page.getByRole("contentinfo");
    const links = footer.getByRole("navigation", {name: "Legal"}).getByRole("link");
    assert.deepEqual(await links.allTextContents(), [...policies.values()], file);
    for (const [path, title] of policies) {
      const link = footer.getByRole("link", {name: title, exact: true});
      assert.equal(await link.getAttribute("href"), "./" + path, file);
      assert.equal(await link.getAttribute("aria-current"), file === path ? "page" : null, file);
      const box = await link.boundingBox();
      assert(box && box.height >= 44 && box.x >= 0 && box.x + box.width <= width, file);
    }
    if (policies.has(file)) {
      assert.equal(await page.locator("h1").innerText(), policies.get(file));
      assert(await page.locator("main h2").count() > 0, file);
      assert.equal(await page.locator("script").count(), 0);
      const contact = page.locator('main a[href^="mailto:"]');
      assert.equal(await contact.getAttribute("href"), "mailto:support@warnwatcher.com");
      assert.equal(await contact.innerText(), "support@warnwatcher.com");
    }
    if (policies.has(file) || file === "index.html" || file === "signup.html") {
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), file);
    }
  }
  await page.goto(origin + "/index.html");
  for (const [file, title] of policies) {
    await page.getByRole("contentinfo").getByRole("link", {name: title}).press("Enter");
    await page.waitForURL(origin + "/" + file);
    assert.equal(await page.locator("h1").innerText(), title);
  }
  assert.deepEqual(unexpected, []);
  await page.close();
  console.log(`Legal links passed on ${pages.length} pages at ${width}px without JavaScript or network access.`);
}

async function main() {
  const browser = await chromium.launch();
  try {
    for (const width of [320, 390, 1280]) await check(browser, width);
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});

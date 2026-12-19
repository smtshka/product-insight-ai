const assert = require("node:assert/strict");
const { chromium } = require("playwright");
const { url, preflight } = require("./target.cjs");

assert(["127.0.0.1", "localhost"].includes(url.hostname), "Local regression only");
const group = "Непонятен статус перевода";

async function test(browser) {
  const context = await browser.newContext();
  await preflight(context);
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  await page.goto(url.href);
  await page.locator(".sample:enabled").click();
  await page.locator(".preview-button").click();
  await page.locator(".confirm input").check();
  const created = page.waitForResponse(r => r.url().endsWith("/runs") && r.request().method() === "POST");
  await page.locator(".confirm .primary").click();
  const run = await (await created).json();
  const api = new URL("/api/v1/runs/" + run.run_id, url).href;
  await page.locator(".reports .completed").waitFor();
  const row = page.locator('.source-row[data-row="2"]');
  const dialog = page.locator("dialog.editor");
  const open = async () => row.locator(".edit-action").click();
  const reason = dialog.locator("#reason");
  const get = async suffix => (await context.request.get(api + suffix)).json();

  async function checkGroup(count) {
    const summary = await get("");
    const issue = summary.groups.find(i => i.title === group);
    assert.equal(summary.eligible_count, 9);
    assert.equal(summary.coverage.total_count, 9);
    assert.equal(issue.count, count);
    assert.equal(issue.share_pct, count === 2 ? 22.2 : 11.1);
    const button = page.locator(".groups button").filter({ hasText: group });
    await button.locator("strong").filter({ hasText: new RegExp("^" + count + "$") }).waitFor();
    assert.match(await button.innerText(), count === 2 ? /22,2\s*%/ : /11,1\s*%/);
  }

  async function save(expectedReason, size) {
    const saved = page.waitForResponse(r => r.url().startsWith(api + "/reviews/") &&
      r.request().method() === "PUT");
    await dialog.locator(".edit-footer .primary").click();
    const response = await saved;
    assert.equal(response.status(), 200);
    const body = response.request().postDataJSON();
    const { review, revision } = await response.json();
    assert.equal(body.reason, expectedReason);
    assert.equal(review.reason, expectedReason);
    assert.equal(review.problems.length, size);
    assert.equal(review.status, "succeeded");
    assert.equal(revision, body.expected_revision + 1);
    await dialog.waitFor({ state: "hidden" });
    return review;
  }

  await checkGroup(2);
  await open();
  await dialog.getByRole("button", { name: "Удалить" }).click();
  await reason.selectOption("outside_taxonomy");
  await save("outside_taxonomy", 0);
  await checkGroup(1);
  assert.match(await row.innerText(), /Вне справочника/);

  await open();
  assert.equal(await reason.inputValue(), "outside_taxonomy");
  await dialog.getByText("Выделить весь отзыв").click();
  await dialog.getByLabel("Добавить проблему").selectOption({ label: group });
  await dialog.getByRole("button", { name: "+ Добавить" }).click();
  const restored = await save(null, 1);
  assert.equal(restored.needs_review, false);
  assert.equal(restored.problems[0].source, "manual");
  await checkGroup(2);
  await page.reload();
  await page.locator(".tabs button").nth(1).click();
  await page.locator(".history button").first().click();
  await page.locator(".reports .completed").waitFor();
  await checkGroup(2);
  assert.doesNotMatch(await row.innerText(), /вне справочника/i);
  if (process.env.SCREENSHOT_DIR) {
    await row.screenshot({path: require("node:path").join(process.env.SCREENSHOT_DIR, "row-2.png")});
  }
  assert.match(await row.innerText(), /Вручную/);
  assert.equal(await row.locator('.assignment [data-source="manual"]').innerText(), "Вручную");
  assert.match(await row.innerText(), /Ручное решение/);
  const { items } = await get("/edits");
  assert.deepEqual(items.map(i => [i.before_json.reason, i.after_json.reason]),
    [[null, "outside_taxonomy"], ["outside_taxonomy", null]]);
  assert.equal(items[0].before_json.problems[0].source, "demo");
  assert.equal(items[1].after_json.problems[0].source, "manual");
  await open();
  assert.equal(await reason.inputValue(), "");
  // An explicit additional complaint may coexist with a classified problem.
  await reason.selectOption("outside_taxonomy");
  await save("outside_taxonomy", 1);
  await row.getByText("Ещё одна жалоба вне справочника").waitFor();
  await checkGroup(2);
  await context.close();
  console.log("PASS review 2 -> 1 -> 2, reason reset, revision, reload, history, explicit extra complaint");
}

(async () => {
  const browser = await chromium.launch(process.env.CHROME_PATH ?
    { executablePath: process.env.CHROME_PATH } : { channel: "chrome" });
  try { await test(browser); } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });

const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require("playwright");

const url = new URL(process.env.APP_URL || "http://127.0.0.1:8000/");
assert(["127.0.0.1", "localhost"].includes(url.hostname), "Local demo only");
const group = "Непонятен статус перевода";
const hypothesis = "Возможно, участники ищут статус сразу после отправки.";
const question = "Как вы узнаёте, что перевод дошёл?";
const fragment = "После отправки не вижу статус";

async function openCard(page) {
  await page.locator(".groups button").filter({ hasText: group }).click();
  await page.locator(".open-card").click();
  await page.locator(".research .observation").waitFor();
}

async function fromHistory(page) {
  await page.goto(url.href);
  await page.locator(".sample:enabled").waitFor();
  await page.locator(".tabs button").nth(1).click();
  await page.locator(".history button").first().click();
  await page.locator(".reports .completed").waitFor();
  await openCard(page);
}

async function test(browser) {
  const context = await browser.newContext({ viewport: { width: 1366, height: 960 } });
  const errors = [];
  context.on("page", p => {
    p.setDefaultTimeout(15000);
    p.on("pageerror", e => errors.push(e.message));
  });
  await context.route("**/*", route => route.request().url().startsWith(url.origin + "/") ?
    route.continue() : route.abort());
  const page = await context.newPage();
  const dialog = page.getByRole("dialog", { name: "Карточка проблемы" });
  const button = name => dialog.getByRole("button", { name, exact: true });
  const screenshot = async name => {
    if (process.env.SCREENSHOT_DIR) {
      await page.screenshot({ path: path.join(process.env.SCREENSHOT_DIR, name + ".png") });
    }
  };
  await page.goto(url.href);
  await page.locator(".sample:enabled").click();
  await page.locator(".preview-button").click();
  await page.locator(".confirm input").check();
  await page.route("**/api/v1/runs/*", route => route.abort(), { times: 1 });
  const created = page.waitForResponse(r => r.url().endsWith("/runs") && r.request().method() === "POST");
  await page.locator(".confirm .primary").click();
  const run = await (await created).json();
  assert.equal(run.mode, "demo");
  await page.locator(".reports [role=alert]").filter({ hasText: "Нет связи" }).waitFor();
  await page.locator(".reports .completed").waitFor();
  await page.locator(".filters button").nth(2).click();
  await page.locator(".sources .zero").waitFor();
  await page.locator(".back").click();
  await page.locator(".history button").first().click();
  await page.locator('.source-row[data-row="7"] .edit-action').click();
  await page.locator("#evidence").evaluate((input, text) => {
    input.focus();
    input.setSelectionRange(0, text.length);
    input.dispatchEvent(new Event("select", { bubbles: true }));
  }, fragment);
  await page.locator(".chosen").filter({ hasText: fragment }).waitFor();
  await page.locator(".binding").filter({ hasText: group }).getByText("Заменить цитату").click();
  const apiUrl = new URL("/api/v1/runs/" + run.run_id, url).href;
  const oldSummary = await (await context.request.get(apiUrl)).json();
  const oldRows = await (await context.request.get(apiUrl + "/reviews")).json();
  // Replay stale snapshots after a successful edit, then allow the next poll through.
  await page.route(apiUrl, route => route.fulfill({ json: oldSummary }), { times: 1 });
  await page.route(apiUrl + "/reviews", route => route.fulfill({ json: oldRows }), { times: 1 });
  const staleRows = page.waitForResponse(r => r.url() === apiUrl + "/reviews");
  await page.locator(".edit-footer .primary").click();
  await page.locator(".change-notice").waitFor();
  assert.equal((await (await staleRows).json()).revision, oldRows.revision);
  await page.locator(".edit-log").waitFor();
  assert.equal(Number(await page.locator(".overview").getAttribute("data-revision")), oldSummary.revision + 1);
  assert.match(await page.locator('.source-row[data-row="7"]').innerText(), /Вручную/);
  await openCard(page);
  assert.match(await dialog.locator(".observation").innerText(), /2 из 9/);
  const quotes = dialog.getByRole("checkbox");
  assert.equal(await quotes.count(), 2);
  assert.match(await dialog.locator(".evidence-list").innerText(), /Вручную/);
  await quotes.first().check();
  await button("Сохранить черновик").click();
  await button("Подтвердить").waitFor();
  assert(await button("Подтвердить").isDisabled());
  await quotes.last().check();
  await page.locator("#hypothesis").fill(hypothesis);
  await page.locator("#question").fill(question);
  await button("Сохранить черновик").click();
  await button("Подтвердить").click();
  await button("Скачать TXT").waitFor();
  const stranger = await browser.newContext();
  try {
    const isolated = await stranger.newPage();
    await isolated.goto(url.href);
    await isolated.locator(".sample:enabled").waitFor();
    const api = new URL("/api/v1/runs/" + run.run_id, url);
    assert.equal((await stranger.request.get(api.href)).status(), 404);
    const summary = await (await context.request.get(api.href)).json();
    const issue = summary.groups.find(item => item.title === group);
    const cardUrl = api.href + "/cards/" + issue.issue_id;
    assert.equal((await stranger.request.get(cardUrl)).status(), 404);
    assert.equal((await stranger.request.get(cardUrl + "/export?revision=" + summary.revision)).status(), 404);
  } finally { await stranger.close(); }
  await screenshot("card");
  for (const width of [320, 390]) {
    await page.setViewportSize({ width, height: 844 });
    assert(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth &&
      document.documentElement.scrollWidth <= window.innerWidth));
  }
  await screenshot("card-mobile");
  const downloading = page.waitForEvent("download");
  await button("Скачать TXT").click();
  const file = await downloading;
  assert.match(file.suggestedFilename(), /-v\d+\.txt$/);
  const chunks = [];
  for await (const chunk of await file.createReadStream()) chunks.push(chunk);
  const report = new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks));
  for (const expected of [hypothesis, question, "Демо-режим", "2 из 9",
    "Строка 7 · manual · «" + fragment + "»", "Все отзывы группы"]) assert(report.includes(expected), expected);
  await page.keyboard.press("Escape");
  await fromHistory(page);
  await button("Скачать TXT").waitFor();

  const other = await context.newPage();
  await fromHistory(other);
  await other.locator("#question").fill("Вариант второй вкладки?");
  await page.locator("#hypothesis").fill("Изменение первой вкладки.");
  await button("Сохранить черновик").click();
  await button("Подтвердить").waitFor();
  await other.getByText("Сохранить черновик").click();
  await other.locator("dialog .conflict").filter({ hasText: "Изменение первой вкладки" }).waitFor();
  assert.equal(await other.locator("#question").inputValue(), "Вариант второй вкладки?");
  await other.getByText("Взять сохранённую версию").click();
  assert.equal(await other.locator("#question").inputValue(), question);
  assert.deepEqual(errors, []);
  console.log("PASS demo import, retry, empty filter, history, review, stale reads, draft, verify, TXT, mobile, conflict");
  await context.close();
}

(async () => {
  const browser = await chromium.launch(process.env.CHROME_PATH ?
    { executablePath: process.env.CHROME_PATH } : { channel: "chrome" });
  try { await test(browser); } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });

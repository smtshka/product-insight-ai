// Local only. Each short-lived context stays within five uploads per minute.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");
const { url, preflight } = require("./target.cjs");

assert(["127.0.0.1", "localhost"].includes(url.hostname), "Local UX tests only");

async function open(browser) {
  const page = await browser.newPage({ reducedMotion: "reduce", viewport: { width: 1366, height: 900 } });
  page.setDefaultTimeout(12000);
  await preflight(page.context());
  await page.goto(url.href);
  await page.locator(".sample:enabled").waitFor();
  return page;
}

async function upload(page, text) {
  await page.locator('input[type="file"]').setInputFiles({
    name: "example.csv", mimeType: "text/csv", buffer: Buffer.from(text),
  });
}

async function columns(browser) {
  const cases = ["Отзыв", "Отзывы", "Текст отзыва", "Комментарий", "Комментарий клиента",
    "text", "Feedback", "REVIEW", "comment", "review,comment", "Описание", "Отзыв,Текст отзыва"];
  for (let i = 0; i < cases.length; i += 4) {
    const page = await open(browser);
    for (const header of cases.slice(i, i + 4)) {
      const blank = header.includes(",") || header === "Описание";
      await upload(page, "id," + header + "\n1,Очень длинное сообщение о переводе" +
        (header.includes(",") ? ",Спасибо" : ""));
      const select = page.getByLabel("Столбец с отзывами");
      await page.locator(".settings fieldset:enabled").waitFor();
      assert.equal(await select.inputValue(), blank ? "" : header);
      assert.equal(await page.locator(".preview-button").isDisabled(), blank);
      assert(!(await page.locator(".parsing").evaluate(el => el.open)));
      await page.getByLabel("Убрать файл").click();
    }
    await page.close();
  }
  console.log("PASS nine header aliases, ambiguous and unknown columns");
}

async function delimiter(browser) {
  const page = await open(browser);
  await upload(page, "text,id;code\nСпасибо,1");
  await page.getByRole("alert").filter({ hasText: "разделитель" }).waitFor();
  const summary = page.locator(".parsing summary");
  const select = page.getByLabel("Разделитель CSV");
  await select.waitFor();
  await summary.press("Enter");
  assert(await select.isHidden());
  assert(await page.getByRole("alert").isVisible());
  await summary.press("Space");
  await select.selectOption(",");
  await page.locator(".preview-button:enabled").waitFor();
  assert.equal(await page.getByLabel("Столбец с отзывами").inputValue(), "text");
  assert(await select.isVisible());
  assert(await page.getByRole("alert").isHidden());
  await page.close();
  console.log("PASS CSV attention, manual disclosure and delimiter recovery");
}

async function duplicates(browser) {
  const page = await open(browser);
  await page.locator(".sample").click();
  await page.locator(".preview-button:enabled").waitFor();
  const original = page.waitForResponse(r => r.url().endsWith("/preview"));
  await page.locator(".preview-button").click();
  const first = await (await original).json();
  assert(first.fingerprint && first.eligible_count === 9);
  const consent = page.locator(".confirm input");
  await consent.check();
  let resume;
  const paused = new Promise(resolve => { resume = resolve; });
  await page.route("**/api/v1/preview", async route => {
    await paused;
    await route.continue();
  }, { times: 1 });
  const copies = page.getByLabel("Учитывать копии как отдельные отзывы");
  await copies.click();
  await page.locator(".progress").waitFor();
  assert(await page.locator(".confirm").isHidden());
  const next = page.waitForResponse(r => r.url().endsWith("/preview"));
  resume();
  const updated = await (await next).json();
  assert(updated.fingerprint && updated.fingerprint !== first.fingerprint);
  await consent.waitFor();
  assert(await copies.isChecked());
  assert.deepEqual(await page.locator(".counts b").allTextContents(), ["12", "11", "2", "1"]);
  assert(!await consent.isChecked());
  assert(await page.locator(".confirm .primary").isDisabled());
  await consent.check();
  const accepted = page.waitForResponse(r => r.url().endsWith("/runs") && r.request().method() === "POST");
  await page.locator(".confirm .primary").click();
  const response = await accepted;
  assert.equal(response.status(), 202);
  const receipt = await response.json();
  assert.equal(receipt.eligible_count, 11);
  // HTTP 202 requires a matching proof of the file and all parameters on the server.
  const details = await page.request.get(new URL("/api/v1/runs/" + receipt.run_id, url).href);
  assert.equal((await details.json()).duplicate_policy, "keep_all");
  await page.locator(".reports .completed").waitFor();
  await page.close();
  console.log("PASS duplicates invalidate preview, consent and fingerprint, keep_all 11/12");
}

async function restoreFirstOnly(browser) {
  const page = await open(browser);
  await page.locator(".sample").click();
  await page.locator(".preview-button:enabled").waitFor();
  const consent = page.locator(".confirm input");
  const start = page.locator(".confirm .primary");
  const copies = page.getByLabel("Учитывать копии как отдельные отзывы");
  async function preview(control, count) {
    const response = page.waitForResponse(r => r.url().endsWith("/preview"));
    await control.click();
    const result = await (await response).json();
    assert.equal(result.eligible_count, count);
    assert.match(result.fingerprint, /^[0-9a-f]{64}$/);
    await consent.waitFor();
    assert.equal(await copies.isChecked(), count === 11);
    assert.equal(await page.locator(".counts b").nth(1).textContent(), String(count));
    assert(!await consent.isChecked());
    assert(await start.isDisabled());
    await consent.check();
    return result.fingerprint;
  }
  const original = await preview(page.locator(".preview-button"), 9);
  const all = await preview(copies, 11);
  assert.notEqual(all, original);
  // Identical file and parameters must produce the original deterministic digest.
  assert.equal(await preview(copies, 9), original);
  const accepted = page.waitForResponse(r => r.url().endsWith("/runs") && r.request().method() === "POST");
  await start.click();
  const response = await accepted;
  assert.equal(response.status(), 202);
  const receipt = await response.json();
  assert.equal(receipt.eligible_count, 9);
  await page.locator(".reports .completed").waitFor();
  const details = await page.request.get(new URL("/api/v1/runs/" + receipt.run_id, url).href);
  assert.equal((await details.json()).duplicate_policy, "first_only");
  await page.close();
  console.log("PASS 9 -> 11 -> 9, consent reset both ways, fingerprints A/B/A, first_only run");
}

async function keyboardAndCard(browser) {
  const page = await open(browser);
  const sample = page.locator(".sample");
  await sample.focus();
  await page.keyboard.press("Tab");
  assert(await page.locator(".drop").evaluate(el => el === document.activeElement));
  await page.keyboard.press("Shift+Tab");
  assert(await sample.evaluate(el => el === document.activeElement && getComputedStyle(el).outlineStyle !== "none"));
  await page.keyboard.press("Enter");
  await page.locator(".preview-button").click();
  await page.locator(".confirm input").check();
  await page.locator(".confirm .primary").click();
  await page.locator(".reports .completed").waitFor();
  await page.locator(".groups button").filter({ hasText: "Непонятен статус перевода" }).click();
  const editor = page.locator(".edit-action").first();
  await editor.press("Enter");
  const dialog = page.getByRole("dialog");
  await dialog.waitFor();
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  assert(await editor.evaluate(el => el === document.activeElement), "Editor must return focus");
  const opener = page.locator(".open-card");
  await opener.press("Enter");
  const hint = dialog.locator("#card-hint");
  const confirm = dialog.getByRole("button", { name: "Подтвердить" });
  await confirm.waitFor();
  assert(await confirm.isDisabled());
  assert.match(await hint.innerText(), /двух разных отзывов/);
  assert.equal(await confirm.getAttribute("aria-describedby"), "card-hint");
  assert.match(await dialog.locator(".observation p").first().textContent(), /22,2\u00a0%/);
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  assert(await opener.evaluate(el => el === document.activeElement), "Card must return focus");
  await page.keyboard.press("Enter");
  const quotes = dialog.getByRole("checkbox");
  await quotes.first().check();
  await quotes.last().check();
  const hypothesis = page.locator("#hypothesis");
  const original = await hypothesis.inputValue();
  const save = dialog.getByRole("button", { name: "Сохранить черновик" });
  await hypothesis.fill("я".repeat(501));
  assert(await save.isDisabled());
  assert.match(await hint.innerText(), /500/);
  await hypothesis.fill("");
  await save.click();
  await confirm.waitFor();
  assert(await confirm.isDisabled());
  assert.match(await dialog.getByRole("status").innerText(), /Черновик сохранён/);
  assert.match(await hint.innerText(), /гипотезу и вопрос/);
  await hypothesis.fill(original);
  assert.match(await hint.innerText(), /сохраните черновик/);
  await save.click();
  await confirm.waitFor();
  assert(await confirm.isEnabled());
  await confirm.click();
  await dialog.getByRole("button", { name: "Скачать TXT" }).waitFor();
  assert.match(await dialog.getByRole("status").innerText(), /Карточка подтверждена/);
  await page.keyboard.press("Escape");
  // Stress the layout with a long status and the maximum denominator, without creating 500 reviews.
  await page.route("**/api/v1/runs", async route => {
    const response = await route.fetch();
    const data = await response.json();
    const item = data.items[0];
    Object.assign(item, { status: "partial", created_at: "2026-09-23T12:45:00Z",
      period_from: "2025-01-01", period_to: "2026-12-31", eligible_count: 500 });
    item.coverage.total_count = 499;
    await route.fulfill({ json: data });
  });
  await page.locator(".back").click();
  await page.locator(".history button").waitFor();
  for (const width of [320, 390, 768, 1366]) {
    await page.setViewportSize({ width, height: 844 });
    const button = page.locator(".history button");
    assert.match(await button.innerText(), /Частично завершён/);
    assert.match(await button.innerText(), /499 из 500/);
    for (const label of ["Дата запуска", "Период отзывов", "Статус", "Разобрано"]) {
      assert(await button.getByText(label, { exact: true }).isVisible());
    }
    assert(await button.locator("svg").isVisible());
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  }
  await page.close();
  console.log("PASS keyboard, modal focus, confirmation hints, history labels and width");
}

(async () => {
  const browser = await chromium.launch(process.env.CHROME_PATH ?
    { executablePath: process.env.CHROME_PATH } : { channel: "chrome" });
  try {
    await columns(browser);
    await delimiter(browser);
    await duplicates(browser);
    await restoreFirstOnly(browser);
    await keyboardAndCard(browser);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });

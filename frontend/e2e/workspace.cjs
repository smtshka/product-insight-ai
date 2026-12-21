// Local demo only. All decisions use the real API, apart from the simulated lost PUT.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { url, preflight } = require("./target.cjs");

const widths = [320, 390, 768, 1024, 1280, 1366];
const statusTitle = "Непонятен статус перевода";
const extended = "После отправки не вижу статус";
const original = "не вижу статус";

async function layout(page, name, fullPage = false) {
  const out = process.env.WORKBENCH_SHOTS;
  for (const width of widths) {
    await page.setViewportSize({ width, height: width < 768 ? 844 : 960 });
    const issues = await page.evaluate(async () => {
      await document.fonts.ready;
      await new Promise(resolve => requestAnimationFrame(resolve));
      const problems = [];
      const root = document.querySelector("dialog[open]") || document;
      if (document.documentElement.scrollWidth > innerWidth) problems.push("page overflow");
      for (const el of document.querySelectorAll("dialog[open],.sources,.desk,.groups,.overview,.edit-body,.edit-footer,.history")) {
        if (el.scrollWidth > el.clientWidth + 1) problems.push(el.className + " overflow");
      }
      if (innerWidth <= 768) {
        for (const node of root.querySelectorAll("button,summary,select,input:not([hidden]),a:not(.skip)")) {
          const el = ["checkbox", "search"].includes(node.type) ? node.closest("label") : node;
          const { height, width } = el.getBoundingClientRect();
          if (width && height && Math.min(width, height) < 44)
            problems.push([node.tagName, node.className, width, height]);
        }
      }
      return problems;
    });
    assert.deepEqual(issues, [], name + " " + width + " " + JSON.stringify(issues));
    if (out && (width === 390 || width === 1366 || ["results", "card", "editor", "all"].includes(name))) {
      await page.screenshot({ path: path.join(out, name + "-" + width + ".png"), fullPage });
    }
  }
}

async function start(page, inspectPreview = false) {
  await page.locator(".preview-button:enabled").click();
  if (inspectPreview) {
    await page.locator(".confirm input").waitFor();
    await layout(page, "preview", true);
  }
  await page.locator(".confirm input").check();
  await page.locator(".confirm .primary").click();
  await page.locator(".reports .completed").waitFor();
}

async function select(page, fragment) {
  await page.locator("#evidence").evaluate((input, value) => {
    const start = input.value.lastIndexOf(value);
    if (start < 0 || !input.readOnly) throw Error("Missing read-only source");
    input.focus();
    input.setSelectionRange(start, start + value.length);
    input.dispatchEvent(new Event("select"));
  }, fragment);
}

async function unicodeHighlight(page) {
  const text = "😀 Странно\r\nСтранно " + "Я".repeat(1500);
  await page.goto(url.href);
  await page.locator(".sample:enabled").waitFor();
  await page.locator('input[type="file"]').setInputFiles({
    name: "unicode.csv", mimeType: "text/csv", buffer: Buffer.from('Отзыв\r\n"' + text + '"\r\n'),
  });
  await page.locator(".settings fieldset:enabled").waitFor();
  await page.getByLabel("Начало периода").fill("2026-01-01");
  await page.getByLabel("Конец периода").fill("2026-01-31");
  await start(page);
  await page.setViewportSize({ width: 320, height: 844 });
  await page.locator(".edit-action").click();
  const field = page.locator("#evidence");
  await field.evaluate(input => input.setSelectionRange(0, 0));
  await field.press("Shift+ArrowRight");
  await page.locator(".chosen mark").filter({ hasText: "😀" }).waitFor();
  assert.match(await page.locator("#quote-size").innerText(), /Выделено 1 ·/);
  await page.getByLabel("Добавить проблему").selectOption({ label: statusTitle });
  const add = page.getByRole("button", { name: "+ Добавить" });
  await select(page, "Я".repeat(121));
  await page.getByText("Сократите выделение.").waitFor();
  assert(await add.isDisabled());
  await select(page, "Я".repeat(120));
  await page.locator(".chosen mark").waitFor();
  assert(await add.isEnabled());
  await select(page, "Странно");
  await page.locator(".chosen mark").filter({ hasText: "Странно" }).waitFor();
  await add.click();
  const marker = page.locator(".range-marker");
  assert.equal(await marker.getAttribute("aria-hidden"), "true");
  assert.equal(await marker.locator("mark").evaluate(n => n.previousSibling.textContent), "😀 Странно\r\n");
  assert.equal(await marker.textContent(), text);
  const saved = page.waitForResponse(r => r.url().includes("/reviews/") && r.request().method() === "PUT");
  await page.locator(".edit-footer .primary").click();
  const { review } = await (await saved).json();
  assert.equal(review.original_text, text);
  assert.equal(review.problems[0].start, [..."😀 Странно\r\n"].length);
  const source = page.locator(".source-content > p");
  await source.locator("mark").waitFor();
  assert.equal(await source.textContent(), text);
  assert.equal(await source.locator("mark").textContent(), "Странно");
  assert.equal(await source.locator("mark").evaluate(n => n.previousSibling.textContent), "😀 Странно\r\n");
  await layout(page, "unicode", true);
}

async function workspace(browser) {
  assert(["127.0.0.1", "localhost"].includes(url.hostname));
  const context = await browser.newContext({ reducedMotion: "reduce", locale: "ru-RU" });
  try {
    await preflight(context);
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", e => errors.push(e.name));
    page.setDefaultTimeout(15000);
    const l = selector => page.locator(selector);
    const row = n => l('.source-row[data-row="' + n + '"]');
    const group = name => l(".groups button").filter({ hasText: name });
    const rows = () => l(".source-row").evaluateAll(items => items.map(el => Number(el.dataset.row)));
    const focused = el => el.evaluate(node => node === document.activeElement);
    const go = async name => {
      await group(name).press("Enter");
      await l("#source-title").filter({ hasText: name }).waitFor();
      await l(".card-facts").waitFor();
      await l(".sources:focus").waitFor();
    };
    await page.goto(url.href);
    await l(".sample:enabled").waitFor();
    await layout(page, "import", true);
    await page.keyboard.press("Tab");
    assert(await focused(l(".skip")));
    await page.keyboard.press("Enter");
    assert(await focused(l("#main")));
    await l(".sample").click();
    await start(page, true);
    await page.evaluate(() => window.scrollTo(0, 0));
    const all = Array.from({ length: 12 }, (_, i) => i + 2);
    assert.deepEqual(await rows(), all);
    assert.deepEqual(await l(".totals b").allTextContents(), ["12", "9", "1", "2", "2"]);
    assert.match(await l(".totals").innerText(), /Исключено копий\s*2/);
    const quality = l(".quality-link");
    await quality.press("Enter");
    const note = page.getByRole("dialog", { name: "Контрольный эксперимент 7B" });
    assert.match(await note.innerText(), /80 уникальных\s+синтетических/);
    assert.deepEqual(await note.locator("dd").allTextContents(),
      ["69", "0", "3", "100\u00a0%", "95,83\u00a0%", "97,87\u00a0%", "93,75\u00a0%", "69/69"]);
    await layout(page, "quality");
    await page.keyboard.press("Escape");
    await note.waitFor({ state: "hidden" });
    assert(await focused(quality));
    assert.match(await row(9).innerText(), /Без жалобы/);
    assert.deepEqual(await row(7).locator("mark").allTextContents(), [original, "не могу открыть чек"]);
    await layout(page, "all", true);
    await l(".filters button").filter({ hasText: "Без решения" }).click();
    assert.deepEqual(await rows(), []);
    assert.match(await l(".sources .definition").innerText(), /Без жалобы.*На проверку.*Исключённые/);
    await l(".filters button").filter({ hasText: "Исключённые" }).click();
    assert.deepEqual(await rows(), [5, 6, 12]);
    assert.match(await row(6).innerText(), /Пустое поле/);
    assert.match(await row(5).innerText(), /Копия строки 3/);
    assert.equal(await l(".review-flag").count(), 0);
    assert.equal(await l(".edit-action").count(), 0);
    await l(".filters button").filter({ hasText: "На проверку" }).click();
    assert.deepEqual(await rows(), [13]);
    assert.match(await row(13).innerText(), /Неоднозначно/);
    assert.match(await row(13).locator(".review-flag").innerText(), /На проверку/);
    await go("Чек недоступен");
    assert.deepEqual(await rows(), [3, 7]);
    assert.deepEqual(await row(7).locator("mark").allTextContents(), ["не могу открыть чек"]);
    await go(statusTitle);
    assert.deepEqual(await rows(), [2, 7]);
    const mark = row(7).locator("mark");
    assert.equal(await mark.textContent(), original);
    assert.equal(await row(7).locator(".assignment").count(), 2);
    await l(".return-links button").click();
    assert.deepEqual(await rows(), all);
    await group(statusTitle).click();
    await l(".card-facts").waitFor();
    await page.evaluate(() => window.scrollTo(0, 0));
    await layout(page, "results", true);

    const editor = row(7).locator(".edit-action");
    const replace = l(".binding").filter({ hasText: statusTitle }).getByText("Заменить цитату");
    const edit = async fragment => {
      await editor.press("Enter");
      await select(page, fragment);
      assert.match(await l("#quote-size").innerText(), new RegExp("Выделено " + [...fragment].length + " .*120"));
      await replace.click();
    };
    await edit(extended);
    assert.equal(await l(".binding [data-source=manual]").count(), 0);
    assert.equal(await l(".binding .pending-link").innerText(), "Не сохранено");
    assert.equal(await l(".range-marker mark").textContent(), extended);
    assert(await l(".range-marker").isVisible());
    assert.match(await l(".unsaved").innerText(), /Изменено · не сохранено/);
    await l("dialog").getByText("Отмена").click();
    assert(await focused(editor));
    assert.equal(await mark.textContent(), original);
    assert.equal(await l(".event").count(), 0);
    await edit(extended);
    await layout(page, "editor");
    await page.route("**/reviews/*", r => r.abort(), { times: 1 });
    await l(".edit-footer .primary").click();
    await l("dialog [role=alert]").filter({ hasText: "не подтвердил" }).waitFor();
    assert(await l(".pending-link").isVisible());
    await layout(page, "error");
    await l(".edit-footer .primary").click();
    await l(".change-notice").waitFor();
    assert(await focused(editor));
    assert.equal(await mark.textContent(), extended);
    assert.equal(await row(7).locator('[data-source="manual"]').count(), 1);
    assert.equal(await row(7).locator('[data-source="demo"]').count(), 1);
    await l(".card-facts").waitFor();
    await page.evaluate(() => window.scrollTo(0, 0));
    await layout(page, "corrected", true);

    const open = l(".open-card");
    await open.press("Enter");
    const dialog = page.getByRole("dialog");
    const quotes = dialog.getByRole("checkbox");
    await quotes.first().check();
    await quotes.last().check();
    await dialog.getByText("Сохранить черновик").click();
    await dialog.getByText("Подтвердить", { exact: true }).click();
    const download = dialog.getByText("Скачать TXT");
    await download.waitFor();
    await l(".desk .card-facts li").last().waitFor();
    assert.equal(await l(".desk .card-facts li").count(), 2);
    assert.match(await dialog.innerText(), /Гипотеза ещё не проверена/);
    await dialog.evaluate(el => el.scrollTo(0, 0));
    await layout(page, "card");
    await page.setViewportSize({ width: 390, height: 844 });
    await download.scrollIntoViewIfNeeded();
    if (process.env.WORKBENCH_SHOTS)
      await page.screenshot({ path: path.join(process.env.WORKBENCH_SHOTS, "export-390.png") });
    const done = page.waitForEvent("download");
    await download.click();
    const txt = fs.readFileSync(await (await done).path(), "utf8");
    assert(txt.includes("Строка 7 · manual · «" + extended + "»") && txt.includes("Строка 2 · demo"));
    assert(txt.includes("Все отзывы группы") && txt.includes("2 из 9"));
    await page.keyboard.press("Escape");
    assert(await focused(open));
    await edit(original);
    assert.equal(await l(".binding [data-source=manual]").count(), 0);
    await l(".reset-hint").waitFor();
    await l(".edit-footer .primary").click();
    await l(".desk .card-state").filter({ hasText: "Черновик" }).waitFor();
    await l(".card-facts").waitFor();
    assert.equal(await l(".desk li").count(), 1);
    assert.match(await l(".desk li").innerText(), /№ 2/);
    await page.evaluate(() => window.scrollTo(0, 0));
    await layout(page, "reset", true);
    await open.click();
    await quotes.first().waitFor();
    assert.equal(await download.count(), 0);
    assert(await dialog.getByText("Подтвердить", { exact: true }).isDisabled());
    await page.keyboard.press("Escape");
    await l(".edit-log summary").click();
    await l(".event").first().waitFor();
    assert.equal(await l(".event").count(), 4);
    await page.evaluate(() => window.scrollTo(0, 0));
    await layout(page, "changes", true);
    await l(".back").click();
    await l(".history button").waitFor();
    await layout(page, "history", true);
    await page.getByRole("button", { name: "Справочник", exact: true }).click();
    await l(".directory article").waitFor();
    assert.equal(await l(".directory nav button").count(), 7);
    await layout(page, "directory", true);
    // A second independent import uses its own anonymous session (five uploads/minute).
    const unicode = await browser.newPage({ reducedMotion: "reduce", locale: "ru-RU" });
    unicode.on("pageerror", e => errors.push(e.name));
    try { await unicodeHighlight(unicode); } finally { await unicode.close(); }
    assert.deepEqual(errors, []);
    console.log("PASS workspace: all rows, filters, exact highlights, edit, cancel, recovery, verification, TXT, reset, focus and six widths");
  } finally { await context.close(); }
}

module.exports = workspace;
if (require.main === module) {
  (async () => {
    const browser = await chromium.launch(process.env.CHROME_PATH ?
      { executablePath: process.env.CHROME_PATH } : { channel: "chrome" });
    try { await workspace(browser); } finally { await browser.close(); }
  })().catch(error => { console.error(error); process.exitCode = 1; });
}

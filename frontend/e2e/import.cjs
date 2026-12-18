const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { existsSync } = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");

const url = new URL(process.env.APP_URL || "http://127.0.0.1:8000/");
assert(["127.0.0.1", "localhost"].includes(url.hostname), "Local demo only");
const group = "Непонятен статус перевода";
const quote = "Что в итоге с деньгами?";
const rows = [
  ["Номер", "Сообщение"],
  ["1", "Перевод отправил, статус неясен."],
  ["2", '🙂 "Перевод"\n' + quote],
  ["3", "  ПЕРЕВОД   отправил, СТАТУС НЕЯСЕН. "],
  ["4", " "],
  ["5", "Всё удобно."],
  ["6", "Спасибо."],
];

function upload(format) {
  if (format === "csv") {
    const data = rows.map(row => row.map(s => '"' + s.replaceAll('"', '""') + '"').join(";")).join("\r\n");
    return { name: "test.csv", mimeType: "text/csv", buffer: Buffer.from("\uFEFF" + data) };
  }
  // Reuse the backend's pinned openpyxl. No binary fixture or extra npm dependency.
  const local = path.resolve(__dirname, "../../.venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
  const buffer = execFileSync(existsSync(local) ? local : "python", ["-c", `
import io, json, sys
from openpyxl import Workbook
book = Workbook()
book.active.title = "First"
for row in json.loads(sys.stdin.buffer.read()):
    book.active.append(row)
book.create_sheet("Other").append(["Ignored"])
out = io.BytesIO()
book.save(out)
sys.stdout.buffer.write(out.getvalue())
`], { input: JSON.stringify(rows) });
  return { name: "test.xlsx", mimeType: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", buffer };
}

async function check(browser, format) {
  const context = await browser.newContext({ serviceWorkers: "block" });
  const errors = [];
  let starts = 0;
  await context.route("**/*", route => {
    const request = route.request();
    if (new URL(request.url()).origin !== url.origin) {
      errors.push("external request");
      return route.abort();
    }
    if (request.method() === "POST" && request.url().endsWith("/runs")) starts++;
    return route.continue();
  });
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  page.on("pageerror", () => errors.push("page error"));
  await page.goto(url.href);
  await page.locator(".sample:enabled").waitFor();
  const file = page.locator('input[type="file"]');
  await file.setInputFiles({ name: "bad.csv", mimeType: "text/csv", buffer: Buffer.from("a,a\n1,2") });
  await page.getByRole("alert").filter({ hasText: "уникальными" }).waitFor();
  assert.equal(starts, 0);
  assert(await page.locator(".preview-button").isDisabled());
  await page.getByLabel("Убрать файл").click();
  await file.setInputFiles(upload(format));
  if (format === "xlsx") await page.getByText(/Лист «First»/).waitFor();
  await page.getByLabel("Столбец с отзывами").selectOption({ label: "Сообщение" });
  await page.getByLabel("Начало периода").fill("2026-01-01");
  await page.getByLabel("Конец периода").fill("2026-01-31");
  await page.locator(".preview-button").click();
  await page.locator(".confirm input").waitFor();
  assert.deepEqual(await page.locator(".counts b").allTextContents(), ["6", "4", "1", "2"]);
  assert.equal(await page.locator(".rows tbody .excluded").count(), 2);
  assert(await page.locator(".confirm .primary").isDisabled());
  await page.locator(".confirm input").check();
  const created = page.waitForResponse(r => r.url().endsWith("/runs") && r.request().method() === "POST");
  await page.locator(".confirm .primary").click();
  const run = await (await created).json();
  assert.equal(run.mode, "demo");
  const api = new URL("/api/v1/runs/" + run.run_id, url).href;
  await page.locator(".reports .completed").waitFor();
  const problem = page.locator(".groups button").filter({ hasText: group });
  assert.equal(await problem.locator("strong").innerText(), "1");
  assert.match(await problem.innerText(), /25\s*%/);
  await page.locator('.source-row[data-row="3"] .edit-action').click();
  await page.locator("#evidence").evaluate((input, text) => {
    const i = input.value.indexOf(text);
    input.focus();
    input.setSelectionRange(i, i + text.length);
    input.dispatchEvent(new Event("select", { bubbles: true }));
  }, quote);
  await page.getByLabel("Добавить проблему").selectOption({ label: group });
  await page.getByRole("button", { name: "+ Добавить" }).click();
  await page.locator("#reason").selectOption("");
  await page.locator(".edit-footer .primary").click();
  await page.locator(".change-notice").waitFor();
  assert.equal(await problem.locator("strong").innerText(), "2");
  assert.match(await problem.innerText(), /50\s*%/);
  assert.match(await page.locator(".completion").innerText(), /4 из 4/);
  assert.match(await page.locator(".breakdown").innerText(), /Вручную\s*1/);
  await problem.click();
  await page.locator(".open-card").click();
  const dialog = page.getByRole("dialog", { name: "Карточка проблемы" });
  await dialog.getByText(/2 из 4/).first().waitFor();
  const quotes = dialog.getByRole("checkbox");
  assert.equal(await quotes.count(), 2);
  await quotes.first().check();
  await quotes.last().check();
  await dialog.getByRole("button", { name: "Сохранить черновик" }).click();
  await dialog.getByRole("button", { name: "Подтвердить" }).click();
  const downloading = page.waitForEvent("download");
  await dialog.getByRole("button", { name: "Скачать TXT" }).click();
  const chunks = [];
  for await (const chunk of await (await downloading).createReadStream()) chunks.push(chunk);
  const report = new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks));
  assert(report.includes("2 из 4") && report.includes("Строка 3 · manual · «" + quote + "»"));
  assert(report.includes(rows[2][1]) && !report.includes(rows[3][1]));
  await page.keyboard.press("Escape");

  // Test presentation of an incomplete run via intercepted reads, never modifying the DB.
  await page.locator(".back").click();
  await page.locator(".history button").waitFor();
  await page.route(api, async route => {
    const response = await route.fetch();
    const data = await response.json();
    Object.assign(data, { status: "partial", stop_reason: "run_budget" });
    Object.assign(data.counts, { succeeded: 3, budget_exceeded: 1 });
    Object.assign(data.coverage, { machine_count: 3, total_count: 3, remaining_count: 1, total_pct: 75, machine_pct: 75 });
    await route.fulfill({ json: data });
  }, { times: 1 });
  await page.route(api + "/reviews", async route => {
    const data = await (await route.fetch()).json();
    Object.assign(data.items.find(r => r.source_row === 7), {
      status: "budget_exceeded", classified: false, error_type: "run_budget", reason: null,
    });
    await route.fulfill({ json: data });
  }, { times: 1 });
  await page.locator(".history button").click();
  await page.locator(".reports .partial").waitFor();
  assert.match(await page.locator(".completion").innerText(), /3 из 4/);
  await page.getByRole("button", { name: "Без решения", exact: true }).click();
  await page.locator('.source-row[data-row="7"]').filter({ hasText: "Исчерпан бюджет" }).waitFor();
  assert.equal(await page.locator(".source-row").count(), 1);
  // A missing session cookie must yield a real 401 and remove private data.
  await context.clearCookies();
  await page.locator(".back").click();
  await page.getByRole("alert").filter({ hasText: "Сессия истекла" }).waitFor();
  assert.equal(await page.locator(".history button, .source-row").count(), 0);
  assert.equal((await context.request.get(api)).status(), 401);
  assert.equal(starts, 1);
  assert.deepEqual(errors, []);
  await context.close();
  console.log("PASS", format, "upload, validation, deduplication, edit, recount, TXT, partial UI, 401");
}

(async () => {
  const browser = await chromium.launch(process.env.CHROME_PATH ?
    { executablePath: process.env.CHROME_PATH } : { channel: "chrome" });
  try {
    for (const format of ["csv", "xlsx"]) await check(browser, format);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });

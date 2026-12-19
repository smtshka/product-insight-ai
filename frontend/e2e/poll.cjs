// Local UX suite only. No real rate limit is consumed by the intercepted requests.
const assert = require("node:assert/strict");

const date = new Date("2026-12-19T10:00:00Z");
const requests = page => page.evaluate(() => window.pollRequests);
const alert = page => page.locator(".reports [role=alert]");
const history = page => page.getByRole("button", { name: "История", exact: true });

async function freeze(page) {
  await page.clock.install({ time: date });
  await page.clock.pauseAt(new Date(date.getTime() + 5000));
  // Count when fetch starts, even if a Playwright route callback hasn't run yet.
  await page.evaluate(() => {
    const fetch = window.fetch;
    window.pollRequests = [];
    window.fetch = (url, options) => {
      if (typeof url === "string" && url.startsWith("/api/v1/runs")) window.pollRequests.push(url);
      return fetch(url, options);
    };
  });
}

function limited(route, value) {
  const headers = { Date: date.toUTCString() };
  if (value !== undefined) headers["Retry-After"] = value;
  return route.fulfill({ status: 429, headers, json: { mode: "demo", error: { code: "public_limit" } } });
}

async function checkHistory(page, value, delay, leave) {
  await freeze(page);
  let count = 0;
  await page.route("**/api/v1/runs", route => ++count === 1 ?
    limited(route, value) : route.fulfill({ json: { mode: "demo", items: [] } }));
  await history(page).click();
  assert.match(await alert(page).innerText(), /Слишком много запросов.*автоматически/);
  if (leave) {
    await page.getByRole("button", { name: "Импорт отзывов", exact: true }).click();
    if (leave === "return") {
      await history(page).click();
      await alert(page).waitFor();
    }
  }
  await page.clock.fastForward(delay - 1);
  assert.equal((await requests(page)).length, 1);
  await page.clock.fastForward(1);
  if (leave === "cancel") {
    await page.clock.fastForward(5000);
    assert.equal((await requests(page)).length, 1);
    await history(page).click();
  }
  await page.locator(".reports .message").waitFor();
  assert.equal(await alert(page).count(), 0);
  await page.clock.fastForward(65000);
  assert.equal((await requests(page)).length, 2);
}

async function checkReport(page, parallel) {
  await freeze(page);
  const run = {
    run_id: "example", mode: "demo", status: "running", revision: 1, eligible_count: 1,
    created_at: date.toISOString(), period_from: "2026-01-01", period_to: "2026-01-31",
    groups: [], issues: [], needs_review_count: 0, excluded_counts: { invalid: 0, excluded_duplicate: 0 },
    coverage: { total_count: 0, total_pct: 0, machine_count: 0, machine_pct: 0, manual_count: 0, remaining_count: 1 },
  };
  let reads = 0;
  await page.route("**/api/v1/runs**", route => {
    const part = new URL(route.request().url()).pathname.split("/").pop();
    if (part === "runs") return route.fulfill({ json: { items: [run] } });
    if (part === "example") {
      reads++;
      if (reads === 2 && !parallel) return limited(route, "60");
      return route.fulfill({ json: reads === 1 ? run : { ...run, status: "failed", revision: 2 } });
    }
    if (reads === 2) return limited(route, part === "reviews" ? "5" : "15");
    return route.fulfill({ json: { items: [], revision: reads === 1 ? 1 : 2 } });
  });
  await history(page).click();
  await page.locator(".history button").click();
  const first = page.locator('[data-revision="1"]');
  await first.waitFor();
  await page.clock.fastForward(2000);
  assert.match(await alert(page).innerText(), /Слишком много запросов/);
  assert(await first.isVisible());
  await page.clock.fastForward(parallel ? 14999 : 59999);
  assert.equal((await requests(page)).length, parallel ? 6 : 4);
  await page.clock.fastForward(1);
  await page.locator('[data-revision="2"]').waitFor();
  assert.equal(await alert(page).count(), 0);
  await page.clock.fastForward(65000);
  assert.equal((await requests(page)).length, parallel ? 9 : 7);
}

module.exports = async function polling(browser, open) {
  for (const [header, delay, leave] of [
    ["60", 60000], [new Date(date.getTime() + 12000).toUTCString(), 12000],
    [undefined, 60000], ["1.5", 60000], ["0", 2000], ["10", 10000, "cancel"], ["10", 10000, "return"],
  ]) {
    const page = await open(browser);
    try { await checkHistory(page, header, delay, leave); }
    finally { await page.close(); }
  }
  for (const parallel of [false, true]) {
    const page = await open(browser);
    try { await checkReport(page, parallel); }
    finally { await page.close(); }
  }
  for (const status of [401, 404]) {
    const page = await open(browser);
    try {
      await freeze(page);
      await page.route("**/api/v1/runs", route => route.fulfill({ status, json: {} }));
      await history(page).click();
      assert.match(await alert(page).innerText(), status === 401 ? /Сессия истекла/ : /Запуск недоступен/);
      await page.clock.fastForward(65000);
      assert.equal((await requests(page)).length, 1);
    } finally { await page.close(); }
  }
  console.log("PASS HTTP 429: seconds, HTTP date, missing/invalid/zero, navigation, parallel responses and recovery");
};

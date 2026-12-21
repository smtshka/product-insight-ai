// Exercise a real mobile edit and download with the local demo only.
const assert = require("node:assert/strict");
const { url, preflight } = require("./target.cjs");

async function reachable(locator) {
  await locator.waitFor();
  assert(await locator.evaluate(el => {
    const rect = el.getBoundingClientRect();
    const center = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
    return rect.left >= 0 && rect.right <= innerWidth && el.contains(center);
  }), "Control obscured or off screen: " + locator);
}

async function mobile(browser, width) {
  const page = await browser.newPage({ viewport: { width, height: 844 }, isMobile: true,
    hasTouch: true, reducedMotion: "reduce", locale: "ru-RU" });
  page.setDefaultTimeout(12000);
  try {
    await preflight(page.context());
    await page.goto(url.href);
    const l = selector => page.locator(selector);
    await l(".sample:enabled").tap();
    await l(".preview-button:enabled").tap();
    await l(".confirm input").check();
    await l(".confirm .primary").tap();
    await l(".completed").waitFor();
    assert(await l(".breakdown").isHidden());
    assert.match(await l(".completion").innerText(), /9 из 9/);
    const toggle = l(".passport-toggle");
    await toggle.press("Enter");
    assert.equal(await toggle.getAttribute("aria-expanded"), "true");
    assert.match(await l(".breakdown").innerText(), /Автоматически\s*9 из 9/);
    await toggle.tap();
    assert(await l(".breakdown").isHidden());
    assert.equal(await l(".filters button:visible").count(), 4);
    await l(".groups button").filter({ hasText: "Непонятен статус перевода" }).tap();
    await l(".card-facts").waitFor();
    const opener = l(".open-card");
    await opener.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Карточка проблемы" });
    const button = name => dialog.getByRole("button", { name, exact: true });
    const body = dialog.locator(".edit-body");
    await body.waitFor();
    assert(await dialog.evaluate(el => el.contains(document.activeElement) &&
      getComputedStyle(document.body).overflow === "hidden" &&
      el.offsetHeight === innerHeight && el.scrollWidth <= el.clientWidth));
    const top = await page.evaluate(() => scrollY);
    await body.evaluate(el => el.scrollTop = el.scrollHeight);
    assert(await body.evaluate(el => el.scrollTop > 0));
    assert.equal(await page.evaluate(() => scrollY), top);
    await reachable(dialog.locator(".edit-head button"));
    await reachable(button("Подтвердить"));
    assert(await button("Подтвердить").isDisabled());
    await body.evaluate(el => el.scrollTop = 0);
    // Follow the native tab order to both fields before selecting any quotes.
    await dialog.locator(".edit-head button").focus();
    for (let i = 0; i < 10 && !await l("#hypothesis:focus").count(); i++) {
      await page.keyboard.press("Tab");
      assert(await dialog.evaluate(el => el.contains(document.activeElement)));
    }
    await l("#hypothesis:focus").waitFor();
    await reachable(l("#hypothesis"));
    await l("#hypothesis").fill("Возможно, статус сложно заметить после отправки.");
    await page.keyboard.press("Tab");
    await l("#question:focus").waitFor();
    await reachable(l("#question"));
    const question = "Где вы ищете статус после отправки?";
    await l("#question").fill(question);
    for (const box of await dialog.getByRole("checkbox").all()) await box.check();
    await reachable(button("Сохранить черновик"));
    // Hold the refreshed preview to check the intermediate state, even on a fast local API.
    let release;
    const paused = new Promise(resolve => { release = resolve; });
    await page.route("**/cards/*", async route => {
      if (route.request().method() === "GET") await paused;
      await route.continue();
    });
    await button("Сохранить черновик").press("Enter");
    try {
      await l(".desk [role=status]").filter({ hasText: "Данные изменились" }).waitFor();
      assert.equal(await page.evaluate(() => scrollY), top);
    } finally { release(); }
    await l(".desk .card-facts").waitFor();
    assert.equal(await page.evaluate(() => scrollY), top);
    await reachable(button("Подтвердить"));
    assert(await button("Подтвердить").evaluate(el => el === document.activeElement), "Lost focus after save");
    await button("Подтвердить").tap();
    await reachable(button("Скачать TXT"));
    assert(await button("Скачать TXT").evaluate(el => el === document.activeElement), "Lost focus after verification");
    await l(".desk .card-state").filter({ hasText: "Подтверждена" }).waitFor();
    await l(".desk .card-facts").waitFor();
    assert.equal(await page.evaluate(() => scrollY), top);
    const done = page.waitForEvent("download");
    await button("Скачать TXT").tap();
    const chunks = [];
    for await (const chunk of await (await done).createReadStream()) chunks.push(chunk);
    assert(Buffer.concat(chunks).toString("utf8").includes(question));
    await reachable(dialog.locator(".edit-footer").getByRole("button", { name: "Закрыть" }));
    await dialog.locator(".edit-footer").getByRole("button", { name: "Закрыть" }).tap();
    await dialog.waitFor({ state: "hidden" });
    assert(await opener.evaluate(el => el === document.activeElement));
    await reachable(opener);
  } finally { await page.close(); }
}

module.exports = async browser => {
  assert(["127.0.0.1", "localhost"].includes(url.hostname));
  for (const width of [320, 390]) await mobile(browser, width);
  console.log("PASS mobile passport, card scrolling, focus, editing, verification and TXT at 320 and 390");
};

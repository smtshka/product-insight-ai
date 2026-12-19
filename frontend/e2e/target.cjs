const assert = require("node:assert/strict");

const url = new URL(process.env.APP_URL || "http://127.0.0.1:8000/");
const local = ["127.0.0.1", "localhost"].includes(url.hostname);
assert(!url.username && !url.password && url.href === url.origin + "/", "Root URL required");
if (!local) {
  assert(url.protocol === "https:" && !url.port &&
    /^[a-z0-9-]+\.onrender\.com$/.test(url.hostname) &&
    process.env.PUBLIC_E2E_ORIGIN === url.origin, "Remote checks require an approved HTTPS origin");
}

async function preflight(context) {
  for (const [path, status] of [["live", "alive"], ["ready", "ready"]]) {
    const response = await context.request.get(new URL("/health/" + path, url).href,
      { maxRedirects: 0, timeout: 90000 });
    assert.equal(response.status(), 200);
    assert.deepEqual(await response.json(), { status, mode: "demo" });
  }
  const session = await context.request.get(new URL("/api/v1/session", url).href, { maxRedirects: 0 });
  assert.equal(session.status(), 200);
  assert.equal((await session.json()).mode, "demo");
  const cookie = (await context.cookies(url.href)).find(c => c.name === "insight_session");
  assert(cookie?.httpOnly && cookie.sameSite === "Lax" && cookie.path === "/");
  if (url.protocol === "https:") assert(cookie.secure);
}

module.exports = { url, preflight };

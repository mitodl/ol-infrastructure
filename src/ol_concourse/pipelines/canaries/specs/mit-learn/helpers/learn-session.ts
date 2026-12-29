import {
  type Browser,
  type BrowserContext,
  type Cookie,
  expect,
  type Page,
} from "@playwright/test"

/**
 * The shared Learn session this environment's gateways are configured with.
 *
 * Supplied by pipeline.py from bridge.lib.constants.LearnSession, the same
 * definition every stack sharing the session builds its APISIX config from, so
 * the canary compares the browser against the contract rather than against a
 * second copy of it. Required, like the target URL: there is no environment
 * these could be defaulted for.
 */
export function learnSession(): { cookieName: string; cookieDomain: string; apiUrl: string } {
  const cookieName = process.env.CANARY_LEARN_SESSION_COOKIE
  const cookieDomain = process.env.CANARY_LEARN_SESSION_DOMAIN
  const apiUrl = process.env.CANARY_LEARN_API_URL
  if (!cookieName || !cookieDomain || !apiUrl) {
    throw new Error(
      "CANARY_LEARN_SESSION_COOKIE, CANARY_LEARN_SESSION_DOMAIN and CANARY_LEARN_API_URL " +
        "are required. pipeline.py derives them from LearnSession; locally, run " +
        "`uv run python pipeline.py mit-learn` and copy them from the rendered task params.",
    )
  }
  return { cookieName, cookieDomain, apiUrl }
}

const REQUEST_TIMEOUT_MS = 15_000

/** Each group's current-user endpoint on the Learn API host. All answer 200 when anonymous. */
const learnUserRoutes = {
  learn: { group: "mit-learn", path: "/api/v0/users/me/" },
  mitxonline: { group: "MITx Online", path: "/mitxonline/api/v0/users/current_user/" },
  learnAi: { group: "learn-ai", path: "/ai/me/" },
} as const

/**
 * Ask a group who the user is, with the context's cookies.
 *
 * Uses Node's fetch, not `context.request`. Playwright records each of its own
 * requests as a step, and a failed one's step holds the request headers,
 * session cookie included, in the published HTML report even when the error is
 * caught.
 */
async function currentUser(
  context: BrowserContext,
  { group, path }: { group: string; path: string },
): Promise<Record<string, unknown>> {
  const url = `${learnSession().apiUrl}${path}`
  const cookies = await context.cookies(url)
  const response = await fetch(url, {
    headers: { cookie: cookies.map(({ name, value }) => `${name}=${value}`).join("; ") },
    signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  }).catch(() => null)
  expect(response?.status ?? "no response", `${group} answers ${path}`).toBe(200)
  return response!.json()
}

/**
 * Wait for the page to be at `url`, ignoring the query.
 *
 * For any step that passes through a login or logout, in place of
 * `toHaveURL()`. A redirect that stops early leaves the browser on a URL
 * holding an ID token or an authorization code, and `toHaveURL()` prints the
 * whole URL into the published results.
 */
export async function expectPageAt(page: Page, url: URL, timeout?: number): Promise<void> {
  const place = ({ origin, pathname }: URL) => `${origin}${pathname}`
  await expect
    .poll(() => place(new URL(page.url())), { message: "the browser ends on the page", timeout })
    .toBe(place(url))
}

/** Assert that no route group sharing the Learn session still sees a user. */
export async function expectNoLearnSession(context: BrowserContext): Promise<void> {
  for (const route of Object.values(learnUserRoutes)) {
    const user = await currentUser(context, route)
    // Not the value itself: it identifies the canary account, and the message
    // is published with the build.
    expect.soft(!user.global_id, `${route.group} sees no user after logout`).toBe(true)
  }
}

/** Wait for the user to be logged in again after {@link expireGatewaySession}. */
export async function expectLearnSessionRestored(context: BrowserContext): Promise<void> {
  // toPass() rather than expect.poll(), which gives up on the first failed
  // request instead of trying again.
  await expect(async () => {
    const user = await currentUser(context, learnUserRoutes.learn)
    expect(!!user.global_id, "the page logged the user in again").toBe(true)
  }).toPass({ timeout: 15_000, intervals: [1_000] })
}

/**
 * End the gateway session in this browser, leaving Keycloak's alone.
 *
 * Deletes the cookie rather than waiting out its 14 days. Every gateway cookie
 * on a Learn host goes, so a chunk of a split session is not left behind.
 */
export async function expireGatewaySession(context: BrowserContext): Promise<void> {
  const { cookieDomain } = learnSession()
  const gatewayCookies = (await context.cookies()).filter(
    (cookie) => cookie.name.includes("_apisix_session") && onLearnHost(cookie, cookieDomain),
  )
  expect(gatewayCookies.length, "there is a gateway session to expire").toBeGreaterThan(0)
  for (const { name, domain, path } of gatewayCookies) {
    await context.clearCookies({ name, domain, path })
  }
}

/**
 * Assert that every route group sharing the Learn session resolves the same
 * user from it, and that the browser then holds exactly the session cookie the
 * gateways are configured with.
 *
 * A stack whose cookie name or domain drifts from LearnSession fails silently
 * for users: its pass-through routes treat them as anonymous while the rest of
 * Learn shows them signed in. Both halves are checked because they catch
 * different drifts: the per-group check catches a reader looking for a name the
 * login never wrote, and the cookie check catches a login writing the wrong
 * name or Domain. The cookies are read last so that a group which quietly logs
 * the user in again under its own drifted settings has written its cookie by
 * then.
 */
export async function expectSharedLearnSession(context: BrowserContext): Promise<void> {
  const { cookieName, cookieDomain } = learnSession()

  // One user, seen the same way by each route group the Learn frontend calls
  // with this cookie. Each answers 200 when anonymous too, so the body is what
  // tells them apart. Soft, so the cookie diff below still prints: when
  // mit-learn's own login drifts, mit-learn reads its drifted cookie fine and a
  // healthy group is the one that looks anonymous, so only the diff says which
  // stack moved.
  // Each global_id is asserted present before it is compared, so two groups that
  // both answer anonymous cannot pass as "the same user" on undefined.
  const learn = await currentUser(context, learnUserRoutes.learn)
  expect.soft(learn.is_authenticated, "mit-learn sees the session").toBe(true)
  expect.soft(learn.global_id, "mit-learn has a global_id for the user").toBeTruthy()

  const mitxonline = await currentUser(context, learnUserRoutes.mitxonline)
  expect
    .soft(mitxonline.is_authenticated, "MITx Online's /mitxonline routes see the session")
    .toBe(true)
  expect.soft(mitxonline.global_id, "MITx Online has a global_id for the user").toBeTruthy()
  expect.soft(mitxonline.global_id, "MITx Online resolves the same user").toBe(learn.global_id)

  // Anonymous, learn-ai answers {"anonymous": true} and carries no global_id.
  const learnAi = await currentUser(context, learnUserRoutes.learnAi)
  expect.soft(learnAi.global_id, "learn-ai has a global_id for the user").toBeTruthy()
  expect
    .soft(learnAi.global_id, "learn-ai's /ai routes resolve the same user")
    .toBe(learn.global_id)

  expect(await gatewaySessionCookies(context, cookieDomain)).toEqual([
    `${cookieName}; Domain=${cookieDomain}`,
  ])
}

/**
 * The login route of each group sharing the Learn session, on the Learn API
 * host. Each is a reqauth route on that group's own openid-connect plugin, so
 * the cookie it writes is the one that group's stack is configured to write.
 */
export const learnLoginRoutes = [
  { group: "mit-learn", path: "/login" },
  { group: "MITx Online", path: "/mitxonline/login/" },
  { group: "learn-ai", path: "/ai/http/login/" },
] as const

/**
 * Assert that logging in through one group's login route writes exactly the
 * Learn session cookie.
 *
 * Reading the shared cookie and writing it are configured on the same plugin,
 * but a group can read mit-learn's cookie correctly and still write a host-only
 * one on its own login: that is the drift learn-ai's prefixed_oidc_config
 * exists to prevent (#5238), and the per-group reads in
 * expectSharedLearnSession pass straight through it. So each login is run in a
 * context holding only the IdP's cookies. Keycloak's SSO session completes the
 * redirect without a password, and the only gateway cookie present afterwards
 * is the one that group's login wrote.
 *
 * The cookie alone does not prove the login finished: the gateway writes it
 * before redirecting to Keycloak, to hold the OIDC state for the callback, so a
 * login that stops at a Keycloak sign-in screen or fails on the callback leaves
 * a cookie with the right name and Domain and no user in it. The shared
 * identity checks then run in the same context, so every group must resolve
 * the user from the session this login wrote.
 *
 * @param browser The worker's browser, to open a context without Learn cookies.
 * @param session The signed-in canary session; only its IdP cookies are kept.
 */
export async function expectLoginWritesLearnSession(
  browser: Browser,
  session: { cookies: Cookie[] },
  route: (typeof learnLoginRoutes)[number],
): Promise<void> {
  const { cookieName, cookieDomain, apiUrl } = learnSession()
  const idpCookies = session.cookies.filter((cookie) => !onLearnHost(cookie, cookieDomain))
  const context = await browser.newContext({ storageState: { cookies: idpCookies, origins: [] } })
  try {
    // The navigation follows the redirects through Keycloak and back to the
    // gateway callback, and "commit" is the first response that isn't one. Not
    // context.request, for the reason given on currentUser(). A failure shows up
    // as the missing cookie below.
    const page = await context.newPage()
    await page.goto(`${apiUrl}${route.path}`, { waitUntil: "commit" }).catch(() => null)
    // Without the query, which can hold an authorization code.
    const endedAt = page.url().split("?")[0]
    expect(
      await gatewaySessionCookies(context, cookieDomain),
      `${route.group}'s login at ${route.path} (ended at ${endedAt}) writes the Learn session cookie`,
    ).toEqual([`${cookieName}; Domain=${cookieDomain}`])
    await expectSharedLearnSession(context)
  } finally {
    await context.close()
  }
}

function onLearnHost(cookie: Cookie, cookieDomain: string): boolean {
  // A host-only cookie on api.<env>... is still a Learn host, which is why the
  // match is a suffix rather than equality.
  return `.${cookie.domain.replace(/^\./, "")}`.endsWith(cookieDomain)
}

/**
 * Every gateway session cookie the context holds for a Learn host, as
 * `<name>; Domain=<domain>`. Matched on the shared `_apisix_session` stem
 * rather than on the expected name, so a cookie written under a drifted name
 * shows up instead of being filtered out.
 */
async function gatewaySessionCookies(
  context: BrowserContext,
  cookieDomain: string,
): Promise<string[]> {
  const learnCookies = (await context.cookies())
    .filter((cookie) => cookie.name.includes("_apisix_session"))
    .filter((cookie) => onLearnHost(cookie, cookieDomain))
  // lua-resty-session splits a session over ~4KB into <name>, <name>2,
  // <name>3...; a chunk is part of the cookie it continues, not a second one.
  const held = new Set(learnCookies.map((cookie) => `${cookie.name}; Domain=${cookie.domain}`))
  return learnCookies
    .filter((cookie) => {
      const base = cookie.name.replace(/\d+$/, "")
      return base === cookie.name || !held.has(`${base}; Domain=${cookie.domain}`)
    })
    .map((cookie) => `${cookie.name}; Domain=${cookie.domain}`)
}

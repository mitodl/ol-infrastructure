import { expect, type Browser, type BrowserContext, type Cookie } from "@playwright/test"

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
  const { cookieName, cookieDomain, apiUrl } = learnSession()

  async function me(path: string, group: string): Promise<Record<string, unknown>> {
    const response = await context.request.get(`${apiUrl}${path}`)
    await expect(response, `${group} answers ${path}`).toBeOK()
    return response.json()
  }

  // One user, seen the same way by each route group the Learn frontend calls
  // with this cookie. Each answers 200 when anonymous too, so the body is what
  // tells them apart. Soft, so the cookie diff below still prints: when
  // mit-learn's own login drifts, mit-learn reads its drifted cookie fine and a
  // healthy group is the one that looks anonymous, so only the diff says which
  // stack moved.
  // Each global_id is asserted present before it is compared, so two groups that
  // both answer anonymous cannot pass as "the same user" on undefined.
  const learn = await me("/api/v0/users/me/", "mit-learn")
  expect.soft(learn.is_authenticated, "mit-learn sees the session").toBe(true)
  expect.soft(learn.global_id, "mit-learn has a global_id for the user").toBeTruthy()

  const mitxonline = await me("/mitxonline/api/v0/users/current_user/", "MITx Online")
  expect
    .soft(mitxonline.is_authenticated, "MITx Online's /mitxonline routes see the session")
    .toBe(true)
  expect.soft(mitxonline.global_id, "MITx Online has a global_id for the user").toBeTruthy()
  expect.soft(mitxonline.global_id, "MITx Online resolves the same user").toBe(learn.global_id)

  // Anonymous, learn-ai answers {"anonymous": true} and carries no global_id.
  const learnAi = await me("/ai/me/", "learn-ai")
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
    // context.request follows the redirects through Keycloak and back to the
    // gateway callback, and keeps each Set-Cookie in the context's jar.
    const response = await context.request.get(`${apiUrl}${route.path}`)
    expect(
      await gatewaySessionCookies(context, cookieDomain),
      `${route.group}'s login at ${route.path} (ended at ${response.url()}) writes the Learn session cookie`,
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

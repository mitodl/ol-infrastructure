import { expect, type BrowserContext } from "@playwright/test"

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
 * Assert that the signed-in context carries exactly the Learn session cookie
 * the gateways are configured to read, and that every route group sharing it
 * resolves the same user.
 *
 * A stack whose cookie name or domain drifts from LearnSession fails silently
 * for users: its pass-through routes treat them as anonymous while the rest of
 * Learn shows them signed in. Both halves are checked because they catch
 * different drifts: the cookie check catches the login route writing the wrong
 * name or Domain, and the per-group check catches a reader looking for a name
 * the login never wrote.
 */
export async function expectSharedLearnSession(context: BrowserContext): Promise<void> {
  const { cookieName, cookieDomain, apiUrl } = learnSession()

  // Every gateway session cookie the browser holds for a Learn host, by name
  // and Domain. Matched on the shared `_apisix_session` stem rather than on the
  // expected name, so a cookie written under a drifted name shows up here
  // instead of being filtered out. A host-only cookie on api.<env>... is still a
  // Learn host, which is why the match is a suffix rather than equality.
  const gatewaySessions = (await context.cookies())
    .filter((cookie) => cookie.name.includes("_apisix_session"))
    .filter((cookie) => `.${cookie.domain.replace(/^\./, "")}`.endsWith(cookieDomain))
    .map((cookie) => `${cookie.name}; Domain=${cookie.domain}`)
  expect(gatewaySessions).toEqual([`${cookieName}; Domain=${cookieDomain}`])

  // One user, seen the same way by each route group the Learn frontend calls
  // with this cookie. Each answers 200 when anonymous too, so the status says
  // nothing; the body does.
  const learn = await (await context.request.get(`${apiUrl}/api/v0/users/me/`)).json()
  expect(learn.is_authenticated, "mit-learn sees the session").toBe(true)
  expect(learn.global_id, "mit-learn has a global_id for the user").toBeTruthy()

  const mitxonline = await (
    await context.request.get(`${apiUrl}/mitxonline/api/v0/users/current_user/`)
  ).json()
  expect(mitxonline.is_authenticated, "MITx Online's /mitxonline routes see the session").toBe(true)
  expect(mitxonline.global_id, "MITx Online resolves the same user").toBe(learn.global_id)

  // Anonymous, learn-ai answers {"anonymous": true} and carries no global_id.
  const learnAi = await (await context.request.get(`${apiUrl}/ai/me/`)).json()
  expect(learnAi.global_id, "learn-ai's /ai routes resolve the same user").toBe(learn.global_id)
}

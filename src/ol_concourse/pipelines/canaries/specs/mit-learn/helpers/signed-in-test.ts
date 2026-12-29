import { test as base, type Browser, type BrowserContextOptions } from "@playwright/test"
import { signIn } from "./sign-in"

type StorageState = BrowserContextOptions["storageState"]

/**
 * Log in and return the session, held in memory.
 *
 * A context built straight off `browser` inherits nothing from the project's
 * `use`, so the config's required base URL has to be handed over explicitly or
 * every `page.goto("/")` in signIn() is an invalid URL. Read from the project
 * rather than the environment to keep playwright.config.ts the one place that
 * decides what a canary targets.
 */
async function establishSession(browser: Browser): Promise<StorageState> {
  const context = await browser.newContext({ baseURL: base.info().project.use.baseURL })
  // Deliberately not the fixture-provided page: a recording of the login screens
  // would embed the canary account's address, and recordings are published as
  // build artifacts. signIn() reports the cause in its message.
  const page = await context.newPage()
  await signIn(page)
  const session = await context.storageState()
  await context.close()
  return session
}

type SignedInWorkerFixtures = {
  /** Session established once per worker, reused by every test in it. */
  canarySession: StorageState
}

/**
 * `test` for journeys that need to be signed in.
 *
 * Import this instead of `@playwright/test` and the ordinary `page` fixture
 * arrives authenticated, so a second journey reuses the login rather than
 * re-implementing or re-running it. Journeys that should be anonymous — the
 * homepage canary — keep importing `@playwright/test` directly.
 *
 * The session is held in memory and never written to disk: a storageState file
 * carries live tokens, and this project's failure artifacts get published.
 */
export const test = base.extend<{}, SignedInWorkerFixtures>({
  canarySession: [
    async ({ browser }, use) => use(await establishSession(browser)),
    { scope: "worker" },
  ],

  storageState: ({ canarySession }, use) => use(canarySession),
})

/**
 * `test` for journeys that log out, which need a session of their own.
 *
 * Logging out ends the Keycloak session as well as the gateway's, so a journey
 * that did it with the worker's shared session would sign every later journey
 * in that worker out. Each test here costs one extra login.
 */
export const ownSessionTest = base.extend({
  storageState: async ({ browser }, use) => use(await establishSession(browser)),
})

export { expect } from "@playwright/test"

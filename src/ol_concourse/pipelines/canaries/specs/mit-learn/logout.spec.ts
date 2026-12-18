import type { Page } from "@playwright/test"
import {
  expectNoLearnSession,
  expectPageAt,
  expireGatewaySession,
  learnSession,
} from "./helpers/learn-session"
import { expect, ownSessionTest as test } from "./helpers/signed-in-test"

// Logging out has to end three sessions: Learn's, the gateway's that MITx
// Online and learn-ai share with it, and Keycloak's. Missing the last one is
// invisible on the page. The header says "Log In" again, but on a shared
// computer the next person to click it is signed in as the previous one without
// a password. So every journey here ends by clicking it.

// Logging out redirects through Keycloak with the ID token in the URL, and that
// token holds the canary account's address. Traces, screenshots and video are
// published as build artifacts, so none is kept. For the same reason, a URL here
// is only checked with expectPageAt(), never toHaveURL().
test.use({ trace: "off", screenshot: "off", video: "off" })

/** Learn's logout, with the page to return to. Absolute, because this is the API host. */
function logoutUrl(next: URL): string {
  return `${learnSession().apiUrl}/logout?${new URLSearchParams({ next: next.href })}`
}

/** Open Learn and return the URL of its search page, which anonymous users can see. */
async function openSignedIn(page: Page): Promise<URL> {
  await page.goto("/")
  await expect(page.getByRole("button", { name: "User Menu" })).toBeVisible()
  return new URL("/search", page.url())
}

async function expectSignedOutEverywhere(page: Page): Promise<void> {
  const learnOrigin = new URL(page.url()).origin
  const logIn = page.getByRole("link", { name: "Log In" })
  await expect(logIn).toBeVisible()
  await expectNoLearnSession(page.context())

  await logIn.click()
  await expect(
    page.getByLabel("Email", { exact: true }),
    "Log In asks for an email, so Keycloak's session is over too",
  ).toBeVisible()
  expect(new URL(page.url()).origin, "the email is asked for by Keycloak").not.toBe(learnOrigin)
}

test.describe("MIT Learn logout", () => {
  test("Log Out in the user menu ends the Learn and Keycloak sessions", async ({ page }) => {
    await openSignedIn(page)

    // Retried as a unit: a click that lands before React hydrates does nothing.
    const logOut = page.getByRole("menuitem", { name: "Log Out" })
    await expect(async () => {
      await page.getByRole("button", { name: "User Menu" }).click()
      await expect(logOut).toBeVisible({ timeout: 2_000 })
    }).toPass({ timeout: 30_000 })
    await logOut.click()

    // Nothing is clicked on the way, so a Keycloak confirmation page appearing
    // here, where the gateway session is live, fails the journey.
    await expectSignedOutEverywhere(page)
  })

  test("a logout link returns the user to the page it names", async ({ page }) => {
    const next = await openSignedIn(page)

    await page.goto(logoutUrl(next))

    await expectPageAt(page, next)
    await expectSignedOutEverywhere(page)
  })

  test("logging out after the gateway session expired still ends Keycloak's", async ({ page }) => {
    const next = await openSignedIn(page)
    await expireGatewaySession(page.context())

    await page.goto(logoutUrl(next))

    // With no gateway session there is no ID token to send, so Keycloak asks
    // before it logs the user out.
    await expect(
      page.getByRole("button", { name: /^log ?out$/i }),
      "Keycloak asks the user to confirm",
    ).toBeVisible()
    await page.getByRole("button", { name: /^log ?out$/i }).click()

    await expectPageAt(page, next)
    await expectSignedOutEverywhere(page)
  })
})

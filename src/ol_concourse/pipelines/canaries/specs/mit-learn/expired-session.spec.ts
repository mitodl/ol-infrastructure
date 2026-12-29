import { resourceCards } from "./helpers/cards"
import { SEARCH_RESOURCE_TYPES } from "./helpers/fixtures"
import {
  expectLearnSessionRestored,
  expectPageAt,
  expireGatewaySession,
} from "./helpers/learn-session"
import { expect, test } from "./helpers/signed-in-test"

// The gateway's session runs out while Keycloak's is still live. The user
// should be able to carry on from the page they are on: logging in again needs
// no password, so all they should notice is a reload.

// The login redirects carry authorization codes and every request a live
// session cookie, so no recording is published, and URLs are checked with
// expectPageAt(), never toHaveURL(). See shared-session.spec.ts.
test.use({ trace: "off", screenshot: "off", video: "off" })

test.describe("MIT Learn expired session", () => {
  test("a dashboard tab opened after the session expired logs the user in and opens", async ({
    page,
  }) => {
    await page.goto("/dashboard/profile")
    await expect(page.getByRole("heading", { name: "Profile", level: 1 })).toBeVisible()

    const settings = new URL("/dashboard/settings", page.url())

    await expireGatewaySession(page.context())
    // A client-side route change. Loading the URL instead would log the user in
    // before the page rendered, which worked before this did. Settings, because
    // its requests are refused without a session, where My Lists answers an
    // anonymous caller with an empty list, and because the dashboard's home is
    // also where a login that lost its way back would end. Only the click is
    // retried, and only until the route changes: another click after that could
    // cancel the redirect to log in.
    await expect(async () => {
      await page.getByRole("tab", { name: "Settings" }).click({ timeout: 2_000 })
      await expectPageAt(page, settings, 5_000)
    }).toPass({ timeout: 30_000 })

    // The session first: the page goes on showing the cached user, menu and
    // heading included, until a request is refused.
    await expectLearnSessionRestored(page.context())
    await expectPageAt(page, settings)
    await expect(page.getByRole("heading", { name: "Settings", level: 1 })).toBeVisible()
  })

  test("logging in from a search returns to it with every filter", async ({ page }) => {
    await page.goto("/")
    await expect(page.getByRole("button", { name: "User Menu" })).toBeVisible()
    await expireGatewaySession(page.context())

    // Two values for one parameter, because keeping only the last is the way
    // this has broken.
    const types = [...SEARCH_RESOURCE_TYPES]
    await page.goto(`/search?${types.map((type) => `resource_type=${type}`).join("&")}`)
    await expect(page.getByRole("link", { name: "Log In" })).toBeVisible()
    const learnOrigin = new URL(page.url()).origin
    const filters = () => new URL(page.url()).searchParams.getAll("resource_type")
    expect(filters(), "the anonymous search keeps both filters").toEqual(types)

    // Saving a resource is what offers an anonymous visitor the login that
    // comes back here; the header's goes to the dashboard.
    const save = resourceCards(page.getByRole("tabpanel"))
      .first()
      .getByRole("button", { name: /^Bookmark/ })
    const signUp = page.getByTestId("signup-popover").getByRole("link", { name: "Sign Up" })
    await expect(async () => {
      await save.click()
      await expect(signUp).toBeVisible({ timeout: 2_000 })
    }).toPass({ timeout: 30_000 })
    await signUp.click()

    await expect(page.getByRole("button", { name: "User Menu" })).toBeVisible()
    await expectPageAt(page, new URL("/search", learnOrigin))
    expect(filters(), "the search keeps both filters after login").toEqual(types)
  })
})

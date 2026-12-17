import { expect, test, type Page } from "@playwright/test"
import { randomUUID } from "node:crypto"
import { COURSE_READABLE_ID, LEARNER_EMAIL_DOMAIN } from "./helpers/fixtures"
import { waitForMessage } from "./helpers/mailpit"

// A new learner every run, never a reused account: the journey under test is
// the first visit, and an account that has already been through it skips
// onboarding, the compliance profile and the LMS's first login. Local-dev only;
// see ../README.md for why this cannot run against a deployed environment.

// `npm run canary` collects every spec under specs/, so this one opts in on
// CANARY_MAILPIT_URL and refuses any target outside the reserved .test TLD,
// which no deployed environment can have. Without both, a run aimed at a
// deployed property would submit its registration form before failing.
test.skip(
  !process.env.CANARY_MAILPIT_URL,
  "local-dev only: set CANARY_MAILPIT_URL to run it (see ../README.md)",
)
if (
  process.env.CANARY_MAILPIT_URL &&
  !new URL(process.env.CANARY_BASE_URL ?? "").hostname.endsWith(".test")
) {
  throw new Error(
    `CANARY_BASE_URL must be a local-dev .test host, got ${process.env.CANARY_BASE_URL}`,
  )
}

const REDIRECT_TIMEOUT = 30_000

// The verification link Keycloak mails. Matched on the action-token path rather
// than on the host, so the root domain stays the stack's business.
const VERIFY_LINK = /https?:\/\/\S+\/login-actions\/action-token\?\S+/

async function signUp(page: Page, email: string, password: string): Promise<void> {
  const emailScreen = page.url()
  await page.getByLabel("Email", { exact: true }).fill(email)
  await page.getByRole("button", { name: "Next", exact: true }).click()
  await page.waitForURL((url) => url.href !== emailScreen, { timeout: REDIRECT_TIMEOUT })

  // An address the realm has never seen is sent to self-service registration.
  // Assert it positively: landing anywhere else means the identity-first flow
  // has changed what it does with an unknown address, which is the finding.
  await expect(page).toHaveURL(/\/login-actions\/registration/)
  await expect(page.getByText("Join MIT Learn for free", { exact: true })).toBeVisible()

  const emailField = page.getByLabel("Email", { exact: true })
  if ((await emailField.inputValue()) === "") {
    await emailField.fill(email)
  }
  // With "Verify email" on, Keycloak leaves the password off this form and
  // asks for it after the address is verified (the UPDATE_PASSWORD required
  // action), so only the inbox owner picks it.
  await page.getByLabel("Full name", { exact: true }).fill("Canary Learner")
  const terms = page.getByRole("checkbox", { name: /accept/i })
  if (await terms.isVisible()) {
    await terms.check()
  }
  await page.getByRole("button", { name: "Sign Up", exact: true }).click()

  await expect(page.getByText(`A verification email has been sent to: ${email}`)).toBeVisible()
  const body = await waitForMessage(email, /Verify Your Email/i)
  // The theme's plain-text part HTML-escapes the query string. Left as
  // `&amp;`, Keycloak sees only `key` and drops client_id, tab_id and
  // client_data, so it cannot tie the link to the sign-up's login session:
  // it asks to confirm the address, then strands the learner on "Account
  // updated" instead of returning to Learn.
  const link = body.match(VERIFY_LINK)?.[0]?.replaceAll("&amp;", "&")
  expect(link, "the verification email carries no action-token link").toBeDefined()
  // Same tab, not a new one: mit-learn remembers the enroll click in this
  // context's localStorage, and that is what lets the enrollment resume.
  await page.goto(link as string)

  // The theme renders the page title as banner text, not a heading.
  await expect(page.getByText("Create a new password", { exact: true })).toBeVisible()
  await page.getByLabel(/^New Password/i).fill(password)
  await page.getByLabel(/^Confirm password/i).fill(password)
  await page.getByRole("button", { name: "Next", exact: true }).click()
}

async function completeOnboarding(page: Page): Promise<void> {
  // Every step is optional; a learner can page straight through. Clicking
  // "Next" until "Finish" appears keeps the journey indifferent to how many
  // steps the page has this week.
  const finish = page.getByRole("button", { name: "Finish", exact: true })
  const next = page.getByRole("button", { name: "Next", exact: true })
  await expect(async () => {
    if (!(await finish.isVisible())) {
      await next.click()
    }
    await expect(finish).toBeVisible({ timeout: 2_000 })
  }).toPass({ timeout: 30_000 })
  await finish.click()
}

async function completeComplianceProfile(page: Page): Promise<void> {
  // MITx Online refuses an enrollment without the export-compliance fields and
  // a year of birth, and a new learner has none of them. A country outside the
  // US and Canada needs no state or postal code.
  const dialog = page.getByRole("dialog", { name: "Just a Few More Details" })
  await expect(dialog).toBeVisible()
  await dialog.getByLabel("First Name").fill("Canary")
  await dialog.getByLabel("Last Name").fill("Learner")
  await dialog.getByRole("combobox", { name: "Country" }).click()
  await page.getByRole("option", { name: "France", exact: true }).click()
  await dialog.getByLabel("Address").first().fill("1 Rue de Rivoli")
  await dialog.getByLabel("City").fill("Paris")
  await dialog.getByRole("combobox", { name: /Year of Birth/i }).click()
  await page.getByRole("option", { name: "1990", exact: true }).click()
  await dialog.getByRole("button", { name: "Submit", exact: true }).click()
  await expect(dialog).toBeHidden()
}

test.describe("local-dev new learner", () => {
  // Five services and three logins: Learn, Keycloak (sign-up plus a mailed
  // verification), MITx Online's enrollment API, and the LMS's own OAuth
  // login through MITx Online. Generous because a laptop cluster serving dev
  // builds is slow, not because any single step is expected to be.
  test.setTimeout(240_000)

  test("signs up, enrolls in a free course run, and starts the course", async ({ page }) => {
    const email = `learner-${Date.now()}-${randomUUID().slice(0, 8)}@${LEARNER_EMAIL_DOMAIN}`
    const password = randomUUID()

    await page.goto(`/courses/${encodeURIComponent(COURSE_READABLE_ID)}`)
    const learnOrigin = new URL(page.url()).origin
    const courseHeading = page.getByRole("heading", { level: 1 })
    await expect(courseHeading).toBeVisible()
    // Read off the page rather than pinned, so a retitled seed course does not
    // turn into a red run about copy.
    const courseTitle = (await courseHeading.innerText()).trim()

    // The free track. Signed out, it sends the learner to sign up and comes
    // back to finish the enrollment, which is the path a first-time learner
    // actually takes.
    const startLearning = page.getByRole("button", { name: "Start Learning" }).first()
    await expect(async () => {
      await startLearning.click()
      await page.waitForURL((url) => url.origin !== learnOrigin, { timeout: 5_000 })
    }).toPass({ timeout: REDIRECT_TIMEOUT })

    await signUp(page, email, password)

    await page.waitForURL((url) => url.origin === learnOrigin, { timeout: REDIRECT_TIMEOUT })
    if (new URL(page.url()).pathname.startsWith("/onboarding")) {
      await completeOnboarding(page)
    }

    // Back on the course page, the enrollment resumes by itself.
    // The id may come back percent-encoded or not after the round trip
    // through Keycloak and onboarding, so compare the decoded path.
    await expect(page).toHaveURL((url) =>
      decodeURIComponent(url.pathname).startsWith(`/courses/${COURSE_READABLE_ID}`),
    )
    await completeComplianceProfile(page)

    // The dashboard drops its enrollment_status=success query once it has
    // shown the alert, so assert on the alert rather than the URL.
    await expect(page).toHaveURL(/\/dashboard/, { timeout: REDIRECT_TIMEOUT })
    await expect(
      page.getByRole("alert").filter({ hasText: `You've been enrolled in "${courseTitle}"` }),
    ).toBeVisible()
    // The card is titled from the LMS's run, which can differ from the course
    // page's title, and a new learner has exactly one enrollment.
    const continueCourse = page.getByRole("link", { name: /^Continue course: / })
    await expect(continueCourse).toBeVisible()

    // Into the LMS. Its first visit logs in through MITx Online's OAuth, so
    // arriving on courseware is proof all three sessions line up.
    await continueCourse.click()
    await page.waitForURL((url) => url.origin !== learnOrigin, { timeout: REDIRECT_TIMEOUT })
    const startCourse = page.getByRole("link", { name: /^(Start|Resume) Course$/i })
    // A first visit opens the course-home tour as a modal, a moment after the
    // page renders, and it blocks every click until dismissed. A locator
    // handler dismisses it whenever it shows up, however late.
    const tourPrompt = page.getByRole("dialog", { name: "New user course home prompt" })
    await page.addLocatorHandler(tourPrompt, async () => {
      await tourPrompt.getByRole("button", { name: "Skip for now" }).click()
    })
    await expect(startCourse).toBeVisible({ timeout: 60_000 })
    await startCourse.click()
    await expect(page).toHaveURL(/\/learn\/course\/[^/]+\/block-v1:/)
  })
})

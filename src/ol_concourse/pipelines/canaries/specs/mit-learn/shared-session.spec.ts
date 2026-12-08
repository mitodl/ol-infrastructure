import { expectSharedLearnSession } from "./helpers/learn-session"
import { test } from "./helpers/signed-in-test"

// mit-learn, learn-ai's /ai/*, MITx Online's /mitxonline/* and ol-analytics-api's
// Learn host read one APISIX session cookie, configured separately in each
// stack. When one drifts from the others the failure is silent: that app's
// routes show the user as logged out while the rest of Learn shows them logged
// in, and nothing returns an error. ol-analytics-api is not checked here: it has
// no endpoint that identifies the caller, only organization-scoped ones the
// canary account cannot read.
test.describe("MIT Learn shared session", () => {
  test("login writes the Learn session cookie and every route group reads it", async ({
    context,
  }) => {
    await expectSharedLearnSession(context)
  })
})

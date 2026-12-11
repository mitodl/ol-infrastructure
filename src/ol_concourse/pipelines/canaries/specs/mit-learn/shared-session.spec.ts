import {
  expectLoginWritesLearnSession,
  expectSharedLearnSession,
  learnLoginRoutes,
} from "./helpers/learn-session"
import { test } from "./helpers/signed-in-test"

// mit-learn, learn-ai's /ai/*, MITx Online's /mitxonline/* and ol-analytics-api's
// Learn host read one APISIX session cookie, configured separately in each
// stack. When one drifts from the others the failure is silent: that app's
// routes show the user as logged out while the rest of Learn shows them logged
// in, and nothing returns an error. ol-analytics-api is not checked here: it has
// no endpoint that identifies the caller, only organization-scoped ones the
// canary account cannot read, and its Learn host has no login route, only a
// pass-through catch-all.

// Every request here carries a live session cookie, and the users/me responses
// carry the canary account's address. Traces are published as build artifacts,
// so none is kept; each assertion names the group and the cookies it found
// instead. Playwright only takes a trace override per file, and it gives the
// file its own worker, so this file signs in once more per run than the rest.
// workers is 1, so the rejected-credential marker still stops that second
// sign-in from re-submitting a credential the first had rejected.
test.use({ trace: "off" })

test.describe("MIT Learn shared session", () => {
  test("login writes the Learn session cookie and every route group reads it", async ({
    context,
  }) => {
    await expectSharedLearnSession(context)
  })

  for (const route of learnLoginRoutes) {
    test(`${route.group}'s login route writes the Learn session cookie`, async ({
      browser,
      canarySession,
    }) => {
      if (typeof canarySession !== "object") {
        throw new Error("The signed-in fixture holds the session in memory, never as a file")
      }
      await expectLoginWritesLearnSession(browser, canarySession, route)
    })
  }
})

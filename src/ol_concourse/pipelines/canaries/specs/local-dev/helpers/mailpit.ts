import { expect, request, type APIRequestContext } from "@playwright/test"

/**
 * Local-dev's Mailpit, which captures every message the stack sends. Required
 * rather than derived from CANARY_BASE_URL for the same reason the base URL is:
 * a journey never guesses its target. Local-dev serves it at
 * `https://mail.<root domain>`.
 */
function mailpitUrl(): string {
  const url = process.env.CANARY_MAILPIT_URL
  if (!url) {
    throw new Error(
      "CANARY_MAILPIT_URL is required for the local-dev journeys (e.g. https://mail.mit.test). " +
        "See specs/local-dev/README.md.",
    )
  }
  return url
}

type MailpitSearch = { messages: { ID: string; Subject: string }[] }
type MailpitMessage = { Text: string }

/**
 * Wait for the newest message Mailpit holds for `address` whose subject matches
 * `subject`, and return its plain-text body.
 *
 * A search, not a list: the journey's address is unique to the run, so nothing
 * another run or another developer sent can satisfy it.
 */
export async function waitForMessage(address: string, subject: RegExp): Promise<string> {
  // Node's TLS, not the browser's, so the local-dev root CA reaches it through
  // NODE_EXTRA_CA_CERTS. See ../README.md.
  const mailpit: APIRequestContext = await request.newContext({ baseURL: mailpitUrl() })
  try {
    let id: string | undefined
    await expect
      .poll(
        async () => {
          const response = await mailpit.get("/api/v1/search", {
            params: { query: `to:"${address}"` },
          })
          expect(response.ok(), `Mailpit search answered ${response.status()}`).toBe(true)
          const { messages } = (await response.json()) as MailpitSearch
          id = messages.find((message) => subject.test(message.Subject))?.ID
          return id
        },
        { message: `no message to ${address} with a subject matching ${subject}`, timeout: 30_000 },
      )
      .toBeDefined()
    const message = await mailpit.get(`/api/v1/message/${id}`)
    expect(message.ok(), `Mailpit message ${id} answered ${message.status()}`).toBe(true)
    return ((await message.json()) as MailpitMessage).Text
  } finally {
    await mailpit.dispose()
  }
}

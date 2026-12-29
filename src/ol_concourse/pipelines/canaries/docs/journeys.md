# Canary journeys, step by step

What each canary does to each property, one screenshot per step, with what is asserted
at that point and why. You should not need to open a spec to follow it.

This page is for reading. The authority is the specs themselves, and the reasons behind
each rule are in [`../AGENTS.md`](../AGENTS.md) and the property's own
[`README.md`](../specs/mit-learn/README.md). When they disagree, the spec wins and this
page is stale. **A new or changed journey updates this page in the same PR** (see
[Keeping this page current](#keeping-this-page-current)).

Every screenshot was taken against RC on 2026-10-22, in Chromium at 1280×800, by
[`capture/mit-learn.capture.ts`](capture/mit-learn.capture.ts). Content on RC changes, so
the course names and counts in the pictures will not match a run today. The journeys do
not assert on them either.

- [mit-learn](#mit-learn): `canary-mit-learn`, against <https://rc.learn.mit.edu>
  - [Homepage](#homepage)
  - [HubSpot tracking](#hubspot-tracking)
  - [Channel browse and resource drawer](#channel-browse-and-resource-drawer)
  - [Search by URL](#search-by-url)
  - [Signed in: login, dashboard, header search](#signed-in-login-dashboard-header-search)
  - [Signed in: the shared Learn session](#signed-in-the-shared-learn-session)
  - [Signed in: logging out](#signed-in-logging-out)
  - [Signed in: carrying on after the session expires](#signed-in-carrying-on-after-the-session-expires)
- [What a failure looks like](#what-a-failure-looks-like)
- [Keeping this page current](#keeping-this-page-current)

---

## mit-learn

Pipeline `canary-mit-learn`, job `run-mit-learn-canary`, every 10 minutes, Chromium
only. Sixteen tests in eight spec files, running serially with one retry. The journeys are
ranked by the production traffic they stand in for; see the property
[README](../specs/mit-learn/README.md#journeys) for that ranking.

### Homepage

`specs/mit-learn/homepage.spec.ts`: anonymous.

![MIT Learn homepage on RC](images/mit-learn/homepage/01-homepage.jpg)

**1. `/` renders its `<main>` in a real browser.** That is the entire assertion. It says
nothing about the hero copy, the featured courses or the search box, because all of that
is CMS content. An assertion on it would turn red when an editor changes a word.
This journey catches a blank page, a crashed bundle or a 5xx. The other journeys cover
everything past that.

### HubSpot tracking

`specs/mit-learn/hubspot-tracking.spec.ts`: anonymous. It loads the same `/` as the
homepage journey, so there is no separate picture. The thing it asserts has nothing on
screen.

**1. Exactly one `<script>` from `https://js.hs-scripts.com/` is on the page.** The
tag is injected after hydration (`afterInteractive`), not in the server-rendered HTML,
so the count is auto-retried until it appears. A missing tag breaks nothing a visitor
or any other journey would notice, which is why it has a journey of its own.

### Channel browse and resource drawer

`specs/mit-learn/channel-and-drawer.spec.ts`: anonymous. Two tests against the channel
route `/c/[channelType]/[name]`, the most-rendered route in production. The channel is
`/c/unit/ocw`. It is a unit channel, not a curated topic channel, so it exists as long
as OCW publishes anything.

#### Test 1: the channel renders its indexed listing

![The MIT OpenCourseWare channel page](images/mit-learn/channel-and-drawer/01-channel-heading.jpg)

**1. The channel's `h1` reads "MIT OpenCourseWare".** The locator is `level: 1`, because
the same name also appears in a "Search within…" `h2` further down.

![The channel's indexed listing with facet tabs](images/mit-learn/channel-and-drawer/02-indexed-listing.jpg)

**2. The index-fed listing holds at least one card, and the `All (N)` tab has N ≥ 1.**
The assertion is scoped to the `tabpanel`, not the whole page. The page also carries a
hand-curated "Featured Courses" strip, and an unscoped check would find a card there and
pass straight through an empty search index. `All (0)` is what an emptied or
half-rebuilt index looks like, with every tab and filter still on screen. So the count
is asserted, not just the tab.

#### Test 2: a card opens the drawer, and the same link works as a cold load

![Resource drawer opened by clicking a card](images/mit-learn/channel-and-drawer/03-drawer-client-side.jpg)

**3. Clicking the first card opens the drawer.** The URL gains `?resource=<id>`, and a
dialog opens whose level-2 title is the card's own title. The journey reads that title
off the card rather than pinning a resource, so it has no content of its own to go
stale. The click is retried as a unit with `toPass`: a click that lands before React
hydrates is silently swallowed.

The heading level matters. Below the fold the drawer loads "Similar Learning
Resources" and per-topic carousels, and their cards are level-4 headings that often
carry another edition of the same course under the same name. From 2026-10-13 the
first card on `/c/unit/ocw` was "Mathematics for Computer Science", whose drawer
shows that title six times once the carousels load. An unscoped heading locator then
failed strict mode whenever the carousels won the race. Between 2026-10-13 and
2026-10-22 that was 564 of 1,323 scheduled runs, plus 43 that only passed on the retry.

![The same drawer URL loaded cold](images/mit-learn/channel-and-drawer/04-drawer-cold-load.jpg)

**4. The identical URL, loaded as a fresh navigation, renders the same resource.** This
is not a repeat of step 3. Step 3 was client-side routing. Here the server fetches the
resource while rendering, which is the path a shared or indexed drawer link takes. Two
assertions, split on purpose:

- the **document title** names the resource (server-rendered), and
- the dialog's **level-2 heading** names it (client-rendered).

When the server-side fetch fails, Next answers **HTTP 200** with a `Not Found` title and
the channel still on screen. Nothing on the page looks broken. Which of the two
assertions failed tells triage which half broke.

### Search by URL

`specs/mit-learn/search-direct-url.spec.ts`: anonymous. Production traffic reaches
`/search` mostly as a URL that already carries its parameters (shared links, bookmarks,
search engines), not by typing.

![Filtered search results for "mathematics"](images/mit-learn/search-direct-url/01-filtered-results.jpg)

**1. `/search?q=mathematics&resource_type=course` returns filtered results.** In order:

- The URL still carries both `q` and `resource_type` after any redirect. A redirect that
  drops them renders an unfiltered page that looks healthy.
- A "Search Results" heading renders (visually hidden, which is why it is not in the
  picture).
- `Courses (N)` has N ≥ 1.
- `Programs (0)` and `Learning Materials (0)`. This is what proves the facet was
  *applied*. A backend that ignored it would leave those tabs populated.
- A card in the listing has the type label `Course`.

`mathematics` lives in `specs/mit-learn/helpers/fixtures.ts`, shared with the signed-in
search below. The whole catalogue losing every mathematics course is not a realistic
content change. An empty index is, so a failure here is worth paging on.

### Signed in: login, dashboard, header search

`specs/mit-learn/login-and-search.spec.ts`: signed in, as the dedicated RC canary
account. Login happens **once per worker**, in `helpers/signed-in-test.ts`, and both
tests reuse the session. In the pipeline, the login screens are deliberately **not**
traced or screenshotted, because they would carry the account's address into published
artifacts. The pictures below come from the capture script, with the address and
password masked.

![Homepage with the Log In link](images/mit-learn/login-and-search/01-homepage-log-in-link.jpg)

**1. Login starts at `/`, not at a deep link.** `main` renders, then the journey clicks
**Log In**. A homepage that no longer offers a way in is a user-facing outage, and
jumping straight to the IdP would miss it.

![Keycloak email screen, address masked](images/mit-learn/login-and-search/02-keycloak-email.jpg)

**2. Keycloak email screen** (`sso-qa.ol.mit.edu`, realm `olapps`). The realm is
identity-first: the email goes in alone, then **Next**.

![Keycloak password screen, address and password masked](images/mit-learn/login-and-search/03-keycloak-password.jpg)

**3. The password screen is asserted positively before anything is typed.** It greets
the account by its Keycloak display name. The journey
checks the URL is on the same IdP origin and ends `/login-actions/authenticate`.
An unknown account is not refused. It is redirected: to Touchstone for an `@mit.edu`
address, or to the captcha'd signup form for anything else. Typing the canary password
into either of those would be much worse than failing. If Keycloak *does* reject the
password, `sign-in.ts` writes a marker file and refuses to submit it again. The realm
permanently locks the account after 20 failures.

![The signed-in dashboard](images/mit-learn/login-and-search/04-dashboard.jpg)

**4. `/dashboard` shows "Your MIT Learning Journey", a User Menu button, and no Log In
link.** Anonymous, this URL redirects to Keycloak, so arriving at the dashboard's own
heading proves a session, not just a completed redirect.

![Header search results, signed in](images/mit-learn/login-and-search/05-header-search-results.jpg)

**5. Typing `mathematics` into the homepage search box lands on `/search?q=mathematics`,
with a "Search Results" heading, a result card, and `Courses (N)` with N ≥ 1.** The
fill-and-Enter is retried as a unit. The box is in the server-rendered markup before
React is listening, so an early keystroke is dropped. WebKit exposed this race; Chromium
only wins it by being fast.

None of that is checked until this query's results have arrived. The listing keeps
showing the previous results, dimmed, while a query fetches. One signed-in capture on
RC caught the unfiltered catalogue ("All (45067)") still on screen after the URL had
changed, and every assertion here would have passed against it. So the journey first
waits for the visually hidden live region to announce "N results". That region is
empty until the fetch settles. The "AI Overview" panel above the results loads on its
own and is not asserted on.

![The Courses tab selected](images/mit-learn/login-and-search/06-courses-tab.jpg)

**6. On the Courses tab, a `Course` card whose title contains "mathematics" is
visible.** This checks relevance, not a count, because any specific number goes stale
at the next content sync.
The tab click refetches, so the journey waits for the URL to carry
`resource_type_group=course` and for the live region to announce the Courses tab's own
count. A leftover announcement from the All tab cannot satisfy that.

### Signed in: the shared Learn session

`specs/mit-learn/shared-session.spec.ts`: signed in, reusing the worker's login from
`helpers/signed-in-test.ts`. Nothing it asserts is on screen, so there are no pictures,
and it keeps no trace on failure either: every request carries a live session cookie.
The trace override gives the file its own worker, so it signs in once more than it would
otherwise. With the two specs below, a run signs in six times.

mit-learn, learn-ai's `/ai/*`, MITx Online's `/mitxonline/*` and ol-analytics-api's Learn
host all read one APISIX session cookie, but each stack configures its gateway
separately. A stack that drifts fails silently: its routes treat the user as anonymous
while the rest of Learn shows them signed in. The expected values are not written in
the spec. `pipeline.py` renders them from `bridge.lib.constants.LearnSession`, the
definition the stacks build their gateway config from, into
`CANARY_LEARN_SESSION_COOKIE`, `CANARY_LEARN_SESSION_DOMAIN` and `CANARY_LEARN_API_URL`.

**1. mit-learn, MITx Online and learn-ai each resolve the same user.** Each `me`
endpoint answers 200 when anonymous too, so the check is on the body:
`is_authenticated` from mit-learn and MITx Online, and the same, present `global_id`
from all three. ol-analytics-api is not checked, because it has no endpoint that
identifies the caller and no login route on the Learn host.

**2. The browser then holds exactly one gateway session cookie for the Learn hosts,
with the expected name and Domain.** Every `*_apisix_session*` cookie on a Learn host
is listed, so a cookie written under a drifted name or a host-only Domain shows up as
a diff instead of being filtered out. On RC that is `mitlearn_apisix_session_qa` on
`.rc.learn.mit.edu`. Chunks of an oversized session (`<name>2`, `<name>3`) count as the
cookie they continue. This step runs after step 1, so a cookie written by a route group
that logs the user in again under its own drifted settings is already in the list.

**3. Each group's own login route writes that same cookie.** Steps 1 and 2 only see the
cookie mit-learn's login wrote, and a group can read it correctly while its own login
writes a host-only cookie that shadows it (learn-ai did, fixed in
[#5238](https://github.com/mitodl/ol-infrastructure/pull/5238)). One test per group
opens a context holding only the Keycloak cookies, requests that group's login route
(`/login`, `/mitxonline/login/`, `/ai/http/login/` on the Learn API host), and lets
Keycloak's SSO session complete the redirect without a password. The gateway cookies
left afterwards are the ones that group's callback wrote, and they must be exactly the
expected one. The gateway writes that cookie before redirecting to Keycloak, to hold the
OIDC state, so a login that stopped at a sign-in screen would pass on the cookie alone.
Steps 1 and 2 then run again in the same context, so all three groups must resolve the
user from the session that login wrote.

### Signed in: logging out

`specs/mit-learn/logout.spec.ts`: signed in, with a login per test, because logging out
ends the Keycloak session the other journeys in a worker share. Keycloak's logout URL
carries the ID token, which holds the account's address, so the file keeps no trace,
screenshot or video, and there are no pictures here.

Three ways out, one test each:

**1. Log Out in the user menu.** The gateway still has a session, so Keycloak must not ask
for a confirmation. The journey never clicks one, so a page asking for it fails the test.

**2. A logout link with `next`.** `/logout?next=<Learn>/search` on the API host lands on
`/search`. The link has to be absolute: a relative one resolves to the API host.

**3. The same link after the gateway session has expired.** The journey deletes the
gateway's cookies and keeps Keycloak's, to stand in for a gateway session that ran out
first. With no ID token to send, Keycloak asks the user to confirm. The journey clicks Logout and
lands on `/search`.

All three then make the same checks. The header offers **Log In**. mit-learn, MITx Online
and learn-ai each see no user. Clicking **Log In** reaches Keycloak's email screen. That
last click is the reason for the spec: if Keycloak's session survived, the page looks
logged out, and the click signs the next person in as the previous one.

### Signed in: carrying on after the session expires

`specs/mit-learn/expired-session.spec.ts`: signed in, reusing a worker's login. As above,
the gateway's cookies are deleted and Keycloak's kept, so logging in again needs no
password. The redirects carry live codes and cookies, so there are no recordings or
pictures.

**1. Opening a dashboard tab.** From `/dashboard/profile`, clicking **Settings** is a
client-side route change, so the first sign of the expired session is an API call being
refused. The user must be logged in again and end on Settings, not on an error page or the
dashboard's home. The session itself is checked, because the header goes on showing the
cached user. The tab is Settings because its requests are refused without a session. My
Lists answers an anonymous caller with an empty list.

**2. Logging in from a search.** An anonymous visitor who bookmarks a result is offered a
login that returns to the same search. The search carries `resource_type` twice, and both
values must still be there afterwards.

---

## What a failure looks like

A red `canary-mit-learn` build uploads its traces, screenshots, video and HTML report to

```
s3://ol-eng-artifacts/canary-results/canary-mit-learn/run-mit-learn-canary/<YYYYMMDDTHHMMSSZ>/
```

There is no build number in the path, because task containers get no `BUILD_*`
variables. Match the directory to the build by its start time. Each failed attempt gets
its own directory under `artifacts/`, and the retry's ends `-retry1`.

This one is from 2026-09-20T18:48Z (`…/20260920T184838Z/artifacts/mit-learn-login-and-search-…-chromium/test-failed-1.png`):

![A failed dashboard assertion: header and footer, empty main](images/mit-learn/failure/dashboard-heading-missing.png)

Step 4 above, failing. The session was valid and the header and footer rendered, but
`main` is empty, so "Your MIT Learning Journey" never appeared within the 15s expect
timeout. It failed identically on the retry, so the build went red. The same directory
holds `error-context.md`, which has the failing locator and an accessibility snapshot of
the page. There is also `trace.zip`: open it at <https://trace.playwright.dev/> for the
network log and a DOM snapshot at every step, which is usually the fastest route to a
cause.

A journey that fails once and passes on its retry leaves a **green** build and uploads
nothing here. Its only record is `stats.flaky` in the per-run `results.json` under
`s3://ol-eng-artifacts/canary-runs/`. See
[`../AGENTS.md`](../AGENTS.md#the-per-run-record-and-why-a-flake-needs-one).

---

## Keeping this page current

When you add or change a journey:

1. Mirror the change in `capture/<property>.capture.ts`. It follows the specs step for
   step and repeats every assertion, so a broken page fails the capture rather than
   being committed as a picture. Keep it that way: an assertion that is in the spec and
   not in the capture is a picture nobody checked. The login is not mirrored. The
   capture calls `sign-in.ts`'s own `signIn()` and passes a hook that screenshots each
   Keycloak screen.
2. Regenerate the images, one property at a time. Name the property's capture file,
   because the config takes a single `CANARY_BASE_URL`, and running every property's
   capture against one host would point each property at the wrong target:

   ```bash
   cd src/ol_concourse/pipelines/canaries
   CANARY_BASE_URL=https://rc.learn.mit.edu \
     npx playwright test -c docs/capture/playwright.capture.config.ts docs/capture/mit-learn.capture.ts
   ```

   The signed-in test needs `CANARY_USER_EMAIL` and `CANARY_USER_PASSWORD`, supplied the
   same way as for a local run (see the `run-canary-locally` skill). It is a real login
   against the same account the pipeline uses, so treat it like one. The capture config
   has `retries: 0`, and `signIn()` keeps its rejected-credential guard.
   The signed-in capture also runs the shared-session check, so it needs the three
   `CANARY_LEARN_*` values as well; copy them from the task params in the
   `definition.json` that `uv run python pipeline.py mit-learn` renders.
   Add `--grep-invert "signed in"` if you only changed an anonymous journey.
3. **Look at every signed-in image before committing it.** `signIn()` masks the email
   and password fields, and the address wherever the password screen shows it as text.
   Frames after login have no masks, because today those pages show no address. A
   future page that starts showing one is caught only by looking. Never commit a frame
   whose visible URL carries a token.
4. Update the section here.

A new property gets a new `## <property>` section and its own
`capture/<property>.capture.ts`, written to `images/<property>/<journey>/`, and is
regenerated by naming that file with its own `CANARY_BASE_URL`. Nothing above changes. Frames are viewport-only JPEG, around 60KB each. Keep them that way, since
they are binaries in git.

The capture script is not a canary and the pipeline never runs it. Its config lives
here, and the scheduled job runs `playwright test specs/<property>` against the root
config. That separation is deliberate. A canary that saved a full screenshot set on
every green run, 144 times a day, would be a different cost and a different artifact
story.

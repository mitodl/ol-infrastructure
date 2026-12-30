# local-dev journeys

**Target:** the k3d + Tilt stack in [`local-dev/`](../../../../../../local-dev/README.md), e.g.
<https://learn.mit.test>. Never a deployed environment: the spec skips itself
unless `CANARY_MAILPIT_URL` is set, so a plain `npm run canary` never runs it,
and it refuses a `CANARY_BASE_URL` outside the reserved `.test` TLD.
**Owner:** MIT Open Learning infrastructure / devops

These are not canaries. Nothing schedules them: `pipeline.py` has no `CanaryParams`
for `local-dev` and `meta.py` does not list it, so `canary-meta` never deploys a
pipeline for this directory. They live here because this is the repository's only
Playwright project (see `../../AGENTS.md`), and they share its config, its version
pin and its rules on locators and assertions.

What they are for is the journeys a deployed canary cannot take, because each run
writes state a production realm should never see:

| Spec | Journey | Why only local-dev |
|---|---|---|
| `signup-enroll-start.spec.ts` | A new learner signs up from a course page, verifies their email, finishes onboarding and the compliance profile, enrolls in the free track, and starts the course in the LMS | Creates a Keycloak user every run. Deployed `olapps` puts reCAPTCHA v2 on registration (`substructure/keycloak/olapps.py`), and each enrollment and unenrollment sends a real email from MITx Online. Local-dev's realm has no captcha and Mailpit catches every message. |

## Running

The stack needs `mit-learn`, `mitxonline` and `openedx` enabled, and the two seeds
below run once. Until
[mitodl/mitxonline#4426](https://github.com/mitodl/mitxonline/pull/4426) merges,
the sibling `mitxonline` checkout has to include it, or the seed doesn't create
the course the journey opens. Email verification has to be on, which is the
default; a stack with the `verify_email` config set to `false` in
`local-dev/infra/apps_infra` skips the verification step the journey waits for.
The journey expects deployed `olapps`' order of email verification first, then
"Create a new password". Local-dev gets that order from the required-action
priorities in `substructure/keycloak/required_actions.py`; a realm created
before they were set asks for the password first until
`local-dev/infra/apps_infra` is applied again.

```bash
tilt args -- --enabled_apps mit-learn,mitxonline,openedx
tilt trigger seed-mitxonline-instance
tilt trigger edxapp-demo-course
```

The LMS also needs an OAuth2 application for MITx Online's
`OPENEDX_API_CLIENT_ID`. MITx Online creates each learner's LMS account through
it on their first enrollment, so without it the enrollment fails with
`OpenEdxUserMissingError` (the LMS answers 400 on `/oauth2/authorize`) and
Learn shows "There was a problem processing your enrollment".
`edxapp-provision` registers it from `MITXONLINE_OAUTH_REDIRECT_URIS` in
`local-dev/apps/openedx/configmaps/lms-config.yaml`, given a sibling `lehrer`
checkout that includes
[mitodl/lehrer#516](https://github.com/mitodl/lehrer/pull/516). On a stack that
already ran provisioning, run `tilt trigger edxapp-provision` once. With an
older lehrer, create it by hand instead:

```bash
kubectl --context local-dev -n openedx exec deploy/lms -- python manage.py lms shell -c "
from django.contrib.auth import get_user_model
from oauth2_provider.models import get_application_model
get_application_model().objects.update_or_create(
    client_id='local-dev-openedx-client-id',
    defaults=dict(name='mitxonline-api', user=get_user_model().objects.get(username='edx'),
        client_secret='local-dev-openedx-client-secret',  # pragma: allowlist secret
        client_type='confidential', authorization_grant_type='authorization-code',
        redirect_uris='https://mitxonline.mit.test/_/auth/complete', skip_authorization=True))
"
```

The client id and secret are the local-dev stubs in
`local-dev/apps/mitxonline/secrets.yaml`.

`seed-mitxonline-instance` skips a course that already exists, so it never
repairs one. If the course page says no sessions are open for enrollment, the
run was created by an older seed without enrollment dates; start from an empty
`mitxonline` database, or give the `DemoCourse` run current start and
enrollment dates.

Then, from `src/ol_concourse/pipelines/canaries`:

```bash
NODE_EXTRA_CA_CERTS="$HOME/.local/share/ol-local-dev/ca/rootCA.pem" \
CANARY_BASE_URL=https://learn.mit.test \
CANARY_MAILPIT_URL=https://mail.mit.test \
  npx playwright test specs/local-dev
```

`NODE_EXTRA_CA_CERTS` is for the Mailpit API call, which goes through Node's TLS
rather than the browser's. The browser already trusts local-dev's root CA,
because `setup.sh` installed it in the NSS store with `mkcert -install`.

There are no credentials. Every run makes its own learner at a `.test` address,
with a random password it never needs again.

## Content dependencies

| Journey | Requires | Created by |
|---|---|---|
| `signup-enroll-start.spec.ts` | `course-v1:OpenedX+DemoX` in MITx Online, with an open run that has a free (audit) track | `seed-mitxonline-instance` (MITx Online's `seed_local_instance`) |
| `signup-enroll-start.spec.ts` | Courseware in the LMS under the same run id, `course-v1:OpenedX+DemoX+DemoCourse` | `edxapp-demo-course` (lehrer's `demo_course` step) |
| `signup-enroll-start.spec.ts` | At least one organization in the `olapps` realm, without which Keycloak's organization-aware browser flow skips the email-first screen the spec starts on | The placeholder `org.test` organization in `create_olapps_dev_realm` (`local-dev/infra/modules/keycloak.py`) |

All of these are seeded from code, so a missing one is a seed that wasn't run or has
changed. It is never live content drifting. The course title is read off the
course page, not pinned.

### The two seeds have to name the same run

lehrer imports openedx-demo-course, whose `course.xml` is
`org="OpenedX" course="DemoX" url_name="DemoCourse"` on `release/teak`,
`release/ulmo`, `release/verawood` and `master`. MITx Online seeded the old
devstack id, `course-v1:edX+DemoX+Demo_Course`, so its courseware URL pointed at a
course the LMS doesn't have. That was the class of cross-service break this journey
exists to catch.
[mitodl/mitxonline#4426](https://github.com/mitodl/mitxonline/pull/4426) changes
MITx Online's seed to the OpenedX id. On a stack seeded without that change, the journey can't find `course-v1:OpenedX+DemoX` until
`seed-mitxonline-instance` runs again with it. The re-run adds it beside the old course
rather than replacing it, so DEDP then lists both as required courses.

import asyncio
import json
import os
import time
from collections import defaultdict, deque
from urllib.parse import urlparse

import jwt
from jupyterhub.utils import get_accepted_mimetype
from kubespawner import KubeSpawner
from tmpauthenticator import TmpAuthenticateHandler, TmpAuthenticator
from tornado import web

ALLOW_IMAGE_OVERRIDE = os.environ["ALLOW_IMAGE_OVERRIDE"] == "true"

# Every /hub/tmplogin mints a user and a pod. The gateway only lets in olapps
# accounts, which anyone can register, so cap the users each account can mint.
# The hub runs one replica, so an in-process count covers every request.
TMPLOGIN_LIMIT = 20
ONE_HOUR_SECONDS = 3600
TMPLOGIN_WINDOW_SECONDS = ONE_HOUR_SECONDS
tmplogins_by_account: defaultdict[str, deque[float]] = defaultdict(deque)

GPU_NODE_AFFINITY_LIST = [
    {
        "matchExpressions": [
            {
                "key": "ol.mit.edu/gpu_node",
                "operator": "In",
                "values": ["true"],
            }
        ]
    }
]

KNOWN_COURSES = [
    "clustering_and_descriptive_ai",
    "deep_learning_foundations_and_applications",
    "supervised_learning_fundamentals",
    "introduction_to_data_analytics_and_machine_learning",
    "base_authoring_image",
    *[f"mitxt-6.3710.{module_num}x" for module_num in range(3, 6)],
    *[f"mitxt-6.7960.{module_num}x" for module_num in range(1, 6)],
]
# We have notebooks in UAI courses 6-13, excluding 10
KNOWN_COURSES.extend(
    [
        f"uai_source-uai.{i}"
        for i in [
            "intro",
            0,
            "0a",
            1,
            2,
            3,
            4,
            5,
            6,
            7,
            8,
            9,
            11,
            12,
            13,
            15,
            "st1",
            "mltl1",
            "pm1",
            "se1",
            "haim1",
            "edm1",
            "scm1",
            "scm2",
            "cls1",
        ]
    ]
)
# All courses which use the CUDA pytorch or tensorflow base image are below
GPU_ENABLED_COURSES = {
    "deep_learning_foundations_and_applications",
    "uai_source-uai.1",
    "uai_source-uai.2",
    "uai_source-uai.3",
    "uai_source-uai.4",
    "uai_source-uai.5",
    "uai_source-uai.8",
    "uai_source-uai.9",
    "uai_source-uai.11",
    "uai_source-uai.12",
    "uai_source-uai.13",
    "uai_source-uai.st1",
    "uai_source-uai.mltl1",
    "uai_source-uai.se1",
    "uai_source-uai.haim1",
    "uai_source-uai.15",
}


class QueryStringKubeSpawner(KubeSpawner):
    def start(self):
        image_base = (
            "610119931565.dkr.ecr.us-east-1.amazonaws.com/ol-course-notebooks:{}"
        )
        self.image = (
            "610119931565.dkr.ecr.us-east-1.amazonaws.com/"
            "ol-course-notebooks:base_authoring_image"
        )
        if self.handler:
            course = (
                self.handler.get_query_argument("course", "").lower()
                or self.user_options.get("course", "").lower()
            )
            # Notebook is case sensitive, and special characters
            # with query string meaning must be URL encoded i.e.
            # notebook=Assignment_2_Prediction_with_LogReg_%26_CART_%26_XGBoost.ipynb
            notebook = self.handler.get_query_argument("notebook", "")
            # tag references anything in the ECR registry, and needs_gpu puts
            # the pod on a GPU node, so the Production learner hub ignores both.
            tag = ""
            needs_gpu = False
            if ALLOW_IMAGE_OVERRIDE:
                tag = self.handler.get_query_argument("tag", "").lower()
                needs_gpu = self.handler.get_query_argument("needs_gpu", default=False)
            if course in KNOWN_COURSES or tag:
                self.image = (
                    image_base.format(tag) if tag else image_base.format(course)
                )

                if needs_gpu or course in GPU_ENABLED_COURSES:
                    # This course requires a GPU, so we are adding a node affinity
                    # rule to schedule the pod on a node with a GPU.
                    self.node_affinity_required = GPU_NODE_AFFINITY_LIST
                    self.extra_resource_limits = {"nvidia.com/gpu": "1"}
                    self.extra_resource_guarantees = {"nvidia.com/gpu": "1"}

                # If we don't have a notebook, don't muck with default_url
                # This falls back to the tree view in Jupyterhub if not specified
                if notebook and notebook.endswith(".ipynb"):
                    self.default_url = f"/notebooks/{notebook}"
        return super().start()

    # It's safe to put this in as TmpAuthenticator doesn't render a login form
    # As a result, this only affects login on authoring subdomains
    def _options_form_default(self):
        return """
        <div class="form-group">
            <label for="course">Course Image Label</label>
            <input name="course" class="form-control"
                placeholder="e.g. uai_source-uai.st1"></input>
        </div>
        """

    def options_from_form(self, formdata):
        options = {}
        course = formdata.get("course", [""])[0].strip()
        options["course"] = course
        return options


class OrphanAwareTmpLoginHandler(TmpAuthenticateHandler):
    """Don't mint a tmp user for a request that the new user could never open.

    Once the culler deletes a user, an open JupyterLab tab keeps polling
    /user/<old>/api/...  The hub bounces it via /hub/login to /hub/tmplogin,
    which would mint a fresh user only for /hub/user/<old>/... to 404.  The
    404s aren't activity, so the culler deletes that user 20 minutes later and
    the next poll mints another, for as long as the tab stays open.
    """

    async def get(self):
        next_path = urlparse(self.get_argument("next", "")).path
        user_prefix = f"{self.hub.base_url}user/"
        if not next_path.startswith(user_prefix):
            return await super().get()

        # 424 is what the hub returns for a known user's stopped server, so
        # JupyterLab shows its "server not running" dialog and backs off.
        self.set_status(424)
        user_path = next_path[len(user_prefix) :]
        is_api = "api" in user_path.split("/") or (
            get_accepted_mimetype(
                self.request.headers.get("Accept", ""),
                choices=["application/json", "text/html"],
            )
            == "application/json"
        )
        message = (
            "This notebook session has ended. "
            "Relaunch the notebook from your course to start a new one."
        )
        if is_api:
            self.set_header("Content-Type", "application/json")
            self.finish(json.dumps({"message": message}))
            return None
        raise web.HTTPError(424, message)


async def gateway_account(request):
    """Return the email of the olapps account the gateway logged in.

    The gateway forwards the session's access token on /hub/* routes.  Notebook
    pods can reach the hub without the gateway, so the token's signature and
    issuer are checked rather than trusted.  Email rather than sub: the
    gateway's client (ol-mitlearn-client) leaves out the "basic" scope, which
    adds sub.

    :param request: The Tornado request.
    :returns: The account's email, or None for a missing or invalid token.
    :rtype: str | None
    """
    token = request.headers.get("X-Access-Token", "")
    try:
        # PyJWKClient fetches the keys with blocking I/O on a cache miss.
        key = await asyncio.to_thread(olapps_jwks.get_signing_key_from_jwt, token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            issuer=OLAPPS_ISSUER,
            leeway=30,
            options={"verify_aud": False},
        )
    except jwt.PyJWTError:
        return None
    email = claims.get("email")
    return email if isinstance(email, str) and email else None


def allow_tmplogin(account, now):
    recent = tmplogins_by_account[account]
    while recent and recent[0] <= now - TMPLOGIN_WINDOW_SECONDS:
        recent.popleft()
    if len(recent) >= TMPLOGIN_LIMIT:
        return False
    recent.append(now)
    return True


class OrphanAwareTmpAuthenticator(TmpAuthenticator):
    async def authenticate(self, handler, data):
        # Every route to a new user comes through here: /hub/tmplogin, and
        # POST /hub/login, which TmpAuthenticator answers with a user too.
        account = await gateway_account(handler.request)
        if account is None:
            raise web.HTTPError(403, "Open the notebook from your MIT Learn course.")
        if not allow_tmplogin(account, time.monotonic()):
            self.log.warning("tmplogin limit reached for %s", account)
            raise web.HTTPError(
                429, "Too many notebooks started from this account. Try again later."
            )
        user = await super().authenticate(handler, data)
        # Nothing else ties a tmp user to the account that minted it.
        self.log.info("tmp user %s minted for %s", user["name"], account)
        return user

    def get_handlers(self, _app):
        # S108: a URL route, not a filesystem path.
        return [("/tmplogin", OrphanAwareTmpLoginHandler)]  # noqa: S108


# JupyterHub defines `c` in the namespace it execs this file in.
# This file is shared with the shared-password authoring hub, so only the tmp
# deployment (hub.config, loaded before extraConfig) gets the swap.
if c.JupyterHub.authenticator_class == "tmp":  # ty: ignore[unresolved-reference]  # noqa: F821
    OLAPPS_ISSUER = os.environ["OLAPPS_ISSUER"]
    # An hour's cache rides out a short SSO outage; a token signed with a key
    # the cache lacks (after a rotation) still triggers a refetch.
    olapps_jwks = jwt.PyJWKClient(
        f"{OLAPPS_ISSUER}/protocol/openid-connect/certs",
        lifespan=ONE_HOUR_SECONDS,
        timeout=5,
    )
    c.JupyterHub.authenticator_class = OrphanAwareTmpAuthenticator  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.spawner_class = QueryStringKubeSpawner  # ty: ignore[unresolved-reference]  # noqa: F821
c.Authenticator.allow_all = True  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.db_url = os.environ["DATABASE_URL"]  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.tornado_settings["cookie_options"] = {"expires_days": 1}  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.logo_file = "/opt/mit_learn.svg"  # ty: ignore[unresolved-reference]  # noqa: F821
c.JupyterHub.template_vars = {"logo_url": "https://learn.mit.edu/dashboard"}  # ty: ignore[unresolved-reference]  # noqa: F821

# ruff: noqa: E501, PLR0913, FBT003
"""Refactored Kubernetes ConfigMap generation for EDXApp using dictionary-based configuration.

This module replaces the nested f-string templating with a structured,
maintainable dictionary-based configuration system that supports per-deployment
customization while reducing duplication across the 4 EDX deployments.
"""

import textwrap
from dataclasses import dataclass
from typing import Any

import pulumi_kubernetes as kubernetes
import yaml
from pulumi import Config, Output, ResourceOptions, StackReference

from ol_infrastructure.applications.edxapp.config_builder import (
    build_general_config,
    render_yaml,
)
from ol_infrastructure.components.aws.cache import OLAmazonCache
from ol_infrastructure.lib.pulumi_helper import StackInfo

# What the shared LMS celery worker consumes. high_mem is absent because it has a
# dedicated worker. ora_workflow_update is where edx-platform routes the ORA
# workflow tasks that the update_ora_workflows management command queues.
LMS_DEFAULT_WORKER_CELERY_QUEUES = (
    "edx.lms.core.default",
    "edx.lms.core.high",
    "edx.lms.core.ora_workflow_update",
)

# Served only by the dedicated CMS export celery worker (k8s_resources.py). Git
# auto-exports and S3 course exports take tens of seconds to minutes, so on
# edx.cms.core.default they held up Studio's short publish tasks.
CMS_EXPORT_CELERY_QUEUE = "edx.cms.core.export"


def uses_cms_export_queue(stack_info: StackInfo) -> bool:
    """Whether this stack routes exports to CMS_EXPORT_CELERY_QUEUE.

    The queue settings and the worker that consumes the queue are both gated on
    this, so a stack never routes exports to a queue nothing serves. CI and QA
    keep exports on edx.cms.core.default.
    """
    return stack_info.env_suffix == "production"


# AI video dubbing (ol-openedx-course-translations) runs only on MITx Online.
# Its tasks are long (TTS, ffmpeg; polls run on the default queue), so where the dedicated
# CMS dubbing celery worker exists (k8s_resources.py) they get their own queue.
CMS_DUBBING_CELERY_QUEUE = "edx.cms.core.dubbing"
DUBBED_VIDEOS_PREFIX = "media/dubbed-videos"


def uses_video_dubbing(stack_info: StackInfo) -> bool:
    """Whether this stack provisions the MediaConvert, Fastly and settings for dubbing."""
    return stack_info.env_prefix == "mitxonline"


def uses_cms_dubbing_queue(stack_info: StackInfo) -> bool:
    """Whether dubbing tasks go to CMS_DUBBING_CELERY_QUEUE on its own worker.

    Production and QA, so QA exercises the same worker, grace period and
    shutdown behaviour; CI keeps dubbing on edx.cms.core.default.
    """
    return uses_video_dubbing(stack_info) and stack_info.env_suffix in {
        "production",
        "qa",
    }


def course_dubbing_settings(
    stack_info: StackInfo,
    edxapp_config: Config,
    storage_bucket_name: str,
    mediaconvert: dict[str, str] | None,
) -> dict[str, Any]:
    """Build the COURSE_DUBBING CMS setting read by ol-openedx-course-translations.

    Empty where mediaconvert is None, i.e. the stack does not dub. The OpenRouter
    key is delivered separately, as COURSE_DUBBING_OPENROUTER_API_KEY in the
    translations providers secret, so COURSE_DUBBING is never emitted twice.
    """
    if mediaconvert is None:
        return {}
    return {
        "COURSE_DUBBING": {
            "queue": CMS_DUBBING_CELERY_QUEUE
            if uses_cms_dubbing_queue(stack_info)
            else "edx.cms.core.default",
            "storage_bucket": storage_bucket_name,
            "storage_prefix": DUBBED_VIDEOS_PREFIX,
            # Served by the edxapp Fastly service from the storage bucket.
            "public_base_url": f"https://{edxapp_config.require_object('domains')['lms']}",
            **mediaconvert,
        }
    }


def browser_origins(stack_info: StackInfo, edxapp_config: Config) -> list[str]:
    """Return the page origins that call edxapp cross-origin from a browser.

    Shared by two consumers that have to agree: Django's CORS_ORIGIN_WHITELIST
    below, and the APISIX cors plugin in k8s_resources.py.  The gateway is what
    actually emits the Access-Control-* headers the browser enforces, so if it
    allows less than Django does the browser blocks the request before Django
    ever sees it.

    Deliberately excludes two entries the Django whitelist also carries: the
    edxnotes domain (an API the LMS calls, never a page origin, and only
    available as a Pulumi Output here) and the storage bucket's S3 origin.
    Neither is a document origin, so neither can be the Origin on a request to
    edxapp.
    """
    domains = edxapp_config.require_object("domains")
    marketing_domain = (
        edxapp_config.get("mitxonline_domain")
        if stack_info.env_prefix == "mitxonline"
        else edxapp_config.get("marketing_domain")
    )
    origins = [
        f"https://{domains['lms']}",
        f"https://{domains['studio']}",
        f"https://{domains['preview']}",
        f"https://{marketing_domain}",
        f"https://{edxapp_config.require('learn_ai_frontend_domain')}",
        f"https://{edxapp_config.require('mit_learn_domain')}",
        "https://canvas.mit.edu",
    ]
    # Canvas LTI and MIT's Shibboleth IdP post back to the LMS on the
    # deployments that integrate with them.
    if stack_info.env_prefix in ["mitx", "mitx-staging", "mitxonline"]:
        origins.append("https://idp.mit.edu")
    return origins


def _build_interpolated_config_dict(
    stack_info: StackInfo,
    edxapp_config: Config,
    runtime_config: dict[str, str],
    storage_bucket_name: str,
    course_bucket_name: str,
    grades_bucket_name: str,
    ses_configuration_set: str,
    env_name: str,
) -> dict[str, Any]:
    """Build the 60-interpolated-config.yaml as a dictionary.

    This replaces nested f-strings with a structured dictionary approach,
    making conditional logic and deployment-specific settings explicit
    and maintainable.

    Args:
        stack_info: Stack information with environment details
        edxapp_config: Pulumi config for edxapp
        runtime_config: Runtime configuration (Redis, OpenSearch hosts)
        storage_bucket_name: S3 bucket for storage
        course_bucket_name: S3 bucket for courses
        grades_bucket_name: S3 bucket for grades
        ses_configuration_set: SES configuration set name
        env_name: Environment name (e.g., "mitx-production")

    Returns:
        Configuration dictionary for 60-interpolated-config.yaml
    """
    domains = edxapp_config.require_object("domains")
    enabled_mfes: dict[str, str] = edxapp_config.get_object("enabled_mfes") or {}
    site_project_config = edxapp_config.get_object("site_project")
    site_project_mfe_apps: list[str] = (
        list(site_project_config.get("mfe_apps", [])) if site_project_config else []
    )

    # Determine marketing domain based on deployment type
    marketing_domain = (
        edxapp_config.get("mitxonline_domain")
        if stack_info.env_prefix == "mitxonline"
        else edxapp_config.get("marketing_domain")
    )
    data_platform_domain = edxapp_config.get("data_platform_domain")
    # Build base interpolated config shared across deployments
    config: dict[str, Any] = {
        "ALLOWED_HOSTS": [
            domains["lms"],
            domains["preview"],
            domains["studio"],
            edxapp_config.require("backend_lms_domain"),
            edxapp_config.require("backend_studio_domain"),
            edxapp_config.require("backend_preview_domain"),
        ],
        "AWS_S3_CUSTOM_DOMAIN": f"{storage_bucket_name}.s3.amazonaws.com",
        "AWS_STORAGE_BUCKET_NAME": storage_bucket_name,
        "AWS_SES_CONFIGURATION_SET": ses_configuration_set,
        "BASE_COOKIE_DOMAIN": domains["lms"],
        "BLOCK_STRUCTURES_SETTINGS": {
            "COURSE_PUBLISH_TASK_DELAY": 30,
            "PRUNING_ACTIVE": True,
            "TASK_DEFAULT_RETRY_DELAY": 30,
            "TASK_MAX_RETRIES": 5,
            "STORAGE_CLASS": "storages.backends.s3boto3.S3Boto3Storage",
            "DIRECTORY_PREFIX": "coursestructure/",
            "STORAGE_KWARGS": {
                "bucket_name": storage_bucket_name,
                "default_acl": "public-read",
            },
        },
        "EMAIL_USE_COURSE_ID_FROM_FOR_BULK": edxapp_config.get_bool(
            "email_use_course_id_from_for_bulk", False
        ),
        "BULK_EMAIL_DEFAULT_FROM_EMAIL": (
            edxapp_config.get("bulk_email_default_from_email")
            or edxapp_config.require("sender_email_address")
        ),
        "CELERY_BROKER_HOSTNAME": runtime_config["redis_hostname"],
        "CMS_BASE": domains["studio"],
        "CMS_BASE_URL": f"https://{domains['studio']}",
        "CONTACT_EMAIL": edxapp_config.require("sender_email_address"),
        # Page origins come from browser_origins(), which the APISIX cors
        # plugin in k8s_resources.py reads too so the two stay in step.  The two
        # extra entries here are not document origins (see that function).
        # meilisearch is appended conditionally below.
        "CORS_ORIGIN_WHITELIST": [
            *browser_origins(stack_info, edxapp_config),
            f"https://{runtime_config['notes_domain']}",
            f"https://{env_name}-edxapp-storage.s3.amazonaws.com",
        ],
        "COURSE_IMPORT_EXPORT_BUCKET": course_bucket_name,
        "CROSS_DOMAIN_CSRF_COOKIE_DOMAIN": domains["lms"],
        "CROSS_DOMAIN_CSRF_COOKIE_NAME": f"{env_name}-edxapp-csrftoken",
        "DEFAULT_FEEDBACK_EMAIL": edxapp_config.require("sender_email_address"),
        "DEFAULT_FROM_EMAIL": edxapp_config.require("sender_email_address"),
        "DISCUSSIONS_MICROFRONTEND_URL": f"https://{domains['lms']}/discuss",
        "EDXMKTG_USER_INFO_COOKIE_NAME": f"{env_name}-edx-user-info",
        "EDXNOTES_INTERNAL_API": f"https://{runtime_config['notes_domain']}/api/v1",
        "EDXNOTES_PUBLIC_API": f"https://{runtime_config['notes_domain']}/api/v1",
        "FILE_UPLOAD_STORAGE_BUCKET_NAME": storage_bucket_name,
        "FORUM_MONGODB_DATABASE": "forum",
        "GITHUB_REPO_ROOT": "/openedx/data",
        "GOOGLE_ANALYTICS_ACCOUNT": edxapp_config.require("google_analytics_id"),
        "GRADES_DOWNLOAD": {
            "BUCKET": grades_bucket_name,
            "ROOT_PATH": "grades",
            "STORAGE_CLASS": "django.core.files.storage.S3Storage",
            "STORAGE_KWARGS": {
                "location": "grades/",
            },
            "STORAGE_TYPE": "S3",
        },
        # File storage for the openedx_content media store, which the
        # modulestore_migrator writes a course's static assets into when
        # importing it to a v2 library. edx-platform ships no default for this
        # outside of its test settings, so without it openedx_content raises
        # ImproperlyConfigured and the import fails. These files must not be
        # publicly readable, hence a prefix that the storage bucket's public-read
        # policy statement (media/video-images/*) does not cover.
        "OPENEDX_LEARNING": {
            "MEDIA": {
                "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
                "OPTIONS": {
                    "bucket_name": storage_bucket_name,
                    "location": "openedx-learning/",
                    "default_acl": "private",
                    "querystring_auth": True,
                },
            },
        },
        "LANGUAGE_COOKIE": f"{env_name}-openedx-language-preference",
        "MIT_LEARN_AI_API_URL": f"https://{edxapp_config.require('mit_learn_api_domain')}/ai",
        "MIT_LEARN_API_BASE_URL": f"https://{edxapp_config.require('mit_learn_api_domain')}/learn",
        "MIT_LEARN_SUMMARY_FLASHCARD_URL": f"https://{edxapp_config.require('mit_learn_api_domain')}/learn/api/v1/contentfiles/",
        "MIT_LEARN_BASE_URL": f"https://{edxapp_config.require('mit_learn_domain')}",
        "MIT_LEARN_AI_XBLOCK_CHAT_API_URL": f"https://{edxapp_config.require('mit_learn_api_domain')}/ai/http/canvas_syllabus_agent/",
        "MIT_LEARN_AI_XBLOCK_TUTOR_CHAT_API_URL": f"https://{edxapp_config.require('mit_learn_api_domain')}/ai/http/canvas_tutor_agent/",
        "MIT_LEARN_AI_XBLOCK_PROBLEM_SET_LIST_URL": f"https://{edxapp_config.require('mit_learn_api_domain')}/ai/api/v0/problem_set_list",
        "MIT_LEARN_AI_XBLOCK_CHAT_RATING_URL": f"https://{edxapp_config.require('mit_learn_api_domain')}/ai/api/v0/chat_sessions/",
        "MIT_LEARN_LOGO": f"https://{domains['lms']}/static/mitxonline/images/mit-learn-logo.svg",
        "ADMIN_CONSOLE_MICROFRONTEND_URL": (
            f"https://{domains['lms']}/admin-console"
            if "admin_console" in enabled_mfes
            else None
        ),
        "COURSE_AUTHORING_MICROFRONTEND_URL": f"https://{domains['studio']}/authoring",
        "INSTRUCTOR_MICROFRONTEND_URL": (
            f"https://{domains['lms']}/apps/instructor-dashboard"
            if "instructor-dashboard" in site_project_mfe_apps
            else None
        ),
        "LEARNING_MICROFRONTEND_URL": f"https://{domains['lms']}/learn",
        "LMS_BASE": domains["lms"],
        "LMS_BASE_URL": f"https://{domains['lms']}",
        "LMS_INTERNAL_ROOT_URL": f"https://{domains['lms']}",
        "LMS_ROOT_URL": f"https://{domains['lms']}",
        "LOGIN_REDIRECT_WHITELIST": [
            domains["studio"],
            domains["lms"],
            domains["preview"],
            marketing_domain,
            edxapp_config.get("mit_learn_domain"),
        ],
        "LOGO_URL": f"https://{domains['lms']}/static/{stack_info.env_prefix}/images/logo.svg",
        "LOGO_URL_PNG_FOR_EMAIL": f"https://{domains['lms']}/static/{stack_info.env_prefix}/images/logo.png",
        "LOGO_TRADEMARK_URL": f"https://{domains['lms']}/static/{stack_info.env_prefix}/images/{('mit-ol-logo' if stack_info.env_prefix in ['xpro', 'mitx'] else 'mit-logo')}.svg",
        "MARKETING_SITE_BASE_URL": f"https://{marketing_domain}/",
        "MARKETING_SITE_CHECKOUT_URL": f"https://{marketing_domain}/cart/add/",
        "NOTIFICATIONS_DEFAULT_FROM_EMAIL": (
            edxapp_config.get("bulk_email_default_from_email")
            or edxapp_config.require("sender_email_address")
        ),
        "PAYMENT_SUPPORT_EMAIL": edxapp_config.require("sender_email_address"),
        "PREVIEW_LMS_BASE": domains["preview"],
        "SENTRY_ENVIRONMENT": env_name,
        # Stated here rather than left to the ol_openedx_sentry default: with it on,
        # the SDK sends cookies, client IP and user identity with every event.
        "SENTRY_SEND_DEFAULT_PII": False,
        "SESSION_COOKIE_DOMAIN": f".{domains['lms'].split('.', 1)[-1]}",
        "UNIVERSITY_EMAIL": edxapp_config.require("sender_email_address"),
        "OPENEDX_TELEMETRY": ["edx_django_utils.monitoring.OpenTelemetryBackend"],
        "ECOMMERCE_PUBLIC_URL_ROOT": domains["lms"],
        "ENABLE_MFE_CONFIG_API": True,
        "FRONTEND_SITE_CONFIG": {
            "basename": "/",
            # The origin the Site Project itself is served from. It is the LMS
            # host because Fastly serves the Site Project under /apps there
            # rather than giving it a host of its own (see the "Handle Site
            # Project routing" VCL snippets in __main__.py).
            #
            # Must be set here rather than left to the value compiled into the
            # bundle: one build artifact is promoted CI -> QA -> Production, and
            # the mitx artifact additionally serves mitx-staging, whose LMS
            # origins differ again. Without this, every environment but the one
            # the build config names falls back to that environment's origin for
            # auth redirects. frontend-base awaits the runtime config before
            # configureAuth, so the value set here is the one the auth service
            # is built with.
            "baseUrl": f"https://{domains['lms']}",
            "lmsBaseUrl": f"https://{domains['lms']}",
            "loginUrl": f"https://{domains['lms']}/login",
            "logoutUrl": f"https://{domains['lms']}/logout",
            "headerLogoImageUrl": f"https://{domains['lms']}/static/{stack_info.env_prefix}/images/logo.svg",
            "accessTokenCookieName": f"{env_name}-edx-jwt-cookie-header-payload",
            "languagePreferenceCookieName": f"{env_name}-openedx-language-preference",
            "userInfoCookieName": f"{env_name}-edx-user-info",
            "csrfTokenApiPath": "/csrf/api/v1/token",
            # Where frontend-base resolves the course authoring role, e.g.
            # admin-console's error page "back" link. Mirrors
            # COURSE_AUTHORING_MICROFRONTEND_URL, which the legacy MFE read.
            "externalRoutes": [
                {
                    "role": "org.openedx.frontend.role.courseAuthoring",
                    "url": f"https://{domains['studio']}/authoring",
                }
            ],
            "commonAppConfig": {
                "mitolFooter": {
                    "accessibilityUrl": "https://accessibility.mit.edu/",
                },
            },
            "apps": [
                {
                    "appId": "org.openedx.frontend.app.instructorDashboard",
                    "config": {
                        "SUPPORT_URL": "https://odl.zendesk.com/hc/en-us/requests/new"
                    },
                }
            ],
        },
        "MFE_CONFIG": {
            "STUDIO_BASE_URL": f"https://{domains['studio']}/authoring",
        },
    }

    # Emitted only where the environment still has an OpenSearch domain. The
    # hostname is empty when edxapp:elasticsearch_enabled is false, in which
    # case there is no domain to point at and these keys have to be absent
    # rather than pointing at a destroyed endpoint.
    if runtime_config["opensearch_hostname"]:
        elasticsearch_hosts = [
            {
                "host": runtime_config["opensearch_hostname"],
                "port": 443,
                "use_ssl": True,
            }
        ]
        config["ELASTIC_SEARCH_CONFIG"] = elasticsearch_hosts
        config["ELASTIC_SEARCH_CONFIG_ES7"] = elasticsearch_hosts
        config["FORUM_ELASTIC_SEARCH_CONFIG"] = [
            {
                "host": runtime_config["opensearch_hostname"],
                "port": "443",
                "use_ssl": True,
            }
        ]

    # Meilisearch is only enabled on the CMS side, but CORS_ORIGIN_WHITELIST is
    # shared across the CMS and LMS in this single interpolated config.
    meilisearch_config = Config("meilisearch")
    if meilisearch_config.get_bool("enabled"):
        config["CORS_ORIGIN_WHITELIST"].append(
            f"https://{meilisearch_config.require('domain')}"
        )

    # Ref: https://docs.openedx.org/en/latest/site_ops/how-tos/use_typesense_search_backend.html
    typesense_config = Config("typesense")
    if typesense_config.get_bool("enabled"):
        config["TYPESENSE_ENABLED"] = True
        # Typical URL:
        # mitxonline-ts-sts-0.mitxonline-ts-sts-svc:8108
        # Ref: https://docs.openedx.org/en/latest/site_ops/how-tos/use_typesense_search_backend.html#clustered-typesense
        # "For clustered Typesense, it is best to provide urls to all the
        # nodes to TYPESENSE_URLS, rather than putting it behind a load balancer.
        # This allows the Typesense client to manage load balancing and fallbacks itself."
        config["TYPESENSE_URLS"] = [
            f"http://{stack_info.env_prefix}-ts-sts-{i}.{stack_info.env_prefix}-ts-sts-svc:8108"
            for i in range(typesense_config.get_int("replicas", 3))
        ]
        config["TYPESENSE_COLLECTION_PREFIX"] = "openedx_"
        if typesense_config.get_bool("forum_search_enabled", False):
            config["FORUM_SEARCH_BACKEND"] = "forum.search.typesense.TypesenseBackend"
        if typesense_config.get_bool("course_search_enabled", False):
            config["SEARCH_ENGINE"] = "search.typesense.TypesenseEngine"

    # Residential-specific configuration (mitx, mitx-staging)
    if stack_info.env_prefix in ["mitx", "mitx-staging"]:
        config["CSRF_TRUSTED_ORIGINS"] = [
            "https://canvas.mit.edu",
            f"https://{domains['lms']}",
            f"https://{domains['studio']}",
        ]
        config.update(
            {
                "CANVAS_BASE_URL": edxapp_config.require("canvas_base_url"),
                # No MKTG_URLS ROOT: since openedx-platform#38720 the LMS index
                # redirects to ROOT whenever it differs from LMS_ROOT_URL, and
                # residential has no separate marketing site to send users to.
                # For the same reason any COURSES value makes /courses redirect
                # to it, so point it at this LMS's dashboard.
                "MKTG_URL_OVERRIDES": {
                    "COURSES": f"https://{domains['lms']}/dashboard",
                    "PRIVACY": f"https://{marketing_domain}/privacy",
                    "TOS": f"https://{marketing_domain}/tos",
                    "ABOUT": f"https://{marketing_domain}/about",
                    "HONOR": f"https://{marketing_domain}/honor-code/",
                    "ACCESSIBILITY": "https://accessibility.mit.edu/",
                    "CONTACT": f"https://{stack_info.env_prefix}.zendesk.com/hc/en-us/requests/new/",
                    "TOS_AND_HONOR": "",
                },
                "IDA_LOGOUT_URI_LIST": [
                    f"https://{marketing_domain}/logout",
                    f"https://{domains['studio']}/logout",
                    f"https://{edxapp_config.require('mit_learn_api_domain')}/logout",
                ],
            }
        )
        # Match the legacy MITx (residential) footer: only Terms of Service +
        # Accessibility (accessibilityUrl is set in the base config above), the
        # trademark logo ("MIT Open Learning" = mit-ol-logo.svg, which the legacy
        # footer uses \u2014 NOT the header's logo.svg), and the legacy copyright text.
        # Other links are omitted so the MFE footer matches the legacy footer.
        config["FRONTEND_SITE_CONFIG"]["commonAppConfig"]["mitolFooter"].update(
            {
                "termsOfServiceUrl": f"https://{marketing_domain}/tos",
                "footerLogoUrl": (
                    f"https://{domains['lms']}/static/"
                    f"{stack_info.env_prefix}/images/mit-ol-logo.svg"
                ),
                "copyrightText": "\u00a9 {year} MITx Residential. All rights reserved.",
                # The legacy MITx footer links its trademark logo to MIT Open
                # Learning (LOGO_TRADEMARK_URL + MIT_OPEN_LEARNING_SITE_LINK in
                # mitx/common-mfe-config.env.jsx). Without this the Site Project
                # footer renders the logo as a bare image.
                "footerLogoDestination": "https://openlearning.mit.edu",
            }
        )

    # xPro-specific configuration
    elif stack_info.env_prefix == "xpro":
        config["CSRF_TRUSTED_ORIGINS"] = [
            f"https://{domains['lms']}",
            f"https://{domains['studio']}",
        ]
        config.update(
            {
                "XPRO_BASE_URL": f"https://{marketing_domain}",
                "MKTG_URL_OVERRIDES": {
                    "COURSES": f"https://{marketing_domain}/catalog/",
                    "PRIVACY": f"https://{marketing_domain}/privacy-policy/",
                    "TOS": f"https://{marketing_domain}/terms-of-service/",
                    "ABOUT": f"https://{marketing_domain}/about-us",
                    "HONOR": f"https://{marketing_domain}/honor-code/",
                    "ACCESSIBILITY": "https://accessibility.mit.edu/",
                    "CONTACT": f"https://{stack_info.env_prefix}.zendesk.com/hc/en-us/requests/new/",
                    "TOS_AND_HONOR": "",
                },
                "IDA_LOGOUT_URI_LIST": [
                    f"https://{marketing_domain}/logout",
                    f"https://{domains['studio']}/logout",
                    f"https://{edxapp_config.require('mit_learn_api_domain')}/logout",
                ],
                "MKTG_URLS": {
                    "ROOT": f"https://{marketing_domain}/",
                },
            }
        )
        config["FRONTEND_SITE_CONFIG"]["commonAppConfig"]["mitolFooter"].update(
            {
                "privacyPolicyUrl": f"https://{marketing_domain}/privacy-policy/",
                "termsOfServiceUrl": f"https://{marketing_domain}/terms-of-service/",
                "honorCodeUrl": f"https://{marketing_domain}/honor-code/",
                "aboutUrl": f"https://{marketing_domain}/about-us",
                "supportUrl": f"https://{stack_info.env_prefix}.zendesk.com/hc/en-us/requests/new/",
                "copyrightText": "\u00a9 {year} MIT xPRO. All rights reserved.",
                # The xPRO logo linked to the marketing site, as the legacy
                # footer had it (LOGO_URL + MARKETING_SITE_BASE_URL in
                # xpro/common-mfe-config.env.jsx). Note xPRO uses LOGO_URL, not
                # the trademark mark mitx and mitxonline use.
                "footerLogoUrl": config["LOGO_URL"],
                "footerLogoDestination": f"https://{marketing_domain}",
            }
        )
        # The xPRO user menu builds `${marketingSiteBaseUrl}/dashboard` etc, so
        # without this those resolved to relative paths on the LMS host. No
        # trailing slash: the components append their own segment.
        config["FRONTEND_SITE_CONFIG"]["commonAppConfig"]["mitolHeader"] = {
            "marketingSiteBaseUrl": f"https://{marketing_domain}",
        }

    # MITx Online-specific configuration
    elif stack_info.env_prefix == "mitxonline":
        config["CSRF_TRUSTED_ORIGINS"] = [
            "https://canvas.mit.edu",
            f"https://{domains['lms']}",
            f"https://{domains['studio']}",
        ]
        config.update(
            {
                "CANVAS_BASE_URL": edxapp_config.require("canvas_base_url"),
                "COURSE_ABOUT_VISIBILITY_PERMISSION": "see_about_page",
                "MITXONLINE_BASE_URL": f"https://{marketing_domain}/",
                "ENROLLMENT_WEBHOOK_URL": f"https://{marketing_domain}/api/openedx_webhook/enrollment/",
                # The edX account MITx Online authenticates as when it
                # creates enrollments through the enrollment REST API; the
                # plugin skips webhooking those back to it. Each stack names
                # its own account -- RC's differs from Production's -- so
                # this is required rather than defaulted, and a new
                # mitxonline stack has to state it instead of silently
                # inheriting an account it does not use.
                "ENROLLMENT_WEBHOOK_SERVICE_WORKER_USERNAME": edxapp_config.require(
                    "enrollment_webhook_service_worker_username"
                ),
                "CERTIFICATE_WEBHOOK_URL": f"https://{marketing_domain}/api/openedx_webhook/certificate/",
                "USE_EXTRACTED_HTML_BLOCK": edxapp_config.get_bool(
                    "use_extracted_html_block", False
                ),
                "DATAPLATFORM_CERTIFICATE_BASE_URL": f"https://{data_platform_domain}/superset/dashboard/da9e03d3-e1bb-45b8-981f-208deca90e7a/",
                "DATAPLATFORM_CERTIFICATE_NATIVE_FILTER_ID": "NATIVE_FILTER-UVtY6Gfiky0BXiPZ5w2qr",
                "ENABLE_AUTO_LANGUAGE_SELECTION": edxapp_config.get_bool(
                    "enable_auto_language_selection"
                )
                or False,
                "TRANSLATIONS_REPO_PATH": "/openedx/data/mitxonline-translations",
                "TRANSLATIONS_REPO_URL": "https://github.com/mitodl/mitxonline-translations.git",
                "IDA_LOGOUT_URI_LIST": [
                    f"https://{marketing_domain}/logout",
                    f"https://{domains['studio']}/logout",
                    f"https://{edxapp_config.require('mit_learn_api_domain')}/logout",
                ],
                "MKTG_URLS": {
                    "ROOT": f"https://{edxapp_config.require('mit_learn_domain')}/",
                },
                "MKTG_URL_OVERRIDES": {
                    "TOS": f"https://{edxapp_config.require('mit_learn_domain')}/terms",
                    "ABOUT": f"https://{edxapp_config.require('mit_learn_domain')}/about",
                    "ACCESSIBILITY": "https://accessibility.mit.edu/",
                    "CONTACT": f"https://{stack_info.env_prefix}.zendesk.com/hc/en-us/requests/new/",
                    "TOS_AND_HONOR": "",
                },
                "OPEN_EDX_FILTERS_CONFIG": {
                    "org.openedx.learning.xblock.render.started.v1": {
                        "pipeline": [
                            "ol_openedx_auto_select_language.filters.AddDestLangForVideoBlock",
                            "ol_openedx_chat_xblock.filters.DisableMathJaxForOLChatBlock",
                        ],
                        "fail_silently": False,
                    }
                },
            }
        )
        config["FRONTEND_SITE_CONFIG"]["commonAppConfig"]["mitolFooter"].update(
            {
                "privacyPolicyUrl": f"https://{marketing_domain}/privacy-policy/",
                "termsOfServiceUrl": (
                    f"https://{edxapp_config.require('mit_learn_domain')}/terms"
                ),
                "honorCodeUrl": f"https://{marketing_domain}/honor-code/",
                "aboutUrl": (
                    f"https://{edxapp_config.require('mit_learn_domain')}/about"
                ),
                "supportUrl": "https://support.learn.mit.edu/",
                "copyrightText": "\u00a9 {year} Massachusetts Institute of Technology",
                # Footer uses the plain "MIT" mark (mit-logo.svg), not the header
                # logo.svg, to match the legacy MITxOnline footer.
                "footerLogoUrl": (
                    f"https://{domains['lms']}/static/"
                    f"{stack_info.env_prefix}/images/mit-logo.svg"
                ),
                # The legacy learning MFE footer links that mark to web.mit.edu
                # (LOGO_TRADEMARK_URL + MIT_BASE_URL in
                # mitxonline/common-mfe-config.env.jsx).
                "footerLogoDestination": "https://web.mit.edu",
            }
        )
        # Header destinations for the Site Project MFEs. The components fall back
        # to the production learn.mit.edu and to lmsBaseUrl when these are
        # absent, so on RC the instructor dashboard's Dashboard button and
        # Settings menu item point at production MIT Learn and Profile at the LMS
        # rather than the marketing site. No trailing slash: the components
        # append their own path segment.
        config["FRONTEND_SITE_CONFIG"]["commonAppConfig"]["mitolHeader"] = {
            "mitLearnBaseUrl": f"https://{edxapp_config.require('mit_learn_domain')}",
            "marketingSiteBaseUrl": f"https://{marketing_domain}",
        }

    return config


@dataclass
class EdxappConfigMaps:
    """Container for all EDXApp configuration maps."""

    general: kubernetes.core.v1.ConfigMap
    interpolated: Output
    cms_general: kubernetes.core.v1.ConfigMap
    cms_interpolated: kubernetes.core.v1.ConfigMap
    lms_general: kubernetes.core.v1.ConfigMap
    lms_interpolated: kubernetes.core.v1.ConfigMap
    waffle_flags_yaml: kubernetes.core.v1.ConfigMap
    ssh_known_hosts: kubernetes.core.v1.ConfigMap
    settings_override: kubernetes.core.v1.ConfigMap
    azure_openai: kubernetes.core.v1.ConfigMap | None

    general_config_name: str
    interpolated_config_name: str
    cms_general_config_name: str
    cms_interpolated_config_name: str
    lms_general_config_name: str
    lms_interpolated_config_name: str
    waffle_flags_yaml_config_name: str
    ssh_known_hosts_config_name: str
    settings_override_config_name: str
    azure_openai_config_name: str | None


def _apply_shared_beat_schedule(
    config: dict[str, Any], schedule: dict[str, Any] | None
) -> None:
    """Inherit the shared schedule unless the service already replaces it."""
    if schedule is not None:
        config.setdefault("CELERYBEAT_SCHEDULE", schedule)


def create_k8s_configmaps(  # noqa: PLR0915
    stack_info: StackInfo,
    namespace: str,
    k8s_global_labels: dict[str, str],
    edxapp_config: Config,
    edxapp_cache: OLAmazonCache,
    notes_stack: StackReference,
    opensearch_hostname: Output[str] | None,
    azure_openai_stack: StackReference | None = None,
    course_dubbing_mediaconvert: dict[str, str] | None = None,
) -> EdxappConfigMaps:
    """Create all Kubernetes configmaps for EDXApp using dictionary-based configuration.

    Args:
        stack_info: Stack information
        namespace: Kubernetes namespace
        k8s_global_labels: Global Kubernetes labels
        edxapp_config: Pulumi config for edxapp
        edxapp_cache: Redis cache instance
        notes_stack: StackReference for notes service
        opensearch_hostname: OpenSearch hostname, or None where the
            environment's OpenSearch domain has been retired
        azure_openai_stack: StackReference on infrastructure/azure/openai, or None
            where Azure OpenAI is not wired up for this deployment
        course_dubbing_mediaconvert: MediaConvert settings for video
            dubbing, or None where uses_video_dubbing() is false

    Returns:
        EdxappConfigMaps dataclass containing all ConfigMap resources
    """
    general_config_name = "50-general-config-yaml"

    # Build general config from dictionary (replaces YAML file)
    general_config_dict = build_general_config(
        stack_info.env_prefix,
        enable_courseware_index=edxapp_config.get_bool("enable_courseware_index")
        or False,
    )
    base_features: dict[str, Any] = general_config_dict.pop("FEATURES")
    base_beat_schedule = general_config_dict.pop("CELERYBEAT_SCHEDULE", None)
    general_config_yaml = render_yaml(general_config_dict)

    general_config_map = kubernetes.core.v1.ConfigMap(
        f"ol-{stack_info.env_prefix}-edxapp-general-config-{stack_info.env_suffix}",
        metadata={
            "name": general_config_name,
            "namespace": namespace,
            "labels": k8s_global_labels,
        },
        data={
            "50-general-config.yaml": general_config_yaml,
        },
    )

    # Misc values needed for the next step
    env_name = f"{stack_info.env_prefix}-{stack_info.env_suffix}"
    course_bucket_name = f"{env_name}-edxapp-courses"
    grades_bucket_name = f"{env_name}-edxapp-grades"
    storage_bucket_name = f"{env_name}-edxapp-storage"
    ses_configuration_set = f"edxapp-{env_name}"

    # Load interpolated configuration from dictionary
    interpolated_config_name = "60-interpolated-config-yaml"
    interpolated_config_map = Output.all(
        redis_hostname=edxapp_cache.address,
        opensearch_hostname=opensearch_hostname or Output.from_input(""),
        notes_domain=notes_stack.require_output("notes_domain"),
    ).apply(
        lambda runtime_config: kubernetes.core.v1.ConfigMap(
            f"ol-{stack_info.env_prefix}-edxapp-interpolated-config-{stack_info.env_suffix}",
            metadata={
                "name": interpolated_config_name,
                "namespace": namespace,
                "labels": k8s_global_labels,
            },
            data={
                "60-interpolated-config.yaml": render_yaml(
                    _build_interpolated_config_dict(
                        stack_info=stack_info,
                        edxapp_config=edxapp_config,
                        runtime_config=runtime_config,
                        storage_bucket_name=storage_bucket_name,
                        course_bucket_name=course_bucket_name,
                        grades_bucket_name=grades_bucket_name,
                        ses_configuration_set=ses_configuration_set,
                        env_name=env_name,
                    )
                ),
            },
            opts=ResourceOptions(delete_before_replace=True),
        )
    )

    # CMS general configuration
    cms_general_config_name = "71-cms-general-config-yaml"
    cms_general_config_content: dict[str, Any] = {
        "DISCUSSIONS_INCONTEXT_LEARNMORE_URL": "https://openedx.atlassian.net/wiki/spaces/COMM/pages/3470655498/Discussions+upgrade+Sidebar+and+new+topic+structure",
        "GIT_REPO_EXPORT_DIR": "/openedx/data/export_course_repos",
        "GIT_EXPORT_DEFAULT_IDENT": {
            "name": "MITx Online",
            "email": "mitx-devops@mit.edu",
        },
        "PARSE_KEYS": {},
        "CALCULATOR_HELP_URL": "",
        "DISCUSSIONS_HELP_URL": "",
        "EDXNOTES_HELP_URL": "",
        "PROGRESS_HELP_URL": "",
        "TEAMS_HELP_URL": "",
        "TEXTBOOKS_HELP_URL": "",
        "WIKI_HELP_URL": "",
        "CUSTOM_PAGES_HELP_URL": "",
        "COURSE_LIVE_HELP_URL": "",
        "ORA_SETTINGS_HELP_URL": "https://edx.readthedocs.io/projects/open-edx-building-and-running-a-course/en/latest/course_assets/pages.html#configuring-course-level-open-response-assessment-settings",
    }

    # Initialize CMS FEATURES from base config
    cms_features = base_features.copy()

    # Add CMS-specific features for residential deployments
    if stack_info.env_prefix in ["mitx", "mitx-staging"]:
        cms_features.update(
            {
                "ENABLE_INSTRUCTOR_BACKGROUND_TASKS": True,
                "MAX_PROBLEM_RESPONSES_COUNT": 10000,
            }
        )
        cms_general_config_content["SEGMENT_IO"] = False

    # The plugins pass these as queue= on apply_async. YAML cannot route them
    # through EXPLICIT_QUEUES: cms/envs/production.py assigns it as a literal
    # after plugin settings load. Unset, the plugins keep upstream routing.
    if uses_cms_export_queue(stack_info):
        cms_general_config_content["GIT_AUTO_EXPORT_CELERY_QUEUE"] = (
            CMS_EXPORT_CELERY_QUEUE
        )
        cms_general_config_content["COURSE_EXPORT_CELERY_QUEUE"] = (
            CMS_EXPORT_CELERY_QUEUE
        )

    cms_general_config_content.update(
        course_dubbing_settings(
            stack_info, edxapp_config, storage_bucket_name, course_dubbing_mediaconvert
        )
    )

    # cms/envs/production.py routes block structure cache updates to an LMS
    # queue, but only finds one if this YAML key names lms. It
    # adds that queue to CMS CELERY_QUEUES, so every CMS worker needs --queues.
    cms_general_config_content["ALTERNATE_WORKER_QUEUES"] = "lms"

    cms_general_config_content["FEATURES"] = cms_features
    _apply_shared_beat_schedule(cms_general_config_content, base_beat_schedule)

    cms_general_config_map = kubernetes.core.v1.ConfigMap(
        f"ol-{stack_info.env_prefix}-edxapp-cms-general-config-{stack_info.env_suffix}",
        metadata={
            "name": cms_general_config_name,
            "namespace": namespace,
            "labels": k8s_global_labels,
        },
        data={
            "71-cms-general-config.yaml": render_yaml(cms_general_config_content),
        },
    )

    # CMS interpolated configuration
    cms_interpolated_config_name = "72-cms-interpolated-config-yaml"
    cms_interpolated_config = {
        "SITE_NAME": edxapp_config.require_object("domains")["studio"],
        "SOCIAL_AUTH_EDX_OAUTH2_URL_ROOT": f"https://{edxapp_config.require_object('domains')['lms']}",
        "SOCIAL_AUTH_EDX_OAUTH2_PUBLIC_URL_ROOT": f"https://{edxapp_config.require_object('domains')['lms']}",
        "SESSION_COOKIE_NAME": f"{env_name}-edx-studio-sessionid",
    }

    cms_interpolated_config["GITHUB_ORG_API_URL"] = edxapp_config.require(
        "github_org_api_url"
    )

    # We only want meilisearch enabled on the CMS side of things, NOT LMS
    meilisearch_config = Config("meilisearch")
    if meilisearch_config.get_bool("enabled"):
        cms_interpolated_config["MEILISEARCH_ENABLED"] = True
        cms_interpolated_config["MEILISEARCH_URL"] = "http://meilisearch:7700"
        cms_interpolated_config["MEILISEARCH_PUBLIC_URL"] = (
            f"https://{meilisearch_config.require('domain')}"
        )

    cms_interpolated_config_map = kubernetes.core.v1.ConfigMap(
        f"ol-{stack_info.env_prefix}-edxapp-cms-interpolated-config-{stack_info.env_suffix}",
        metadata={
            "name": cms_interpolated_config_name,
            "namespace": namespace,
            "labels": k8s_global_labels,
        },
        data={"72-cms-interpolated-config.yaml": render_yaml(cms_interpolated_config)},
        opts=ResourceOptions(delete_before_replace=True),
    )

    # LMS general configuration
    lms_general_config_name = "81-lms-general-config-yaml"
    lms_general_config_content: dict[str, Any] = {
        "ACCOUNT_MICROFRONTEND_URL": None,
        "ACE_CHANNEL_DEFAULT_EMAIL": "django_email",
        "ACE_CHANNEL_TRANSACTIONAL_EMAIL": "django_email",
        "ACE_ENABLED_CHANNELS": ["django_email"],
        "ACE_ENABLED_POLICIES": ["bulk_email_optout"],
        "ACE_ROUTING_KEY": "edx.lms.core.default",
        "ADMIN": ["MITx Stacktrace Recipients", "cuddle-bunnies@mit.edu"],
        "API_ACCESS_FROM_EMAIL": edxapp_config.require("sender_email_address"),
        "API_ACCESS_MANAGER_EMAIL": "api-access@example.com",
        "API_DOCUMENTATION_URL": "http://course-catalog-api-guide.readthedocs.io/en/latest/",
        "AUDIT_CERT_CUTOFF_DATE": None,
        "AUTH_DOCUMENTATION_URL": "http://course-catalog-api-guide.readthedocs.io/en/latest/authentication/index.html",
        "BULK_EMAIL_ROUTING_KEY_SMALL_JOBS": "edx.lms.core.default",
        "COMMUNICATIONS_MICROFRONTEND_URL": f"https://{edxapp_config.require_object('domains')['lms']}/communications",
        "CONTACT_MAILING_ADDRESS": "SET-ME-PLEASE",
        "CREDIT_HELP_LINK_URL": "",
        "DCS_SESSION_COOKIE_SAMESITE": "None",
        "DCS_SESSION_COOKIE_SAMESITE_FORCE_ALL": True,
        "ENABLE_INSTRUCTOR_LEGACY_DASHBOARD": True,
        "GIT_REPO_DIR": "/openedx/data/export_course_repos",
        "GOOGLE_ANALYTICS_LINKEDIN": "",
        "GOOGLE_ANALYTICS_TRACKING_ID": "",
        "GOOGLE_SITE_VERIFICATION_ID": "",
        "HTTPS": "on",
        "LMS_COMM_DEFAULT_FROM_EMAIL": edxapp_config.require("sender_email_address"),
        "LTI_AGGREGATE_SCORE_PASSBACK_DELAY": 60,
        "LTI_USER_EMAIL_DOMAIN": "lti.example.com",
        "MAILCHIMP_NEW_USER_LIST_ID": "",
        "OAUTH_DELETE_EXPIRED": True,
        "OAUTH_ENFORCE_SECURE": True,
        "OAUTH_EXPIRE_CONFIDENTIAL_CLIENT_DAYS": 365,
        "OAUTH_EXPIRE_PUBLIC_CLIENT_DAYS": 30,
        "OPTIMIZELY_PROJECT_ID": None,
        "ORA_GRADING_MICROFRONTEND_URL": f"https://{edxapp_config.require_object('domains')['lms']}/ora-grading",
        "ORDER_HISTORY_MICROFRONTEND_URL": None,
        "ORGANIZATIONS_AUTOCREATE": True,
        "PAID_COURSE_REGISTRATION_CURRENCY": ["usd", "$"],
        "PARENTAL_CONSENT_AGE_LIMIT": 13,
        "PDF_RECEIPT_BILLING_ADDRESS": "Enter your receipt billing\n\n    address here.\n\n    ",
        "PDF_RECEIPT_COBRAND_LOGO_PATH": "",
        "PDF_RECEIPT_DISCLAIMER_TEXT": "ENTER YOUR RECEIPT DISCLAIMER TEXT HERE.\n\n    ",
        "PDF_RECEIPT_FOOTER_TEXT": "Enter your receipt footer text here.\n\n    ",
        "PDF_RECEIPT_LOGO_PATH": "",
        "PDF_RECEIPT_TAX_ID": "00-0000000",
        "PDF_RECEIPT_TAX_ID_LABEL": "fake Tax ID",
        "PDF_RECEIPT_TERMS_AND_CONDITIONS": "Enter your receipt terms and conditions here.\n\n    ",
        "PROFILE_IMAGE_BACKEND": {
            "class": "openedx.core.storage.OverwriteStorage",
            "options": {
                "base_url": "/media/profile-images/",
                "location": "/openedx/data/var/edxapp/media/profile-images/",
            },
        },
        "PROFILE_IMAGE_MAX_BYTES": 1048576,
        "PROFILE_IMAGE_MIN_BYTES": 100,
        "PROFILE_IMAGE_SECRET_KEY": "placeholder_secret_key",  # pragma: allowlist secret
        "PROFILE_IMAGE_SIZES_MAP": {
            "full": 500,
            "large": 120,
            "medium": 50,
            "small": 30,
        },
        "PROFILE_MICROFRONTEND_URL": None,
        "PROGRAM_CERTIFICATES_ROUTING_KEY": "edx.lms.core.default",
        "PROGRAM_CONSOLE_MICROFRONTEND_URL": None,
        "REGISTRATION_VALIDATION_RATELIMIT": "1000000/minute",
        "REGISTRATION_RATELIMIT": "1000000/minute",
        "RATELIMIT_RATE": "1200/m",
        "RECALCULATE_GRADES_ROUTING_KEY": "edx.lms.core.default",
        "STUDENT_FILEUPLOAD_MAX_SIZE": 52428800,
        "TRACKING_SEGMENTIO_WEBHOOK_SECRET": "",
        "VERIFY_STUDENT": {
            "DAYS_GOOD_FOR": 365,
            "EXPIRING_SOON_WINDOW": 28,
        },
        "VIDEO_CDN_URL": {
            "EXAMPLE_COUNTRY_CODE": "http://example.com/edx/video?s3_url=",
        },
        "WRITABLE_GRADEBOOK_URL": "/gradebook",
    }

    # Build deployment-specific FEATURES by copying base and adding overrides
    deployment_features = base_features.copy()

    # Deployment-specific THIRD_PARTY_AUTH_BACKENDS and FEATURES
    if stack_info.env_prefix in ["mitx", "mitx-staging"]:
        lms_general_config_content["THIRD_PARTY_AUTH_BACKENDS"] = [
            "common.djangoapps.third_party_auth.saml.SAMLAuthBackend",
            "common.djangoapps.third_party_auth.lti.LTIAuthBackend",
        ]
        lms_general_config_content["THIRD_PARTY_AUTH_SAML_FETCH_PERIOD_HOURS"] = 24
        # Residential-specific settings
        lms_general_config_content["RESTRICT_ENROLL_SOCIAL_PROVIDERS"] = [
            "mit-kerberos"
        ]
        lms_general_config_content["LEARNER_HOME_MFE_REDIRECT_PERCENTAGE"] = 100
        lms_general_config_content["LEARNER_HOME_MICROFRONTEND_URL"] = "/dashboard/"
        # Merge residential-specific features with base features
        deployment_features.update(
            {
                "ENABLE_INSTRUCTOR_BACKGROUND_TASKS": True,
                "MAX_PROBLEM_RESPONSES_COUNT": 10000,
            }
        )
    elif stack_info.env_prefix == "xpro":
        lms_general_config_content["THIRD_PARTY_AUTH_BACKENDS"] = [
            "ol_social_auth.backends.OLOAuth2",
            "social_core.backends.google.GoogleOAuth2",
            "social_core.backends.linkedin.LinkedinOAuth2",
            "social_core.backends.facebook.FacebookOAuth2",
            "social_core.backends.azuread.AzureADOAuth2",
            "common.djangoapps.third_party_auth.appleid.AppleIdAuth",
            "common.djangoapps.third_party_auth.identityserver3.IdentityServer3",
            "common.djangoapps.third_party_auth.saml.SAMLAuthBackend",
            "common.djangoapps.third_party_auth.lti.LTIAuthBackend",
        ]
        lms_general_config_content["LEARNER_HOME_MICROFRONTEND_URL"] = "/dashboard/"
    elif stack_info.env_prefix == "mitxonline":
        lms_general_config_content["THIRD_PARTY_AUTH_BACKENDS"] = [
            "ol_social_auth.backends.OLOAuth2",
            "social_core.backends.google.GoogleOAuth2",
            "social_core.backends.linkedin.LinkedinOAuth2",
            "social_core.backends.facebook.FacebookOAuth2",
            "social_core.backends.azuread.AzureADOAuth2",
            "common.djangoapps.third_party_auth.appleid.AppleIdAuth",
            "common.djangoapps.third_party_auth.identityserver3.IdentityServer3",
            "common.djangoapps.third_party_auth.saml.SAMLAuthBackend",
            "common.djangoapps.third_party_auth.lti.LTIAuthBackend",
        ]
        # mitxonline has no LEARNER_HOME_MICROFRONTEND_URL

    # Schedule the Canvas due-date sync every 15 minutes (plugin default is
    # hourly). The ol_openedx_canvas_integration plugin registers this beat
    # schedule only in CMS settings, but the sole celery beat scheduler runs
    # with the LMS settings, so the entry must live in the LMS config and
    # route explicitly to the CMS worker queue. Excludes mitx-staging, which
    # has no CANVAS_ACCESS_TOKEN wired.
    if stack_info.env_prefix in ("mitx", "mitxonline"):
        lms_general_config_content["CELERYBEAT_SCHEDULE"] = {
            "sync_canvas_due_dates": {
                "task": "ol_openedx_canvas_integration.cms_tasks.sync_canvas_due_dates_for_all_courses",
                "schedule": 900,  # seconds; 15 minutes
                "options": {"queue": "edx.cms.core.default"},
            },
        }

    _apply_shared_beat_schedule(lms_general_config_content, base_beat_schedule)

    # Assign the deployment-specific FEATURES (already enriched with base config)
    lms_general_config_content["FEATURES"] = deployment_features

    lms_general_config_map = kubernetes.core.v1.ConfigMap(
        f"ol-{stack_info.env_prefix}-edxapp-lms-general-config-{stack_info.env_suffix}",
        metadata={
            "name": lms_general_config_name,
            "namespace": namespace,
            "labels": k8s_global_labels,
        },
        data={
            "81-lms-general-config.yaml": render_yaml(lms_general_config_content),
        },
    )

    # LMS interpolated configuration
    lms_interpolated_config_name = "82-lms-interpolated-config-yaml"
    lms_interpolated_config = {
        "APPZI_URL": edxapp_config.get("appzi_url", ""),
        "SITE_NAME": edxapp_config.require_object("domains")["lms"],
        "SESSION_COOKIE_NAME": f"{env_name}-edx-lms-sessionid",
        "MIT_LEARN_SUPPORT_SITE_LINK": "https://support.learn.mit.edu/",
    }

    lms_interpolated_config_map = kubernetes.core.v1.ConfigMap(
        f"ol-{stack_info.env_prefix}-edxapp-lms-interpolated-config-{stack_info.env_suffix}",
        metadata={
            "name": lms_interpolated_config_name,
            "namespace": namespace,
            "labels": k8s_global_labels,
        },
        data={
            "82-lms-interpolated-config.yaml": render_yaml(lms_interpolated_config),
        },
        opts=ResourceOptions(delete_before_replace=True),
    )

    # Waffle flags configuration (unchanged, built from config)
    waffle_flags_yaml_config_name = "waffle-flags-yaml"
    waffle_list = edxapp_config.get_object("waffle_flags", default=[])
    waffle_flags_yaml_content = yaml.safe_dump({"waffles": waffle_list})

    waffle_flags_yaml_config_map = kubernetes.core.v1.ConfigMap(
        f"ol-{stack_info.env_prefix}-edxapp-waffle-flags-{stack_info.env_suffix}",
        metadata={
            "name": waffle_flags_yaml_config_name,
            "namespace": namespace,
            "labels": k8s_global_labels,
        },
        data={
            "waffle-flags.yaml": waffle_flags_yaml_content,
        },
    )

    ssh_known_hosts_config_name = "ssh-known-hosts"
    ssh_known_hosts_config_map = kubernetes.core.v1.ConfigMap(
        f"ol-{stack_info.env_prefix}-edxapp-ssh-known-hosts-{stack_info.env_suffix}",
        metadata={
            "name": ssh_known_hosts_config_name,
            "namespace": namespace,
            "labels": k8s_global_labels,
        },
        data={
            "known_hosts": (
                "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n"
                "github.com ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JHnsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6XyvxvjJwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5QUCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk=\n"
                "github.com ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMjNuG5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg=\n"
                "github.mit.edu ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC2O4R+il6hakufwT11bancWV07CZsAiA/AjQpFNr1rbOOytHzBfQrli78iZigaJiBkRhLPztSxRDS3IWTMQUH5080GgJRIC+ksFk+JinfeoYVYiAC3zbIFjNEiXXkePHl/lCkfRjXwNnP+gdrSq6zo+AT3CERvjQsxaz5qglHQtqTFCBPfHcNIYkIurC0rWlGJ6KL4hKvI6bz6z8Y6Bz/bjrhRDlUxxjE3t83ZAJ2bJo4MMaK/uH1XbsOzVXsMw24PimyanLOH9RTDxUY+EoQ2X49MI1mYK3k/Vp3N2DjRVDVWONGssInON+PgZoG/pbYuU0VOh3qKYoLsLE9uV3dH\n"
                "github.mit.edu ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBOhMLcf5HaMo5uFvtt5XYyvQeeAsZ3sPH6QApKUxmZiQcU1vvTCwGgssKzVpQQcdWeArRltjCxnD+p7iaVWuKls=\n"
            ),
        },
    )

    # Settings module mounted over <service>/envs/mitol/production.py, which
    # DJANGO_SETTINGS_MODULE points at instead of <service>.envs.production.
    #
    # It exists solely to undo an upstream override. Both lms/envs/production.py and
    # cms/envs/production.py replace SEARCH_ENGINE with search.elastic.ElasticSearchEngine
    # whenever certain flags are set -- CMS on ENABLE_COURSEWARE_INDEX/ENABLE_LIBRARY_INDEX,
    # LMS on ENABLE_COURSEWARE_SEARCH/ENABLE_DASHBOARD_SEARCH/ENABLE_COURSE_DISCOVERY/
    # ENABLE_TEAMS -- discarding the SEARCH_ENGINE we set in the interpolated config.
    # Setting those flags under FEATURES does not avoid it: FEATURES is a
    # FeaturesProxy(globals()), so a FEATURES entry *is* the top-level module global the
    # override tests. Re-asserting after `import *` is the only hook available without
    # rebuilding the image. Reported upstream as
    # https://github.com/openedx/openedx-platform/issues/38991 -- drop this once that lands.
    #
    # The same file works for both services because the import is relative: under
    # lms/envs/mitol/ it resolves to lms.envs.production, under cms/envs/mitol/ to
    # cms.envs.production.
    settings_override_config_name = "ol-settings-override"
    settings_override_module = textwrap.dedent(
        """\
        \"\"\"Deployment settings entrypoint. Generated by Pulumi; do not edit in-place.\"\"\"

        from ..production import *  # noqa: F401,F403
        """
    )
    # Gated on enable_courseware_index as well as on Typesense being configured,
    # so the override only points reads at Typesense where something is actually
    # writing to it. Without that third condition, production -- Typesense
    # enabled, indexing off -- would have its LMS moved off the Elasticsearch
    # engine that upstream's clobber currently selects and onto a Typesense
    # cluster holding zero collections. Neither backend returns useful results
    # in production today, but swapping one empty index for another is not this
    # PR's business; production behaviour stays byte-identical until indexing is
    # turned on there. Where the flag is off this module is a pure passthrough.
    typesense_config = Config("typesense")
    if (
        edxapp_config.get_bool("enable_courseware_index")
        and typesense_config.get_bool("enabled")
        and typesense_config.get_bool("course_search_enabled")
    ):
        settings_override_module += textwrap.dedent(
            """
            # Undo the upstream ElasticSearchEngine override.
            # See https://github.com/openedx/openedx-platform/issues/38991
            SEARCH_ENGINE = "search.typesense.TypesenseEngine"
            """
        )
    settings_override_config_map = kubernetes.core.v1.ConfigMap(
        f"ol-{stack_info.env_prefix}-edxapp-settings-override-{stack_info.env_suffix}",
        metadata={
            "name": settings_override_config_name,
            "namespace": namespace,
            "labels": k8s_global_labels,
        },
        data={"production.py": settings_override_module},
    )

    # Azure OpenAI identity configuration. Nothing here is secret: the managed identity
    # is reached by exchanging the pod's projected ServiceAccount token, so the client
    # id is an identifier rather than a credential.
    #
    # Delivered as flat top-level settings in its own config source rather than as a
    # second `TRANSLATIONS_PROVIDERS:` block. The init container concatenates the
    # config sources with `cat` instead of deep-merging them, so a second file emitting
    # that key would silently clobber the openai / gemini / mistral providers --
    # last one wins, no error anywhere. ol-openedx-course-translations (0.11.0 and
    # later, from mitodl/open-edx-plugins) folds these into TRANSLATIONS_PROVIDERS in
    # Python, from its production plugin settings hook. The `v1` API version needs
    # 0.12.1 or later: earlier releases pin litellm 1.83.0, whose v1 client path
    # drops the Entra token provider.
    azure_openai_config_name: str | None = None
    azure_openai_config_map = None
    if azure_openai_stack is not None:
        azure_openai_config_name = "18-azure-openai-config-yaml"
        azure_openai_config_map = kubernetes.core.v1.ConfigMap(
            f"ol-{stack_info.env_prefix}-edxapp-azure-openai-config-{stack_info.env_suffix}",
            metadata={
                "name": azure_openai_config_name,
                "namespace": namespace,
                "labels": k8s_global_labels,
            },
            data=Output.all(
                identities=azure_openai_stack.require_output("workload_identities"),
                accounts=azure_openai_stack.require_output("cognitive_accounts"),
                tenant_id=azure_openai_stack.require_output("tenant_id"),
            ).apply(
                lambda args: {
                    "18-azure-openai-config.yaml": render_yaml(
                        {
                            "AZURE_OPENAI_CLIENT_ID": args["identities"]["mitxonline"][
                                "client_id"
                            ],
                            "AZURE_OPENAI_TENANT_ID": args["tenant_id"],
                            "AZURE_OPENAI_ENDPOINT": args["accounts"]["mitxonline"][
                                "endpoint"
                            ],
                            "AZURE_OPENAI_API_VERSION": edxapp_config.get(
                                "azure_openai_api_version"
                            )
                            or "v1",
                            "AZURE_OPENAI_DEFAULT_DEPLOYMENT": edxapp_config.get(
                                "azure_openai_default_deployment"
                            )
                            or "gpt-5.2",
                        }
                    )
                }
            ),
        )

    return EdxappConfigMaps(
        general=general_config_map,
        interpolated=interpolated_config_map,
        cms_general=cms_general_config_map,
        cms_interpolated=cms_interpolated_config_map,
        lms_general=lms_general_config_map,
        lms_interpolated=lms_interpolated_config_map,
        waffle_flags_yaml=waffle_flags_yaml_config_map,
        ssh_known_hosts=ssh_known_hosts_config_map,
        settings_override=settings_override_config_map,
        azure_openai=azure_openai_config_map,
        general_config_name=general_config_name,
        interpolated_config_name=interpolated_config_name,
        cms_general_config_name=cms_general_config_name,
        cms_interpolated_config_name=cms_interpolated_config_name,
        lms_general_config_name=lms_general_config_name,
        lms_interpolated_config_name=lms_interpolated_config_name,
        waffle_flags_yaml_config_name=waffle_flags_yaml_config_name,
        ssh_known_hosts_config_name=ssh_known_hosts_config_name,
        settings_override_config_name=settings_override_config_name,
        azure_openai_config_name=azure_openai_config_name,
    )

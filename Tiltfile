# MIT Learn Stack — Local Development Entry Point
# Run: ./local-dev/scripts/start.sh (or tilt up --context local-dev)
# Docs: local-dev/README.md

# The app Tiltfiles start their live_update with initial_sync(). Tilt before
# 0.37.7 cancels that copy, without an error, when the synced files include a
# fall_back_on path (https://github.com/tilt-dev/tilt/pull/6823).
version_settings(constraint=">=0.37.7")

# Tilt applies to, and `tilt down` deletes from, the kubeconfig's current
# context unless --context overrides it. Its own guard stops only contexts it
# does not recognize as local: an orbstack or docker-desktop context passes it
# and would receive the stack, while every kubectl command here targets
# local-dev.
if k8s_context() != "local-dev":
    # k8s_context() is empty when no current context is set or the requested
    # context is not in the kubeconfig.
    fail(
        ("Tilt is pointed at kube context '%s', not 'local-dev'." % k8s_context()
         if k8s_context() else
         "Tilt has no usable kube context: none is set, or the one requested is not in your kubeconfig.") +
        "\n  Run ./local-dev/scripts/start.sh, or pass --context local-dev to tilt up / tilt down."
    )

# ---------------------------------------------------------------------------
# Developer configuration
# ---------------------------------------------------------------------------
config.define_string_list("enabled_apps", usage="Apps to run: mit-learn learn-ai mitxonline odl-video-service ocw-studio openedx micromasters gitlab ol-analytics-api. Add data-platform for the local data lake (RustFS, Gravitino, StarRocks).")
config.define_bool("per_app_databases", usage="Deploy isolated DB/Valkey per app namespace")
config.define_string_list("prebuilt_tags", usage="Published image tag to run for an app with no checkout, instead of latest, e.g. mit-learn=0.82.0 learn-ai=0.37.0")
config.define_string_list("lake_host_ports", usage="Host ports for the data-platform lake forwards, e.g. rustfs=9100 gravitino=9101 (defaults: starrocks=9030 gravitino=9001 rustfs=9000). Move one that another process on your machine already holds.")
config.define_string("disk_keep_tags", usage="Newest tilt-built image tags kept per repo by the disk janitor (default: 3). Overrides LOCAL_DEV_DISK_KEEP_TAGS env var.")
config.define_string("disk_buildcache_max_gb", usage="Docker build-cache size cap in GB (default: 10% of total disk; 0 disables). Overrides LOCAL_DEV_BUILDCACHE_MAX_GB env var.")

# The core stack's per-developer config lives in this gitignored file, which
# setup.sh creates from the committed example. It is recreated here before the
# moved-settings check below, whose fix is a `pulumi config set` on this file:
# run against a missing file, that would write one holding only the new key,
# without the example's encryptionsalt or APISIX keys.
core_stack_file = config.main_dir + "/local-dev/infra/core/Pulumi.local-dev.core.Dev.yaml"
_core_config_set = "pulumi -C local-dev/infra/core config set --stack local-dev.core.Dev"
if not os.path.exists(core_stack_file):
    local(["cp", core_stack_file + ".example", core_stack_file], quiet=True)
    # Added 2026-12-08; delete this warning after 2027-02-06. Git deletes the
    # file when you leave a commit that still tracked it, which happens once on
    # the pull that gitignores it and again on every return from an older
    # checkout. The second case silently discards the developer's settings.
    warn(("Created local-dev/infra/core/Pulumi.local-dev.core.Dev.yaml from its .example. "
          + "This is expected once, on your first Tilt run since 2026-12-08. "
          + "If you see it again, checking out an older commit deleted the file, and any log_retention_period "
          + "or keycloak_image you set there is back to its default; set it again, from the repository root, with:\n"
          + "  %s <key> <value>") % _core_config_set)

# tilt_config.json settings (and the environment variables that stood in for
# them) that moved elsewhere. Tilt refuses an unknown key with "specified
# unknown setting name" and no hint of where it went, and an environment
# variable nothing reads is silently ignored, so these fail here first with
# the command that sets the value in its new home. Each entry may be deleted
# 60 days after its date: until then it fires only for a developer who still
# sets the old name.
moved_settings = [
    # (date added, tilt_config.json key, environment variable, command that sets it now)
    ("2026-12-04", "log_retention_period", "LOCAL_DEV_LOG_RETENTION", _core_config_set + " log_retention_period"),
    ("2026-12-04", "keycloak_image", "LOCAL_DEV_KEYCLOAK_IMAGE", _core_config_set + " keycloak_image"),
]
_tilt_config = read_json(config.main_dir + "/tilt_config.json", {})
_moved_errors = []
for _added, _key, _env, _set_cmd in moved_settings:
    _json_value = _tilt_config.get(_key)
    _env_value = os.environ.get(_env)
    _sources = []
    if _json_value != None:
        _sources.append("tilt_config.json's " + _key)
    if _env_value != None:
        _sources.append("the " + _env + " environment variable")
    if not _sources:
        continue
    _error = "%s moved to the core Pulumi stack's config. Remove %s" % (_key, " and ".join(_sources))
    # The value that took effect: a non-empty tilt_config.json value won over
    # the environment variable.
    _value = _json_value or _env_value
    if _value:
        _error += ", then run, from the repository root:\n  %s '%s'" % (_set_cmd, _value)
    _moved_errors.append(_error + "\n")
if _moved_errors:
    fail("".join(_moved_errors))

cfg = config.parse()

# ocw-studio is deliberately absent from this default. It brings a privileged
# Concourse worker along with it, which is a lot of machine for a developer
# who is not working on OCW — add it to enabled_apps in tilt_config.json to
# switch it on. (The object store it also needs already runs for mit-learn.)
# Split each entry on commas, because the Pulumi stacks split
# LOCAL_DEV_ENABLED_APPS on commas. Without this, `--enabled_apps a,b` is one
# entry here (loading no app Tiltfile) but two apps to Pulumi.
enabled_apps = [
    app.strip()
    for entry in cfg.get("enabled_apps", ["mit-learn", "learn-ai", "mitxonline", "odl-video-service"])
    for app in entry.split(",")
    if app.strip()
]
per_app_databases = cfg.get("per_app_databases", False)

# An included Tiltfile shares no variables with this one, so an app that
# configures itself differently when another is enabled reads the list here.
os.putenv("LOCAL_DEV_ENABLED_APPS", ",".join(enabled_apps))
# A Pulumi-rendered app's apply (mitxonline, learn-ai) runs its migrate Job
# inside `pulumi up`, which Tilt's 30 s default cuts off on a first apply.
# update_settings is session-wide, and Tilt copies this timeout into every
# Kubernetes resource's apply spec, so it is set whatever the selection. When
# it followed the selection, selecting the first of those apps or dropping the
# last changed every resource's definition, and Tilt rebuilt every image. For
# other resources the longer limit only delays the error from a hung apply.
# mitxonline's migrations from an empty database took 5m19s on a new cluster.
update_settings(k8s_upsert_timeout_secs=900)

# Every service hostname, CORS origin, APISIX route, and Keycloak redirect URI
# derives from this value, the same one local-dev/tiltlib.star substitutes into
# app manifests.
load("./local-dev/tiltlib.star", "current_root_domain")
root_domain = current_root_domain()

# The TLS certificate covers only this domain, so an unresolvable hostname means
# nothing the stack serves is reachable. DNS and /etc/hosts both satisfy this.
_probe_host = "sso.ol." + root_domain
if str(local(
    "python3 -c 'import socket,sys; socket.getaddrinfo(sys.argv[1], None)' %s >/dev/null 2>&1 && echo ok || echo missing" % _probe_host,
    quiet=True, echo_off=True,
)).strip() != "ok":
    fail(
        ("%s does not resolve, so nothing in the stack will be reachable.\n" +
         "  LOCAL_DEV_ROOT_DOMAIN is currently '%s'.\n" +
         "  Fix by either:\n" +
         "    - running ./local-dev/scripts/setup.sh (adds 127.0.0.1 entries to /etc/hosts), or\n" +
         "    - pointing DNS for *.%s at this host, or\n" +
         "    - unsetting LOCAL_DEV_ROOT_DOMAIN to use the mit.test default.")
        % (_probe_host, root_domain, root_domain)
    )

# Parse prebuilt_tags list (["app=tag", ...]) into a lookup dict.
prebuilt_tags = {}
for _kv in cfg.get("prebuilt_tags", []):
    _key, _, _tag = _kv.partition("=")
    if not (_key and _tag) or "=" in _tag:
        fail('prebuilt_tags: expected "app=tag", got "%s"' % _kv)
    prebuilt_tags[_key] = _tag

# Workspace root: directory that contains ol-infrastructure and sibling app repos.
# Override with MITOL_WORKSPACE_ROOT environment variable.
workspace_root = os.environ.get("MITOL_WORKSPACE_ROOT", config.main_dir + "/..")

# ---------------------------------------------------------------------------
# Disk management
#
# Every image store bounds itself with retention config owned by the
# component that enforces it (details in the "Disk Management" section of
# local-dev/README.md):
#   - disk-janitor (below): newest-N retention for tilt-built image tags in
#     the local Docker daemon, plus a build-cache size cap.
#   - zot registry: enforces its own retention + GC declaratively
#     (local-dev/cluster/zot-config.json).
#   - kubelet image GC: node containerd stores, thresholds in
#     local-dev/cluster/k3d-config.yaml.
#   - prune-docker (below): manual break-glass full cleanup.
# ---------------------------------------------------------------------------

# Tilt's own pruner, kept as a backstop only — disk-janitor (below) is
# authoritative for tilt-built images in the local daemon. keep_recent is
# derived from the same knob as the janitor so the two policies on that store
# can't disagree (a lower keep_recent would silently cap disk_keep_tags).
disk_keep_tags = int(cfg.get("disk_keep_tags") or os.environ.get("LOCAL_DEV_DISK_KEEP_TAGS", "") or "3")
docker_prune_settings(
    disable=False,
    max_age_mins=720,     # 12h — the janitor handles day-to-day retention
    num_builds=5,         # also prune every 5 image builds
    keep_recent=disk_keep_tags,
)

local_resource(
    "disk-janitor",
    serve_cmd="./local-dev/scripts/disk-janitor.sh",
    deps=["./local-dev/scripts/disk-janitor.sh"],
    serve_env={
        "JANITOR_KEEP_TAGS": str(disk_keep_tags),
        "JANITOR_BUILDCACHE_MAX_GB": cfg.get("disk_buildcache_max_gb") or os.environ.get("LOCAL_DEV_BUILDCACHE_MAX_GB", ""),
    },
    labels=["infra"],
)

# Break-glass full cleanup (Tilt UI button, or `tilt trigger prune-docker`).
# The janitor should make this unnecessary; expect image re-pulls and full
# rebuilds after running it.
local_resource(
    "prune-docker",
    cmd="./local-dev/scripts/prune-docker.sh",
    labels=["infra"],
    trigger_mode=TRIGGER_MODE_MANUAL,
    auto_init=False,
)

# ---------------------------------------------------------------------------
# Application registry
#
# seed_commands: list of shell commands run via `kubectl exec` into the web
# pod after the deployment is healthy.  Each entry is a dict with:
#   - label: short name shown in Tilt UI
#   - cmd:   shell command to exec inside the pod
#   - host_env (optional): {NAME: host command}; each command runs on the host
#     first, a failure stops the seed, and its output reaches cmd as env NAME
#   - resource_deps (optional): resources to wait for besides the deployment
# All seed resources are TRIGGER_MODE_MANUAL — they never run automatically.
# ---------------------------------------------------------------------------
APPS = [
    {
        "name": "mit-learn",
        "dir": "mit-learn",
        "namespace": "mit-learn",
        "deploy_name": "mitlearn-webapp",
        "images": {
            "mit-learn": "mitodl/mit-learn-app",
            "mit-learn-nextjs": "mitodl/mit-learn-nextjs-app",
        },
        "tiltfile": "./local-dev/apps/mit-learn/Tiltfile",
        "tiltfile_frontend": "./local-dev/apps/mit-learn-nextjs/Tiltfile",
        # Seeding commands; executed inside the web pod via `kubectl exec`.
        # bootstrap runs automatically on first deploy (see apps/mit-learn/Tiltfile);
        # the entries here are optional / on-demand enrichment tasks.
        "seed_commands": [
            {
                "label": "seed-mit-learn-fixtures",
                "description": "Load core fixtures: platforms, schools, departments, offered_by",
                "cmd": "python manage.py loaddata platforms schools departments offered_by",
            },
            {
                "label": "seed-mit-learn-qdrant",
                "description": "Create Qdrant vector-search collections",
                "cmd": "python manage.py create_qdrant_collections",
            },
            {
                "label": "seed-mit-learn-opensearch",
                "description": "Recreate OpenSearch index from scratch",
                # --all is required: without an index selector the command just
                # prints "Must select at least one index to update" and no-ops.
                "cmd": "python manage.py recreate_index --all",
            },
            {
                "label": "seed-mit-learn-ocw",
                "description": "Backpopulate OCW learning resources (network access required)",
                "cmd": "python manage.py backpopulate_ocw_data",
            },
            {
                "label": "seed-mit-learn-mitxonline",
                "description": "Backpopulate MITx Online resources",
                "cmd": "python manage.py backpopulate_mitxonline_data",
            },
            {
                "label": "seed-mit-learn-featured-lists",
                # dev/rc-only command. Prereqs: offeror channels
                # (backpopulate_resource_channels), published courses per
                # offeror, and at least one user (author of the learning path).
                "description": "Create dev-only featured lists per offeror channel",
                "cmd": "python manage.py populate_featured_lists",
            },
        ],
    },
    {
        "name": "learn-ai",
        "dir": "learn-ai",
        "namespace": "learn-ai",
        "deploy_name": "learn-ai-app",
        "images": {"learn-ai": "mitodl/learn-ai-app"},
        "tiltfile": "./local-dev/apps/learn-ai/Tiltfile",
        "seed_commands": [
            {
                "label": "seed-learn-ai-checkpoints",
                "description": "Backpopulate tutor checkpoints from Open edX",
                "cmd": "python manage.py backpopulate_tutor_checkpoints",
            },
            {
                "label": "seed-learn-ai-superuser",
                "description": "Make admin@ol.test a superuser, for /admin/ on ai.learn",
                # learn-ai finds gateway users by global_id (the Keycloak user
                # id) and creates them unprivileged, so the row gets
                # admin@ol.test's id, resolved on the host, and its first login
                # finds it. Run after that login, it promotes the existing row.
                # is_active too: learn-ai's User defaults it to False, and the
                # admin site turns away inactive staff.
                "cmd": (
                    "python manage.py shell -c " +
                    "'import os; " +
                    "from django.contrib.auth import get_user_model; " +
                    "U = get_user_model(); " +
                    "u, created = U.objects.get_or_create(" +
                    "global_id=os.environ[\"ADMIN_GLOBAL_ID\"], " +
                    "defaults={\"username\": \"admin@ol.test\", " +
                    "\"email\": \"admin@ol.test\", \"name\": \"Admin\"}); " +
                    "u.set_unusable_password(); " +
                    "u.is_active = True; u.is_staff = True; " +
                    "u.is_superuser = True; u.save(); " +
                    "print((\"created\" if created else \"promoted\"), u.email)'"
                ),
                "host_env": {
                    "ADMIN_GLOBAL_ID": "LOCAL_DEV_ROOT_DOMAIN={rd} {main}/local-dev/scripts/kc-user-id.sh admin@ol.test".format(
                        rd=root_domain, main=config.main_dir,
                    ),
                },
                "resource_deps": ["kc-seed-users"],
            },
        ],
    },
    {
        "name": "mitxonline",
        "dir": "mitxonline",
        "namespace": "mitxonline",
        "deploy_name": "mitxonline-app",
        "images": {"mitxonline": "mitodl/mitxonline-app"},
        "tiltfile": "./local-dev/apps/mitxonline/Tiltfile",
        "seed_commands": [
            {
                "label": "seed-mitxonline-instance",
                "description": "DEDP program with financial assistance, two courses with open runs and products, admin@ol.test superuser",
                # mitxonline's gateway backend finds users by global_id (the
                # Keycloak user id), so the superuser gets admin@ol.test's id,
                # resolved on the host, and its first login finds that row.
                # The command is in mitxonline from 8c00f07 (mitxonline#4205).
                "cmd": 'python manage.py seed_local_instance --superuser-email admin@ol.test --superuser-global-id "$ADMIN_GLOBAL_ID"',
                "host_env": {
                    "ADMIN_GLOBAL_ID": "LOCAL_DEV_ROOT_DOMAIN={rd} {main}/local-dev/scripts/kc-user-id.sh admin@ol.test".format(
                        rd=root_domain, main=config.main_dir,
                    ),
                },
                "resource_deps": ["kc-seed-users"],
            },
            {
                "label": "seed-mitxonline-course-data",
                "description": "Populate test course data from courses.json",
                "cmd": "python manage.py populate_course_data",
            },
            {
                "label": "seed-mitxonline-income-thresholds",
                "description": "Load country income thresholds for financial assistance",
                "cmd": "python manage.py load_country_income_thresholds flexiblepricing/fixtures/country_income_threshold_data.json",
            },
        ],
    },
    {
        "name": "odl-video-service",
        "dir": "odl-video-service",
        "namespace": "odl-video-service",
        "deploy_name": "odlvideo-webapp",
        "images": {"odl-video-service": "mitodl/odl-video-service-app"},
        "tiltfile": "./local-dev/apps/odl-video-service/Tiltfile",
        "seed_commands": [
            {
                "label": "seed-ovs-presets",
                "description": "Create video encoding presets",
                "cmd": "python manage.py createpresets",
            },
        ],
    },
    {
        # Open edX, composed from the lehrer repo rather than built here — its
        # Tiltfile calls lehrer's setup() and passes this cluster's topology.
        # Off by default: the platform image build is long enough that it should
        # be opted into, with `tilt up -- --enabled_apps mit-learn,openedx`.
        "name": "openedx",
        "dir": "openedx",
        "namespace": "openedx",
        "deploy_name": "lms",
        "tiltfile": "./local-dev/apps/openedx/Tiltfile",
    },
    {
        "name": "ocw-studio",
        "dir": "ocw-studio",
        "namespace": "ocw-studio",
        "deploy_name": "ocwstudio-webapp",
        "images": {"ocw-studio": "mitodl/ocw-studio-app"},
        "tiltfile": "./local-dev/apps/ocw-studio/Tiltfile",
        "seed_commands": [
            {
                "label": "seed-ocw-studio-superuser",
                # Create-or-promote rather than createsuperuser: signing in
                # through Keycloak before seeding already created this user by
                # email, and createsuperuser then fails on the unique email
                # with no way out short of exec'ing in. No password is set;
                # login goes through Keycloak.
                "description": "Create or promote the admin@ol.test superuser",
                "cmd": (
                    "python manage.py shell -c " +
                    "'from django.contrib.auth import get_user_model; " +
                    "U = get_user_model(); " +
                    "u, created = U.objects.get_or_create(" +
                    "email=\"admin@ol.test\", " +
                    "defaults={\"username\": \"admin@ol.test\", \"name\": \"Admin\"}); " +
                    "u.is_staff = True; u.is_superuser = True; u.save(); " +
                    "print((\"created\" if created else \"promoted\"), u.email)'"
                ),
            },
            {
                "label": "seed-ocw-studio-groups",
                "description": "Create the global site permission groups",
                "cmd": "python manage.py backpopulate_groups",
            },
            {
                "label": "seed-ocw-studio-starters",
                "description": (
                    "Import site starters from ocw-hugo-projects" +
                    " (network access required)"
                ),
                "cmd": (
                    "python manage.py import_website_starters" +
                    " https://github.com/mitodl/ocw-hugo-projects"
                ),
            },
            {
                "label": "seed-ocw-studio-theme-pipeline",
                "description": (
                    "Create the Concourse pipeline that builds ocw-hugo-themes" +
                    " assets; run it before publishing any site"
                ),
                "cmd": "python manage.py upsert_theme_assets_pipeline",
            },
        ],
    },
    {
        # Off by default, and the heaviest thing here by some margin. It
        # exists so ocw-studio's GitLab content-sync backend has somewhere to
        # push to without an external server. See the GitLab section of
        # local-dev/README.md for what it costs to run.
        "name": "gitlab",
        "dir": "gitlab",
        "namespace": "gitlab",
        "deploy_name": "gitlab",
        "tiltfile": "./local-dev/apps/gitlab/Tiltfile",
    },
    {
        # Off by default: it exists so the data platform's micromasters dlt
        # source has a local database to read, which most developers do not
        # need running.
        "name": "micromasters",
        "dir": "micromasters",
        "namespace": "micromasters",
        "deploy_name": "micromasters-webapp",
        "images": {"micromasters": "mitodl/micromasters-app"},
        "tiltfile": "./local-dev/apps/micromasters/Tiltfile",
        "seed_commands": [
            {
                "label": "seed-micromasters-superuser",
                # Learner login needs edX or MITx Online OAuth credentials the
                # tracked config does not ship, so this password login at
                # /admin/ is the only way in by default.
                "description": "Create or reset the admin superuser (admin / admin, log in at /admin/)",
                "cmd": (
                    "python manage.py shell -c " +
                    "'from django.contrib.auth import get_user_model; " +
                    "U = get_user_model(); " +
                    "u, created = U.objects.get_or_create(" +
                    "username=\"admin\", " +
                    "defaults={\"email\": \"admin@ol.test\"}); " +
                    "u.is_staff = True; u.is_superuser = True; " +
                    "u.set_password(\"admin\"); u.save(); " +
                    "print((\"created\" if created else \"reset\"), u.username)'"
                ),
            },
            {
                "label": "seed-micromasters-data",
                "description": (
                    "Load the seed programs, course runs and learners, then" +
                    " rebuild the search index (needs micromasters-celery)"
                ),
                "cmd": "python manage.py seed_db",
            },
            {
                "label": "seed-micromasters-opensearch",
                "description": "Recreate the OpenSearch indices (needs micromasters-celery)",
                "cmd": "python manage.py recreate_index",
            },
        ],
    },
    {
        # Off by default. Serves MIT Learn's org analytics dashboard from the
        # data-platform lake, so it needs data-platform and mitxonline enabled
        # too. See "ol-analytics-api" in local-dev/README.md.
        "name": "ol-analytics-api",
        "dir": "ol-analytics-api",
        "namespace": "ol-analytics-api",
        # The Deployment the program renders, and the Tilt resource that applies it.
        "deploy_name": "ol-analytics-api-app",
        "images": {"ol-analytics-api": "mitodl/ol-analytics-api-app"},
        "tiltfile": "./local-dev/apps/ol-analytics-api/Tiltfile",
    },
]

# ---------------------------------------------------------------------------
# Published image tags
#
# An app with no sibling checkout runs its published image, which the
# manifests reference as :latest. A prebuilt_tags entry runs that release
# instead. The result reaches k8s_yaml_local through the environment because
# include() takes no arguments.
# ---------------------------------------------------------------------------
_app_images = {}
for _app in APPS:
    _app_images.update(_app.get("images", {}))

_unknown_tags = [k for k in prebuilt_tags if k not in _app_images]
if _unknown_tags:
    fail(
        "prebuilt_tags: no app image is named %s. Known names: %s"
        % (", ".join(_unknown_tags), ", ".join(sorted(_app_images.keys())))
    )

prebuilt_image_tags = {}
for _app in [a for a in APPS if a["name"] in enabled_apps]:
    if os.path.exists(os.path.join(workspace_root, _app["dir"], ".git")):
        continue
    for _key, _image in _app.get("images", {}).items():
        if _key in prebuilt_tags:
            prebuilt_image_tags[_image] = prebuilt_tags[_key]
            print("[%s] no checkout, running %s:%s" % (_key, _image, prebuilt_tags[_key]))
os.putenv("LOCAL_DEV_PREBUILT_IMAGE_TAGS", encode_json(prebuilt_image_tags))

# ---------------------------------------------------------------------------
# Host address
#
# How a pod reaches a process on this machine. Asked of Docker rather than
# derived from the k3d bridge, because the bridge gateway is the Docker VM's
# gateway under Docker Desktop and does not reach the machine there.
# Registered with CoreDNS as host.k3d.internal by the core stack: k3d defines
# that name itself, but only at cluster creation, and both places it writes it
# are regenerated without it when the node container or k3s restarts.
# ---------------------------------------------------------------------------
host_gateway = str(local(
    "docker run --rm --add-host=hostgw:host-gateway " +
    "alpine:3 getent hosts hostgw | awk '{print $1}'",
    quiet=True,
    echo_off=True,
)).strip()

# ---------------------------------------------------------------------------
# Shared infrastructure (Pulumi stacks)
# ---------------------------------------------------------------------------

# Pulumi's Python host asks for a plugin for every pulumi-* package in the
# repository's virtualenv, which holds the providers of every deployed stack.
# Pulumi downloads the missing ones before the program runs, so each provider
# Renovate bumped on main cost the next Tilt start its binary (AWS, Azure Native
# and GCP alone are about 1.7 GB), although these programs only use Kubernetes
# and Keycloak. The Pulumi stacks below run with automatic plugin acquisition
# off, after pulumi-plugins.py installs the plugins each one does use.
pulumi_plugins = "uv run --project {root} python {root}/local-dev/scripts/pulumi-plugins.py".format(root=config.main_dir)

# Core stack (operators, foundational services, Keycloak instance)
local_resource(
    "local-infra-core",
    # Tilt sets FORCE_COLOR=1 for local commands. Pulumi's Python host runs
    # `uv export` and parses its stdout as TOML, and uv honours FORCE_COLOR
    # even when piped, so the ANSI escapes break the parse ("TOML files cannot
    # contain control characters: '0x1b'"). Unset it for the Pulumi run.
    #
    # A run that dies mid-update (Tilt stopped or killed, a crash) leaves its
    # lock file behind, and every later refresh and up fails with "the stack
    # is currently locked". pulumi-clear-stale-lock.sh removes only locks
    # whose process is gone.
    cmd="bash -c 'unset FORCE_COLOR CLICOLOR_FORCE; pulumi stack init local-dev.core.Dev 2>/dev/null; {plugins} local-dev.core.Dev pulumi_kubernetes && {clear} {locks} && pulumi refresh --yes --skip-preview --stack local-dev.core.Dev && pulumi up --yes --skip-preview --logtostderr --stack local-dev.core.Dev'".format(plugins=pulumi_plugins, clear="{}/local-dev/scripts/pulumi-clear-stale-lock.sh".format(config.main_dir), locks="{}/local-dev/infra/.pulumi/.pulumi/locks/organization/ol-local-dev-core/local-dev.core.Dev".format(config.main_dir)),
    env={
        "LOCAL_DEV_ROOT_DOMAIN": root_domain,
        # Gates the per-app resources added since enabled_apps existed (the
        # ocw-studio namespace/databases, the RustFS object store and the
        # data-platform lake). The four original apps are still provisioned
        # unconditionally.
        "LOCAL_DEV_ENABLED_APPS": ",".join(enabled_apps),
        "LOCAL_DEV_HOST_GATEWAY": host_gateway,
        "PULUMI_CONFIG_PASSPHRASE": "",
        "PULUMI_DISABLE_AUTOMATIC_PLUGIN_ACQUISITION": "true",
    },
    dir="./local-dev/infra/core",
    deps=[
        "./local-dev/infra/modules",
        "./local-dev/infra/core/__main__.py",
        # local_dev.ca and local_dev.program (the root CA and its issuer).
        "./local-dev/lib",
        # A `pulumi config set` (kc-theme-image.sh's among them) re-applies.
        core_stack_file,
        "./local-dev/scripts/pulumi-plugins.py",
        "./local-dev/scripts/pulumi-clear-stale-lock.sh",
        # APISIX's values, Gateway and global rule come from the deployed
        # definition and the shared APISIX component it builds on.
        "./src/ol_infrastructure/infrastructure/aws/eks/apisix_definition.py",
        "./src/ol_infrastructure/infrastructure/aws/eks/error_pages",
        "./src/ol_infrastructure/components/services/apisix.py",
        "./src/ol_infrastructure/components/services/files",
        "./src/bridge/lib/constants.py",
        "./src/bridge/lib/magic_numbers.py",
    ],
    labels=["infra"],
)

# Apps infrastructure stack (databases, Keycloak realm) — depends on core.
#
# The Keycloak provider talks to the realm over the public ingress, so we wait
# for Keycloak's admin REST API to be ready before running `pulumi up`.
# Gating on the OIDC discovery endpoint alone is insufficient: discovery comes
# up well before the admin API can service writes, so the provider's
# POST /admin/realms races into the warm-up window and times out
# ("context deadline exceeded"). The script below proves the admin API is
# serving (admin token + authenticated GET /admin/realms) before we proceed.
#
# `--refresh` reconciles state against the live cluster before applying. State
# lives in this checkout and outlives the cluster, so a cluster replaced without
# teardown.sh leaves Pulumi believing the olapps realm exists; it then skips the
# realm and fails on the first child that has to look one up, reporting a
# missing `client_id` on an unrelated b2b client. Behind the readiness gate and
# `--parallel 1` the refresh costs a few seconds.
#
# `--parallel 1` serialises the apply for the same reason. The Keycloak provider
# talks to the admin API over the public ingress (host -> k3d LB -> APISIX ->
# Keycloak), and Pulumi otherwise creates independent realm resources
# concurrently. That burst of simultaneous admin calls overwhelms the ingress
# path (even while Keycloak itself is idle) and a batch of them trip
# "context deadline exceeded" together. Serialising keeps one admin request in
# flight at a time, which the path handles comfortably.
#
# `--run-program` makes the refresh use the Keycloak provider settings the
# program computes now. Without it, refresh uses the ones recorded in state,
# so after a root-domain change every resource fails to refresh against the
# old hostname before the new URL can be applied.
#
# pulumi-up-retry.sh runs the apply a second time when the first fails. A realm
# create that times out on a fresh cluster still lands in Keycloak, and the
# second run adopts it; without the retry the resource stays red, and
# kc-seed-users and every app wait on it until someone retriggers it by hand.
#
# REQUESTS_CA_BUNDLE is how the SCIM remote-provider resource trusts the mkcert
# root that signs sso.ol.<domain>; it is the one resource here that calls
# Keycloak from Python rather than through pulumi_keycloak. Set unconditionally
# and pointed at a file write-ca-bundle.sh creates in the command below, rather
# than at one setup.sh may or may not have left behind: this env is computed when
# the Tiltfile loads, so a file that appears later is not picked up until the
# next reload, and `tilt trigger local-infra-apps` alone would keep failing.
apps_infra_env = {
    # Gates the per-app Keycloak clients whose k8s Secrets land in a namespace
    # the core stack only creates on demand.
    "LOCAL_DEV_ENABLED_APPS": ",".join(enabled_apps),
    "REQUESTS_CA_BUNDLE": "{}/local-dev/certs/combined-ca.pem".format(config.main_dir),
    "PULUMI_DISABLE_AUTOMATIC_PLUGIN_ACQUISITION": "true",
}

local_resource(
    "local-infra-apps",
    # FORCE_COLOR is unset for the same reason as local-infra-core above.
    #
    # write-ca-bundle.sh runs first, and a failure there stops the build: without
    # the bundle every Keycloak call in the program fails, `--refresh` hits one
    # before the program runs, and requests reports a missing bundle as an
    # invalid path rather than as a cause.
    cmd="LOCAL_DEV_ROOT_DOMAIN={rd} PULUMI_CONFIG_PASSPHRASE='' bash -c 'unset FORCE_COLOR CLICOLOR_FORCE; {bundle} >/dev/null && {wait} sso.ol.{rd} && {{ pulumi stack init local-dev.apps-infra.Dev 2>/dev/null; {plugins} local-dev.apps-infra.Dev pulumi_kubernetes pulumi_keycloak && {retry} 2 {locks} --refresh --run-program --yes --skip-preview --parallel 1 --logtostderr --stack local-dev.apps-infra.Dev; }}'".format(rd=root_domain, plugins=pulumi_plugins, bundle="{}/local-dev/scripts/write-ca-bundle.sh".format(config.main_dir), wait="{}/local-dev/scripts/wait-for-keycloak-admin.sh".format(config.main_dir), retry="{}/local-dev/scripts/pulumi-up-retry.sh".format(config.main_dir), locks="{}/local-dev/infra/.pulumi/.pulumi/locks/organization/ol-local-dev-apps-infra/local-dev.apps-infra.Dev".format(config.main_dir)),
    env=apps_infra_env,
    dir="./local-dev/infra/apps_infra",
    deps=["./local-dev/infra/modules", "./local-dev/infra/apps_infra/__main__.py", "./src/ol_infrastructure/providers/keycloak_scim", "./local-dev/scripts/wait-for-keycloak-admin.sh", "./local-dev/scripts/write-ca-bundle.sh", "./local-dev/scripts/pulumi-up-retry.sh", "./local-dev/scripts/pulumi-clear-stale-lock.sh", "./local-dev/scripts/pulumi-plugins.py"],
    labels=["infra"],
    resource_deps=["local-infra-core"],
)

# data-platform has no entry in APPS: it is infrastructure the core stack
# deploys, with nothing to build. StarRocks speaks the MySQL protocol, which
# APISIX does not route, so a host-side dbt or mysql client reaches it through
# this forward. kubectl exits when the pod behind it goes away, hence the loop.
#
# The other two are for a host-side Iceberg writer, which is how ol-data-platform
# runs a dlt source into the lake (DLT_PROFILE=dev): it commits through the REST
# catalog and writes the files to RustFS itself.
#
# The host side of each is movable (lake_host_ports), because a forward whose
# port something else holds fails in its loop while a client on that port talks
# to the other process: an external MinIO on 9000 would take the lake's writes.
if "data-platform" in enabled_apps:
    lake_host_ports = {
        kv.split("=")[0]: kv.split("=")[1]
        for kv in cfg.get("lake_host_ports", [])
        if "=" in kv
    }
    for name, service, port in [
        ("starrocks-port-forward", "starrocks", 9030),
        ("iceberg-catalog-port-forward", "gravitino", 9001),
        ("lake-object-store-port-forward", "rustfs", 9000),
    ]:
        local_resource(
            name,
            serve_cmd="while true; do kubectl --context local-dev -n local-infra port-forward svc/{service} {host_port}:{port}; sleep 2; done".format(service=service, host_port=lake_host_ports.get(service, port), port=port),
            labels=["infra"],
            resource_deps=["local-infra-core"],
        )

# Seed the local-dev test users (admin / student / prof, password localdev123)
# into the olapps realm. Pulumi provisions the realm and OIDC clients, but the
# Keycloak provider does not manage individual users, so they are created by
# this idempotent script. It runs automatically after the realm is up so a
# fresh setup has working login credentials — without it, every login fails
# because no users exist.
local_resource(
    "kc-seed-users",
    cmd="LOCAL_DEV_ROOT_DOMAIN={rd} {script}".format(rd=root_domain, script="{}/local-dev/scripts/kc-seed-users.sh".format(config.main_dir)),
    deps=["./local-dev/scripts/kc-seed-users.sh", "./local-dev/scripts/kc-admin.sh"],
    labels=["infra"],
    resource_deps=["local-infra-apps"],
)

# Write the bearer tokens Keycloak authenticates its outbound SCIM pushes with
# into each app's database. The apps-infra stack configures the same values on
# the Keycloak side; the apps validate them as django-oauth-toolkit AccessToken
# rows, which exist only once something creates them. It execs into each app's
# web Deployment, so it waits for those resources; on a fresh `tilt up` it would
# otherwise run before either exists and fail. A Pulumi-rendered app's resource
# is ready when the apply finishes, before its pods are, so the script also
# waits for each rollout.
#
# Only the apps that receive SCIM need it, so it is skipped unless one is on.
scim_app_deploys = [
    a["deploy_name"]
    for a in APPS
    if a["name"] in ("mit-learn", "mitxonline") and a["name"] in enabled_apps
]
if scim_app_deploys:
    local_resource(
        "seed-scim-tokens",
        cmd="{}/local-dev/scripts/seed-scim-tokens.sh".format(config.main_dir),
        deps=["./local-dev/scripts/seed-scim-tokens.sh"],
        labels=["infra"],
        resource_deps=["kc-seed-users"] + scim_app_deploys,
    )

# Re-assert the realm's browser/first-broker-login flow bindings. The Keycloak
# provider resets them to built-in defaults whenever the keycloak.Realm resource
# is updated for an unrelated reason (see script comment) — Pulumi never
# reapplies the Bindings resource to fix it since its own inputs didn't change.
local_resource(
    "kc-fix-flow-bindings",
    cmd="LOCAL_DEV_ROOT_DOMAIN={rd} {script}".format(rd=root_domain, script="{}/local-dev/scripts/kc-fix-flow-bindings.sh".format(config.main_dir)),
    deps=["./local-dev/scripts/kc-fix-flow-bindings.sh", "./local-dev/scripts/kc-admin.sh"],
    labels=["infra"],
    resource_deps=["local-infra-apps"],
)

# Give the organization claim the deployed shape (a map carrying each
# organization's id rather than a list of aliases). Keycloak creates that scope
# itself, so Pulumi cannot hold its mapper; see the script comment.
local_resource(
    "kc-fix-org-claim",
    cmd="LOCAL_DEV_ROOT_DOMAIN={rd} {script}".format(rd=root_domain, script="{}/local-dev/scripts/kc-fix-org-claim.sh".format(config.main_dir)),
    deps=["./local-dev/scripts/kc-fix-org-claim.sh", "./local-dev/scripts/kc-admin.sh"],
    labels=["infra"],
    resource_deps=["local-infra-apps"],
)

# ---------------------------------------------------------------------------
# Per-app deployment + manual seed resources
# ---------------------------------------------------------------------------
for app in [a for a in APPS if a["name"] in enabled_apps]:
    if os.path.exists(app["tiltfile"]):
        include(app["tiltfile"])

    # Include frontend Tiltfile if defined and present (e.g., mit-learn Next.js)
    frontend_tiltfile = app.get("tiltfile_frontend", "")
    if frontend_tiltfile and os.path.exists(frontend_tiltfile):
        include(frontend_tiltfile)
    # Register one manual-trigger Tilt resource per seed command.
    # These are never auto-run; trigger them from the Tilt UI or with:
    #   tilt trigger <label>
    # or run a seed's cmd via:
    #   ./local-dev/scripts/seed.sh --app <app> --cmd "<cmd>"
    for seed in app.get("seed_commands", []):
        host_env = seed.get("host_env", {})
        # An assignment takes the exit status of its command substitution, so
        # NAME="$(host command)" && ... stops at a failed host command.
        exec_cmd = "".join(['{k}="$({v})" && '.format(k=k, v=v) for k, v in host_env.items()])
        if host_env:
            pod_env = "env " + "".join(['{k}="${k}" '.format(k=k) for k in host_env])
        else:
            pod_env = ""
        exec_cmd += "kubectl --context local-dev exec -n {ns} deploy/{deploy} -- {env}{cmd}".format(
            ns=app["namespace"],
            deploy=app["deploy_name"],
            env=pod_env,
            cmd=seed["cmd"],
        )
        local_resource(
            seed["label"],
            cmd=exec_cmd,
            resource_deps=[app["deploy_name"]] + seed.get("resource_deps", []),
            labels=["seed"],
            trigger_mode=TRIGGER_MODE_MANUAL,
            auto_init=False,
        )

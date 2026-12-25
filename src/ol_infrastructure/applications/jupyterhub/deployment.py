"""Function for provisioning a JupyterHub deployment
with values consistently derived from its name.
"""

from pathlib import Path

import pulumi_kubernetes as kubernetes
import pulumi_vault as vault
from pulumi import Config, ResourceOptions, StackReference

from bridge.lib.constants import (
    JUPYTERHUB_OIDC_VAULT_PATH,
    JUPYTERHUB_POST_LOGOUT_PATH,
    apisix_oidc_session_cookie_name,
)
from bridge.lib.magic_numbers import DEFAULT_POSTGRES_PORT
from bridge.lib.versions import JUPYTERHUB_CHART_VERSION
from ol_infrastructure.applications.jupyterhub.values import (
    get_prepuller_config_for_images,
)
from ol_infrastructure.components.aws.database import OLAmazonDB, OLPostgresDBConfig
from ol_infrastructure.components.aws.eks import OLEKSTrustRole
from ol_infrastructure.components.services.apisix import (
    OLApisixOIDCConfig,
    OLApisixOIDCResources,
    OLApisixOIDCVaultCredentials,
    OLApisixRoute,
    OLApisixRouteConfig,
    OLApisixSharedPlugins,
    OLApisixSharedPluginsConfig,
    oidc_gateway_pre_function_plugin,
    stale_session_cookie_cleanup_plugin,
)
from ol_infrastructure.components.services.cert_manager import (
    OLCertManagerCert,
    OLCertManagerCertConfig,
)
from ol_infrastructure.components.services.vault import (
    OLVaultDatabaseBackend,
    OLVaultK8SDynamicSecretConfig,
    OLVaultK8SResources,
    OLVaultK8SResourcesConfig,
    OLVaultK8SSecret,
    OLVaultPostgresDatabaseConfig,
    OLVaultRestartTarget,
)
from ol_infrastructure.lib.aws.eks_helper import irsa_service_account_annotations
from ol_infrastructure.lib.jupyterhub_config import (
    get_authenticator_config,
    proxy_ingress_from_gateway,
)
from ol_infrastructure.lib.ol_types import StackInfo
from ol_infrastructure.lib.stack_defaults import defaults
from ol_infrastructure.lib.vault import postgres_role_statements


def provision_jupyterhub_deployment(  # noqa: PLR0913
    stack_info: StackInfo,
    jupyterhub_deployment_config: Config,
    vault_config: Config,
    db_config: OLPostgresDBConfig,
    jupyterhub_db: OLAmazonDB,
    cluster_stack: StackReference,
    service_trust_role: OLEKSTrustRole,
    application_labels: dict[str, str],
    k8s_global_labels: dict[str, str],
    workload_labels: dict[str, dict[str, str]],
    extra_images: dict[str, dict[str, str]] | None = None,
    service_account_name: str | None = None,
) -> kubernetes.helm.v3.Release:
    base_name = jupyterhub_deployment_config["name"]
    domain_name = jupyterhub_deployment_config["domain"]
    namespace = jupyterhub_deployment_config["namespace"]
    env_name = f"{stack_info.name}"
    db_name_normalized = base_name.replace("-", "_")
    # The learner hub in Production ignores ?tag= and ?needs_gpu=; course
    # authors on the authoring hub still use them there.
    allow_image_override = jupyterhub_deployment_config.get(
        "allow_image_override", stack_info.env_suffix != "production"
    )
    # Set only on the tmp-authenticator hub, which fails to start without it.
    olapps_issuer = jupyterhub_deployment_config.get("olapps_issuer")
    # The name Fastly reaches APISIX by, once the deployment has a Fastly service.
    origin_domain = (
        jupyterhub_deployment_config["origin_domain"]
        if jupyterhub_deployment_config.get("fastly_enabled")
        else None
    )

    # Read configuration files from paths in deployment config
    menu_override_json = (
        Path(__file__)
        .parent.joinpath(jupyterhub_deployment_config["menu_override_file"])
        .read_text()
    )
    disabled_extensions_json = (
        Path(__file__)
        .parent.joinpath(jupyterhub_deployment_config["disabled_extension_file"])
        .read_text()
    )
    extra_config = (
        Path(__file__)
        .parent.joinpath(jupyterhub_deployment_config["extra_config_file"])
        .read_text()
    )
    vault_policy_hcl = (
        Path(__file__)
        .parent.joinpath(jupyterhub_deployment_config["vault_policy_file"])
        .read_text()
    )

    # Derive common configuration values
    apisix_ingress_class = (
        jupyterhub_deployment_config.get("apisix_ingress_class") or "apisix"
    )

    rds_defaults = defaults(stack_info)["rds"]
    rds_defaults["instance_size"] = (
        jupyterhub_deployment_config.get("db_instance_size")
        or rds_defaults["instance_size"]
    )
    rds_defaults["use_blue_green"] = False

    # Vault Policy
    vault_policy = vault.Policy(
        f"ol-{base_name}-vault-policy-{stack_info.env_suffix}",
        name=base_name,
        policy=vault_policy_hcl,
    )

    # Vault K8S Auth Backend Role
    vault_k8s_auth_backend_role = vault.kubernetes.AuthBackendRole(
        f"ol-{base_name}-vault-k8s-auth-backend-role-{stack_info.env_suffix}",
        role_name=base_name,
        backend=cluster_stack.require_output("vault_auth_endpoint"),
        bound_service_account_names=[f"{base_name}-vault"],
        bound_service_account_namespaces=[namespace],
        token_policies=[vault_policy.name],
    )

    # Vault K8S Resources
    vault_k8s_resources = OLVaultK8SResources(
        resource_config=OLVaultK8SResourcesConfig(
            application_name=base_name,
            namespace=namespace,
            labels=k8s_global_labels,
            vault_address=vault_config.require("address"),
            vault_auth_endpoint=cluster_stack.require_output("vault_auth_endpoint"),
            vault_auth_role_name=vault_k8s_auth_backend_role.role_name,
        ),
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=[vault_k8s_auth_backend_role],
        ),
    )
    vault_backend_config = OLVaultPostgresDatabaseConfig(
        db_name=db_config.db_name,
        mount_point=f"{db_config.engine}-{db_config.db_name}",
        db_admin_username=db_config.username,
        db_admin_password=db_config.password.get_secret_value(),
        db_host=jupyterhub_db.db_instance.address,
        role_statements=postgres_role_statements,
    )

    # Vault Database Backend
    app_vault_backend = OLVaultDatabaseBackend(
        vault_backend_config,
        opts=ResourceOptions(depends_on=[jupyterhub_db]),
    )

    # Dynamic Secret for Database Credentials
    creds_secret_name = f"{base_name}-db-creds"
    app_db_creds_dynamic_secret_config = OLVaultK8SDynamicSecretConfig(
        name=f"{base_name}-app-db-creds",
        dest_secret_labels=k8s_global_labels,
        dest_secret_name=creds_secret_name,
        exclude_raw=True,
        labels=k8s_global_labels,
        mount=app_vault_backend.db_mount.path,
        namespace=namespace,
        path="creds/app",
        templates={
            "DATABASE_URL": f'postgresql://{{{{ get .Secrets "username" }}}}'
            f':{{{{ get .Secrets "password" }}}}'
            f"@{db_config.instance_name}.cbnm7ajau6mi.us-east-1.rds.amazonaws.com:"
            f"{DEFAULT_POSTGRES_PORT}/{db_name_normalized}"
        },
        vaultauth=vault_k8s_resources.auth_name,
        # The hub reads DATABASE_URL from its environment, which is fixed at pod start.
        restart_targets=[OLVaultRestartTarget(kind="Deployment", name="hub")],
    )
    app_db_creds_dynamic_secret = OLVaultK8SSecret(
        f"{base_name}-app-db-creds-vaultdynamicsecret",
        resource_config=app_db_creds_dynamic_secret_config,
        opts=ResourceOptions(depends_on=app_vault_backend),
    )

    # APISIX Shared Plugins
    shared_plugins = OLApisixSharedPlugins(
        name=f"ol-{base_name}-external-service-apisix-plugins",
        plugin_config=OLApisixSharedPluginsConfig(
            application_name=base_name,
            resource_suffix="ol-shared-plugins",
            k8s_namespace=namespace,
            k8s_labels=application_labels,
            # JupyterHub serves its own UI, its API and every single-user server
            # from this one host, so all of its browser traffic is same-origin.
            # An empty list attaches no cors plugin at all.
            cors_allow_origins=[],
            enable_defaults=True,
            plugins=[
                # Evict the host-only cookie the OIDC resource below used to
                # set under lua-resty-session's default name.  No cookie_domains
                # here: this deployment's cookie was never scoped to a parent
                # domain, and the .learn.mit.edu entry that also reaches this
                # host belongs to mit-learn, which clears it from its own
                # routes.  Safe to delete once the old cookies have aged out.
                stale_session_cookie_cleanup_plugin(),
                # Two pre-openid-connect fixes, necessarily one plugin (APISIX
                # allows a single serverless-pre-function per config).  The
                # expired-authentication-session callbacks are the same ones
                # api.learn and mitxonline see, at this host's much smaller
                # volume (2/day).  The canonical-origin redirect matters more
                # here than anywhere else: nb.learn and authoring.nb.learn are
                # the two hosts Keycloak actually rejects today, 61 hits over
                # 7 days between them, because they take direct plain-HTTP
                # traffic that the `redirect` default plugin never gets to
                # upgrade.
                #
                # Only this deployment's own cookie: MIT Learn's .learn.mit.edu
                # session also reaches this host, but no route here reads it,
                # so its presence says nothing about whether this login can
                # succeed.
                oidc_gateway_pre_function_plugin(
                    session_cookie_names=[
                        apisix_oidc_session_cookie_name(
                            base_name, stack_info.env_suffix
                        )
                    ],
                ),
            ],
        ),
    )

    # Once the public name resolves to Fastly, APISIX needs no certificate for
    # it: Fastly connects with SNI <origin name>.  Nor could one renew, since
    # Fastly validates its own certificate with a CNAME at
    # _acme-challenge.<public name>, where cert-manager's DNS-01 needs a TXT
    # record.  That CNAME belongs to the Fastly TLS subscription, which stays
    # until fastly_enabled is false, so setting only fastly_cutover to false
    # sends learners to APISIX with no certificate that can ever issue.  Roll
    # back with fastly_enabled: false instead, and expect HTTPS errors on the
    # public name until this certificate issues.
    if not (origin_domain and jupyterhub_deployment_config.get("fastly_cutover")):
        OLCertManagerCert(
            f"ol-{base_name}-cert-manager-certificate-{stack_info.env_suffix}",
            cert_config=OLCertManagerCertConfig(
                application_name=base_name,
                k8s_namespace=namespace,
                k8s_labels=application_labels,
                create_apisixtls_resource=True,
                apisixtls_ingress_class=apisix_ingress_class,
                dest_secret_name=f"api-{base_name}-tls-pair",
                dns_names=[domain_name],
            ),
        )
    if origin_domain:
        # What Fastly verifies, so it has to keep renewing.
        OLCertManagerCert(
            f"ol-{base_name}-origin-cert-manager-certificate-{stack_info.env_suffix}",
            cert_config=OLCertManagerCertConfig(
                application_name=base_name,
                resource_suffix="origin-cert",
                k8s_namespace=namespace,
                k8s_labels=application_labels,
                create_apisixtls_resource=True,
                apisixtls_ingress_class=apisix_ingress_class,
                dest_secret_name=f"origin-{base_name}-tls-pair",
                dns_names=[origin_domain],
            ),
        )

    # OIDC Configuration
    # ol-k8s-apisix-olapisixoidcresources-ci
    oidc = OLApisixOIDCResources(
        f"ol-k8s-apisix-{base_name}-olapisixoidcresources-{stack_info.env_suffix}",
        oidc_config=OLApisixOIDCConfig(
            application_name=base_name,
            k8s_labels=application_labels,
            k8s_namespace=namespace,
            oidc_logout_path="hub/logout",
            oidc_post_logout_redirect_uri=(
                f"https://{domain_name}{JUPYTERHUB_POST_LOGOUT_PATH}"
            ),
            oidc_session_absolute_timeout=60 * 20160,
            # Named rather than left on lua-resty-session's default "session".
            # This host sits under .learn.mit.edu, so the browser also delivers
            # mit-learn's parent-domain session cookie here; while both were
            # called "session" the gateway was picking whichever of the two the
            # browser happened to send first.  Per deployment, since
            # nb. and authoring.nb. are separate hosts with separate logins.
            oidc_session_cookie_name=apisix_oidc_session_cookie_name(
                base_name,
                stack_info.env_suffix,
            ),
            oidc_session_idling_timeout=0,
            oidc_session_rolling_timeout=0,
            # The tmp authenticator reads only the access token (forwarded on
            # /hub/* below) and the shared-password one reads no gateway
            # headers, so the session keeps only access_token (with its
            # refresh token) and enc_id_token, which gateway
            # logout sends as id_token_hint.  Leaving out user and id_token
            # keeps them, and X-Userinfo/X-ID-Token, out of sessions created
            # after this change.  An authenticator that reads X-Userinfo
            # would need "user" back.
            oidc_session_contents={"access_token": True, "enc_id_token": True},
            oidc_use_session_secret=True,
            oidc_scope="openid email",
            # JupyterHub's own client (substructure/keycloak/jupyterhub.py), not
            # ol-mitlearn-client: neither hub shares the MIT Learn session, so
            # neither namespace needs that client's secret or session key.
            credentials=OLApisixOIDCVaultCredentials(
                mount="secret-operations",
                path=JUPYTERHUB_OIDC_VAULT_PATH,
                vaultauth=vault_k8s_resources.auth_name,
            ),
        ),
    )

    route_hosts = [domain_name, *([origin_domain] if origin_domain else [])]
    hub_routes = []
    if olapps_issuer:
        # The tmp authenticator reads the access token to tell olapps accounts
        # apart. Only /hub/* gets it: the rest goes to learners' notebook pods.
        hub_oidc_plugin = oidc.get_full_oidc_plugin_config(unauth_action="auth")
        hub_oidc_plugin["config"]["set_access_token_header"] = True
        hub_routes.append(
            OLApisixRouteConfig(
                route_name=f"{base_name}-hub",
                priority=1,
                shared_plugin_config_name=shared_plugins.resource_name,
                plugins=[hub_oidc_plugin],
                hosts=route_hosts,
                paths=["/hub/*"],
                backend_service_name="proxy-public",
                backend_service_port="http",
                websocket=True,
            )
        )

    # APISIX Route
    OLApisixRoute(
        name=f"ol-{base_name}-k8s-apisix-route-{stack_info.env_suffix}",
        k8s_namespace=namespace,
        k8s_labels=application_labels,
        ingress_class_name=apisix_ingress_class,
        route_configs=[
            *hub_routes,
            OLApisixRouteConfig(
                route_name=base_name,
                priority=0,
                shared_plugin_config_name=shared_plugins.resource_name,
                plugins=[
                    oidc.get_full_oidc_plugin_config(unauth_action="auth"),
                ],
                hosts=route_hosts,
                paths=["/*"],
                backend_service_name="proxy-public",
                backend_service_port="http",
                websocket=True,
            ),
        ],
        opts=ResourceOptions(
            delete_before_replace=True,
        ),
    )

    kubernetes.core.v1.ServiceAccount(
        f"jupyterhub-service-account-{namespace}-{stack_info.env_suffix}",
        metadata=kubernetes.meta.v1.ObjectMetaArgs(
            name=service_account_name,
            namespace=namespace,
            labels=k8s_global_labels,
            annotations=irsa_service_account_annotations(service_trust_role.role.arn),
        ),
        automount_service_account_token=False,
    )

    # JupyterHub Helm Release
    extra_images_list = extra_images or {}
    return kubernetes.helm.v3.Release(
        f"{base_name}-{env_name}-application-helm-release",
        kubernetes.helm.v3.ReleaseArgs(
            chart="jupyterhub",
            cleanup_on_fail=True,
            max_history=10,
            version=JUPYTERHUB_CHART_VERSION,
            namespace=namespace,
            repository_opts=kubernetes.helm.v3.RepositoryOptsArgs(
                repo="https://hub.jupyter.org/helm-chart/",
            ),
            name=base_name,
            skip_crds=False,
            values={
                "ingress": {
                    "enabled": False,
                },
                "cull": {
                    "enabled": True,
                    "every": 300,
                    "timeout": 900,
                    "maxAge": 14400,
                    "users": True,
                },
                "proxy": {
                    "labels": workload_labels["proxy"],
                    # Not NodePort: through the port on the proxy's own node, a
                    # caller arrives from that node's address, which the network
                    # policy always admits.
                    "service": {"type": "ClusterIP"},
                    "chp": {
                        "networkPolicy": proxy_ingress_from_gateway(),
                        "resources": {
                            "requests": {
                                "cpu": "100m",
                                "memory": "100Mi",
                            },
                            "limits": {
                                "cpu": "100m",
                                "memory": "100Mi",
                            },
                        },
                        "pdb": {"enabled": True},
                        "extraEnv": {
                            "NODE_OPTIONS": f"--max-http-header-size={32 * 1024}"
                        },
                    },
                },
                "scheduling": {
                    "podPriority": {"enabled": True},
                    "userPlaceholder": {
                        "enabled": True,
                        "labels": workload_labels["user_placeholder"],
                        "replicas": jupyterhub_deployment_config.get(
                            "user_placeholder_replicas"
                        )
                        or 4,
                    },
                    "userScheduler": {
                        "enabled": True,
                        "labels": workload_labels["user_scheduler"],
                        # The chart leaves this unbounded by default; our
                        # 128Mi cap was too tight for a scheduler whose
                        # informer caches scale with total cluster object
                        # count. A watch invalidation forcing a full relist
                        # of Pods/Nodes/etc. OOMKilled it in production.
                        "resources": {
                            "requests": {
                                "cpu": "100m",
                                "memory": "256Mi",
                            },
                            "limits": {
                                "memory": "512Mi",
                            },
                        },
                    },
                },
                "hub": {
                    "labels": workload_labels["hub"],
                    "db": {"type": "postgres"},
                    "extraEnv": [
                        {
                            "name": "DATABASE_URL",
                            "valueFrom": {
                                "secretKeyRef": {
                                    "name": creds_secret_name,
                                    "key": "DATABASE_URL",
                                }
                            },
                        },
                        # The tag and needs_gpu query parameters pick any image
                        # in the registry and a GPU node, for any logged-in user.
                        {
                            "name": "ALLOW_IMAGE_OVERRIDE",
                            "value": str(allow_image_override).lower(),
                        },
                        # The tmp authenticator checks the gateway's access token
                        # against this realm.
                        *(
                            [{"name": "OLAPPS_ISSUER", "value": olapps_issuer}]
                            if olapps_issuer
                            else []
                        ),
                    ],
                    "extraFiles": {
                        "mit_learn_svg": {
                            "mountPath": "/opt/mit_learn.svg",
                            "stringData": Path(__file__)
                            .parent.joinpath("mit_learn.svg")
                            .read_text(),
                        }
                    },
                    "extraConfig": {"dynamicImageConfig.py": extra_config},
                    "config": get_authenticator_config(
                        {
                            "authenticator_class": jupyterhub_deployment_config.get(
                                "authenticator_class"
                            ),
                            "admin_users": jupyterhub_deployment_config.get(
                                "admin_users"
                            )
                            or [],
                            "allowed_users": jupyterhub_deployment_config.get(
                                "allowed_users"
                            )
                            or [],
                            "shared_password": jupyterhub_deployment_config.get(
                                "shared_password"
                            ),
                            "keycloak_base_url": jupyterhub_deployment_config.get(
                                "keycloak_base_url"
                            ),
                            "keycloak_realm": jupyterhub_deployment_config.get(
                                "keycloak_realm"
                            ),
                            "login_service": jupyterhub_deployment_config.get(
                                "login_service"
                            ),
                            "username_claim": jupyterhub_deployment_config.get(
                                "username_claim"
                            ),
                        }
                    ),
                    "resources": {
                        "requests": {
                            "cpu": "100m",
                            "memory": "256Mi",
                        },
                        "limits": {
                            "memory": "256Mi",
                        },
                    },
                    "pdb": {"enabled": True},
                },
                "prePuller": get_prepuller_config_for_images(extra_images_list)
                | {"labels": workload_labels["pre_puller"]},
                "singleuser": {
                    "extraLabels": workload_labels["singleuser"],
                    "serviceAccountName": service_account_name,
                    "extraFiles": {
                        "menu_override": {
                            "mountPath": (
                                "/opt/conda/share/jupyter/lab/settings/overrides.json"
                            ),
                            "stringData": menu_override_json,
                        },
                        "disabled_extensions": {
                            "mountPath": (
                                "/home/jovyan/.jupyter/labconfig/page_config.json"
                            ),
                            "stringData": disabled_extensions_json,
                        },
                    },
                    "image": {
                        "name": "610119931565.dkr.ecr.us-east-1.amazonaws.com"
                        "/ol-course-notebooks",
                        "tag": "clustering_and_descriptive_ai",
                        "pullPolicy": "Always",
                    },
                    "extraTolerations": [
                        {
                            "key": "ol.mit.edu/gpu_node",
                            "operator": "Equal",
                            "value": "true",
                            "effect": "NoSchedule",
                        }
                    ],
                    # Notebooks run learner code. The course images build on
                    # docker-stacks, which installs sudo but grants it to no one,
                    # and run as uid 1000, so nothing needs setuid.
                    "allowPrivilegeEscalation": False,
                    "cmd": [
                        "jupyterhub-singleuser",
                    ],
                    "startTimeout": 600,
                    # The chart's default egress rules allow public internet
                    # and DNS but block private address ranges and the cloud
                    # metadata server, so notebook code can't reach in-VPC
                    # services that rely on network position for trust.
                    "networkPolicy": {
                        "enabled": True,
                    },
                    "memory": {
                        "limit": "4G",
                        "guarantee": "2G",
                    },
                    "cpu": {
                        "guarantee": 0.25,
                    },
                    "storage": {
                        "type": "none",
                    },
                    "extraEnv": {
                        "JUPYTERHUB_SINGLEUSER_APP": (
                            "jupyter_server.serverapp.ServerApp"
                        ),
                        "NOTEBOOK_BUCKET": jupyterhub_deployment_config.get(
                            "notebook_bucket", ""
                        ),
                    },
                    "cloudMetadata": {
                        "blockWithIptables": False,
                    },
                },
            },
            skip_await=False,
        ),
        # values carries the shared password. Marking the output secret
        # re-encrypts a plaintext copy already in state; preview still shows
        # which keys change and their new values, masking only the old ones.
        opts=ResourceOptions(
            delete_before_replace=True,
            depends_on=[app_db_creds_dynamic_secret],
            additional_secret_outputs=["values"],
        ),
    )

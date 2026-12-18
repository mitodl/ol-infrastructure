# renovate: datasource=docker depName=aws-cli packageName=amazon/aws-cli
AWS_CLI_VERSION = "2.43.6"
# renovate: datasource=github-releases depName=concourse packageName=concourse/concourse
CONCOURSE_VERSION = "8.3.4"  # (TMM 2026-03-06) - Pin to <8.1.0 because of some login bugs with stale state tokens
# renovate: datasource=github-releases depName=consul packageName=hashicorp/consul
CONSUL_VERSION = "2.1.1"
# renovate: datasource=github-releases depName=dagger packageName=dagger/dagger
DAGGER_VERSION = "v0.21.12"
# renovate: datasource=github-releases depName=keycloak packageName=keycloak/keycloak
KEYCLOAK_VERSION = "26.8.3"
# renovate: datasource=docker depName=leek packageName=kodhive/leek
LEEK_VERSION = "0.7.7"
# renovate: datasource=docker depName=meilisearch packageName=getmeili/meilisearch
MEILISEARCH_VERSION = "v1.60.1"
# renovate: datasource=helm depName=open-metadata packageName=openmetadata registryUrl=https://helm.open-metadata.org
OPEN_METADATA_VERSION = "2.1.1"
# renovate: datasource=docker depName=openapi-generator-cli packageName=openapitools/openapi-generator-cli
OPENAPI_GENERATOR_VERSION = "v7.28.0"
# renovate: datasource=github-releases depName=traefik packageName=traefik/traefik
TRAEFIK_VERSION = "3.8.2"
# renovate: datasource=docker depName=typesense packageName=typesense/typesense
TYPESENSE_VERSION = "30.2"
# renovate: datasource=github-releases depName=vault packageName=hashicorp/vault
VAULT_VERSION = "2.2.2"
# renovate: datasource=docker depName=vector packageName=timberio/vector
VECTOR_VERSION = "0.40.1"

# EKS Specific Versions
# renovate: datasource=helm depName=airbyte packageName=airbyte registryUrl=https://airbytehq.github.io/charts
AIRBYTE_CHART_VERSION = "2.6.0"
# renovate: datasource=helm depName=superset packageName=superset registryUrl=https://apache.github.io/superset
SUPERSET_CHART_VERSION = "0.23.1"
# renovate: datasource=helm depName=tika packageName=tika registryUrl=https://apache.jfrog.io/artifactory/tika
TIKA_CHART_VERSION = "3.2.2"
# The Stripe-written PayPal adapter, run unmodified from the vendor image
# (docs/plans/paypal-adapter-eks-deployment.md, P4). The pod pulls by digest so
# a re-pushed tag cannot change what runs in the payment path. The distinct
# marker routes these two lines to a dedicated Renovate manager that moves the
# tag and digest together; the generic manager would bump only the tag. These
# PRs never automerge: run `cosign verify` on the new digest before approving.
# The two assignments must stay adjacent and in this order for that manager.
# renovate-digest: datasource=docker depName=orchestration-adapters packageName=stripe/orchestration-adapters
PAYPAL_ADAPTER_VERSION = "2.5.0"
PAYPAL_ADAPTER_IMAGE_DIGEST = "sha256:6c1142f4cd5d004d07b533756fb31d541ad181da74ffa73e4d6321ad96491667"  # pragma: allowlist secret
# The Keycloak image local-dev runs by default (local-dev/infra/core) and the
# base local-dev/scripts/kc-theme-image.sh builds a theme image on. It follows
# the tag the Keycloak pipeline pushes on every build, so Renovate moves the
# digest when a build lands, which can be ahead of Production (that deploys
# through the CI, QA and Production gates). Hosted stacks take their digest from
# Concourse, not from here. The two assignments must stay adjacent and in this
# order for the renovate-digest manager.
# renovate-digest: datasource=docker depName=mitodl-keycloak packageName=mitodl/keycloak
LOCAL_DEV_KEYCLOAK_IMAGE_VERSION = "latest"
LOCAL_DEV_KEYCLOAK_IMAGE_DIGEST = "sha256:07f413ece04a425e343b00168fb0f1a14dfe746b6d1dfa0109636ac2202e11da"  # pragma: allowlist secret
# renovate: datasource=helm depName=apisix packageName=apisix registryUrl=https://apache.github.io/apisix-helm-chart
APISIX_CHART_VERSION = "3.1.0"
# renovate: datasource=helm depName=aws-load-balancer-controller packageName=aws-load-balancer-controller registryUrl=https://aws.github.io/eks-charts
AWS_LOAD_BALANCER_CONTROLLER_CHART_VERSION = "3.8.0"
# renovate: datasource=helm depName=aws-node-termination-handler packageName=aws-node-termination-handler registryUrl=https://aws.github.io/eks-charts
AWS_NODE_TERMINATION_HANDLER_CHART_VERSION = "0.27.2"
# renovate: datasource=helm depName=cert-manager packageName=cert-manager registryUrl=https://charts.jetstack.io
CERT_MANAGER_CHART_VERSION = "v1.21.3"
# renovate: datasource=helm depName=dagster packageName=dagster registryUrl=https://dagster-io.github.io/helm
DAGSTER_CHART_VERSION = "1.13.33"
# renovate: datasource=aws-eks-addon depName=aws-ebs-csi-driver versioning=aws-eks-addon
EBS_CSI_DRIVER_VERSION = "v1.66.0-eksbuild.1"
# renovate: datasource=aws-eks-addon depName=aws-efs-csi-driver versioning=aws-eks-addon
EFS_CSI_DRIVER_VERSION = "v3.4.2-eksbuild.1"
# renovate: datasource=helm depName=external-dns packageName=external-dns registryUrl=https://kubernetes-sigs.github.io/external-dns/
EXTERNAL_DNS_CHART_VERSION = "1.24.0"
# renovate: datasource=github-releases depName=gateway-api packageName=kubernetes-sigs/gateway-api
GATEWAY_API_VERSION = "v1.7.0"
# Every chart bump needs its entity-store upgrade SQL applied first; see
# docs/plans/gravitino-deployment-spec.md (P3). Do not merge a bump alone.
# renovate: datasource=docker depName=gravitino-helm packageName=apache/gravitino-helm
GRAVITINO_CHART_VERSION = "1.3.11"
# A minor bump of the server image moves with the chart's appVersion and the
# upgrade SQL, under the same rule as the chart above.
# renovate: datasource=docker depName=gravitino packageName=apache/gravitino
GRAVITINO_VERSION = "1.3.1"
# The schema SQL the stack copies out of the server image
# (scripts/postgresql/schema-<version>-postgresql.sql). Upstream names it for
# the minor release (the 1.3.1 image still ships schema-1.3.0-postgresql.sql
# and no upgrade script), so it is pinned apart from the image tag and has no
# Renovate marker. Move it by hand when the image crosses a minor version.
GRAVITINO_SCHEMA_VERSION = "1.3.0"
# renovate: datasource=docker depName=karpenter packageName=public.ecr.aws/karpenter/karpenter
KARPENTER_CHART_VERSION = "1.15.4"
# renovate: datasource=helm depName=keda packageName=keda registryUrl=https://kedacore.github.io/charts
KEDA_CHART_VERSION = "2.21.1"
# renovate: datasource=helm depName=kubewatch packageName=kubewatch registryUrl=https://robusta-charts.storage.googleapis.com
KUBEWATCH_CHART_VERSION = "3.5.0"
# renovate: datasource=helm depName=label-studio packageName=label-studio registryUrl=https://charts.heartex.com
LABEL_STUDIO_CHART_VERSION = "2.0.15"
# renovate: datasource=helm depName=meilisearch packageName=meilisearch registryUrl=https://meilisearch.github.io/meilisearch-kubernetes
MEILISEARCH_CHART_VERSION = "0.42.0"
# renovate: datasource=helm depName=opik packageName=opik registryUrl=https://comet-ml.github.io/opik
OPIK_CHART_VERSION = "2.4.11"
# renovate: datasource=helm depName=operator packageName=operator registryUrl=https://starrocks.github.io/starrocks-kubernetes-operator
STARROCKS_OPERATOR_CHART_VERSION = "1.11.8"
# renovate: datasource=helm depName=operator packageName=starrocks registryUrl=https://starrocks.github.io/starrocks-kubernetes-operator
STARROCKS_CHART_VERSION = "1.11.8"
# The FE entrypoint compiles applications/starrocks/files/CaFileTLSConfigurer.java
# against this image, which needs javac and Iceberg's TLSConfigurer in it.
# renovate: datasource=docker depName=starrocks packageName=starrocks/fe-ubuntu
STARROCKS_VERSION = "4.1.9"
# renovate: datasource=github-releases depName=starrocks-vault-plugin packageName=mitodl/vault-plugin-database-starrocks
VAULT_PLUGIN_STARROCKS_VERSION = "0.1.0"
# Checksum of that release's `vault-plugin-database-starrocks` asset, which
# files.download() verifies before Vault loads the plugin. No datasource can
# derive an asset checksum from a tag, so this cannot carry a marker and must be
# updated by hand in the same commit that moves the version above:
#   curl -sL https://github.com/mitodl/vault-plugin-database-starrocks/releases/download/v${VERSION}/SHA256SUMS
VAULT_PLUGIN_STARROCKS_SHA256 = "3a737897b3c37eb61cab0b6b2804bd711dde7d31b308cf325f88138c0a111955"  # pragma: allowlist secret
# Altinity ClickHouse Operator — released as tag "release-X.Y.Z" on GitHub
# renovate: datasource=github-releases depName=clickhouse-operator packageName=Altinity/clickhouse-operator
CLICKHOUSE_OPERATOR_VERSION = "release-0.27.4"
# Upstream supports a rolling upgrade only between versions less than a year or
# two LTS lines apart (24.8 -> 26.3 went through 25.8). A stack held on the
# previous line pins clickhouse:version; a stack rolling to a new line sets
# clickhouse:compatibility to the line it is leaving.
# renovate: datasource=docker depName=altinity/clickhouse-server packageName=altinity/clickhouse-server
CLICKHOUSE_SERVER_VERSION = "26.3.77.10001.altinitystable"
# renovate: datasource=docker depName=clickhouse/clickhouse-keeper packageName=clickhouse/clickhouse-keeper
CLICKHOUSE_KEEPER_VERSION = "26.11-alpine"
# renovate: datasource=helm depName=traefik packageName=traefik registryUrl=https://traefik.github.io/charts
TRAEFIK_CHART_VERSION = "43.3.0"
# renovate: datasource=helm depName=vantage-kubernetes-agent packageName=vantage-kubernetes-agent registryUrl=https://vantage-sh.github.io/helm-charts
VANTAGE_K8S_AGENT_CHART_VERSION = "1.10.4"
# renovate: datasource=helm depName=vault-secrets-operator packageName=vault-secrets-operator registryUrl=https://helm.releases.hashicorp.com
VAULT_SECRETS_OPERATOR_CHART_VERSION = "2.0.0"
# renovate: datasource=docker depName=nginx
NGINX_VERSION = "1.31.11"
# renovate: datasource=github-releases depName=prometheus-operator packageName=prometheus-operator/prometheus-operator
PROMETHEUS_OPERATOR_CRD_VERSION = "v0.96.0"
# renovate: datasource=github-tags depName=keycloak-k8s-resources packageName=keycloak/keycloak-k8s-resources
KEYCLOAK_OPERATOR_CRD_VERSION = "26.8.3"
# renovate: datasource=helm depName=jupyterhub packageName=jupyterhub registryUrl=https://hub.jupyter.org/helm-chart
JUPYTERHUB_CHART_VERSION = "4.5.0"
# renovate: datasource=github-releases depName=marimo-operator packageName=marimo-team/marimo-operator
MARIMO_OPERATOR_VERSION = "v0.3.0"
# Tags are YYYY.MM.DD.<run>.<attempt> from ol-data-platform's
# build_marimo_jupyterlab workflow. The custom manager's regex requires the
# marker to sit on the line directly above the assignment, so any explanation
# has to go above the marker.
# renovate: datasource=docker depName=marimo-jupyterlab packageName=ghcr.io/mitodl/marimo-jupyterlab
MARIMO_JUPYTERLAB_VERSION = "2026.12.11.620.1"
# The image published marimo apps run in (MarimoNotebook spec.image), from
# ol-data-platform's build_marimo_runtime workflow, tagged the same way.
# renovate: datasource=docker depName=marimo-runtime packageName=ghcr.io/mitodl/marimo-runtime
MARIMO_RUNTIME_VERSION = "2026.12.11.192.1"
# The JupyterHub service that publishes notebooks as MarimoNotebooks, from
# ol-data-platform's build_notebook_publisher workflow, tagged the same way.
# renovate: datasource=docker depName=notebook-publisher packageName=ghcr.io/mitodl/notebook-publisher
NOTEBOOK_PUBLISHER_VERSION = "2026.12.11.394.1"
# renovate: datasource=helm depName=k8s-monitoring packageName=k8s-monitoring registryUrl=https://grafana.github.io/helm-charts
GRAFANA_K8S_MONITORING_CHART_VERSION = "4.6.4"
# renovate: datasource=helm depName=loki packageName=loki registryUrl=https://grafana.github.io/helm-charts
LOKI_CHART_VERSION = "7.7.0"
# renovate: datasource=helm depName=mimir-distributed packageName=mimir-distributed registryUrl=https://grafana.github.io/helm-charts
MIMIR_DISTRIBUTED_CHART_VERSION = "6.2.3"
# renovate: datasource=docker depName=pdc-agent packageName=grafana/pdc-agent
PDC_AGENT_VERSION = "0.0.72"
# renovate: datasource=helm depName=dcgm-exporter packageName=dcgm-exporter registryUrl=https://nvidia.github.io/dcgm-exporter/helm-charts
NVIDIA_DCGM_EXPORTER_CHART_VERSION = "4.10.0"
# renovate: datasource=helm depName=nvidia-device-plugin packageName=nvidia-device-plugin registryUrl=https://nvidia.github.io/k8s-device-plugin
NVIDIA_K8S_DEVICE_PLUGIN_CHART_VERSION = "0.20.2"
# renovate: datasource=docker depName=pgbouncer packageName=ghcr.io/cloudnative-pg/pgbouncer
PGBOUNCER_VERSION = "1.26.1"
# Keep at >= v0.12.1: earlier releases report the reserve_pool metric incorrectly
# against PgBouncer >= 1.24, which is the version PGBOUNCER_VERSION pins.
# renovate: datasource=docker depName=pgbouncer-exporter packageName=quay.io/prometheuscommunity/pgbouncer-exporter
PGBOUNCER_EXPORTER_VERSION = "v0.12.1"
# renovate: datasource=docker depName=sql-exporter packageName=burningalchemist/sql_exporter
SQL_EXPORTER_VERSION = "0.25.0"
# renovate: datasource=github-releases depName=local-path-provisioner packageName=rancher/local-path-provisioner
LOCAL_PATH_PROVISIONER_CHART_VERSION = "0.0.39"
# renovate: datasource=github-releases depName=qdrant packageName=qdrant/qdrant
QDRANT_VERSION = "v1.20.4"
# renovate: datasource=helm depName=typesense-operator packageName=typesense-operator registryUrl=https://akyriako.github.io/typesense-operator
TYPESENSE_OPERATOR_CHART_VERSION = "0.4.2"
# renovate: datasource=helm depName=vertical-pod-autoscaler packageName=vertical-pod-autoscaler registryUrl=https://kubernetes.github.io/autoscaler
VPA_CHART_VERSION = "0.18.0"
# renovate: datasource=docker depName=toolhive-operator-crds packageName=ghcr.io/stacklok/toolhive/toolhive-operator-crds
TOOLHIVE_OPERATOR_CRDS_CHART_VERSION = "0.80.0"
# renovate: datasource=docker depName=toolhive-operator packageName=ghcr.io/stacklok/toolhive/toolhive-operator
TOOLHIVE_OPERATOR_CHART_VERSION = "0.80.0"
# renovate: datasource=docker depName=mcp-grafana packageName=grafana/mcp-grafana
MCP_GRAFANA_VERSION = "2.7.0"
# ToolHive-built npx wrapper image for the Sentry MCP server (getsentry/sentry-mcp
# self-hosted stdio mode). Tag tracks the dockyard build, not the upstream npm pkg.
# renovate: datasource=docker depName=sentry-mcp-server packageName=ghcr.io/stacklok/dockyard/npx/sentry-mcp-server
MCP_SENTRY_VERSION = "0.51.0"
# ToolHive-built npx wrapper image for the Context7 MCP server (upstash/context7
# stdio mode). Tag tracks the dockyard build, not the upstream npm pkg.
# renovate: datasource=docker depName=context7 packageName=ghcr.io/stacklok/dockyard/npx/context7
MCP_CONTEXT7_VERSION = "4.9.13"
# AWS's official SigV4 proxy image, the stdio bridge to the managed AWS MCP Server
# endpoint. Image tags track the PyPI package (mcp-proxy-for-aws) one-for-one.
# renovate: datasource=docker depName=mcp-proxy-for-aws packageName=public.ecr.aws/mcp-proxy-for-aws/mcp-proxy-for-aws
MCP_PROXY_FOR_AWS_VERSION = "2.0.1"

# Local-dev only (local-dev/infra). Deployed environments use a managed service
# or nothing in these places; everything local-dev shares with a deployed stack
# reads the deployed constant above instead.
# renovate: datasource=helm depName=cloudnative-pg packageName=cloudnative-pg registryUrl=https://cloudnative-pg.github.io/charts
CNPG_CHART_VERSION = "0.30.0"
# The local-pg Cluster's image. Without it the operator applies its own default,
# which moves with the chart above (17.2 under 0.23.0, 18.4 under 0.29.0), so a
# chart bump would give new clusters a different Postgres major from existing
# ones and pg-backup.sh dumps would stop restoring between them.
# renovate: datasource=docker depName=cnpg-postgresql packageName=ghcr.io/cloudnative-pg/postgresql
CNPG_POSTGRES_VERSION = "18.7-system-trixie"
# renovate: datasource=helm depName=opensearch packageName=opensearch registryUrl=https://opensearch-project.github.io/helm-charts
OPENSEARCH_CHART_VERSION = "3.11.0"
# Held to 7.2, the ElastiCache engine_version of every app local-dev runs, by
# the valkey/valkey packageRule in renovate.json5.
# renovate: datasource=docker depName=valkey packageName=valkey/valkey
VALKEY_VERSION = "7.2.17-alpine"
# renovate: datasource=docker depName=mailpit packageName=axllent/mailpit
MAILPIT_VERSION = "v1.35.1"
# renovate: datasource=docker depName=litellm packageName=ghcr.io/berriai/litellm
LITELLM_VERSION = "1.114.1"
# Keep this on a plain release tag. Renovate never proposes an update from a
# prerelease pin (a -rc.N suffix only matches the same suffix), and the same
# rule keeps it from proposing the -preview.N tags RustFS also publishes.
# renovate: datasource=docker depName=rustfs packageName=rustfs/rustfs
RUSTFS_VERSION = "1.0.7"
# renovate: datasource=docker depName=loki packageName=grafana/loki
LOKI_VERSION = "3.7.11"
# renovate: datasource=docker depName=mimir packageName=grafana/mimir
MIMIR_VERSION = "3.2.7"
# renovate: datasource=docker depName=alloy packageName=grafana/alloy
ALLOY_VERSION = "v1.23.0"
# renovate: datasource=docker depName=grafana packageName=grafana/grafana
GRAFANA_VERSION = "13.4.0"
# The -slim variant: no bundled local models. Embeddings come from Bedrock.
# renovate: datasource=docker depName=hindsight-api packageName=ghcr.io/vectorize-io/hindsight-api
HINDSIGHT_VERSION = "1.3.2-slim"
# The stock uv image the Hindsight forget job runs its locked script on.
# renovate: datasource=docker depName=uv packageName=ghcr.io/astral-sh/uv
UV_IMAGE_TAG = "0.13.15-python3.13-trixie-slim"

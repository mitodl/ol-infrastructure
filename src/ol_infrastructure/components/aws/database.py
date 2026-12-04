"""This module defines a Pulumi component resource for encapsulating our best practices
for building RDS instances.

This includes:

- Create a parameter group for the database
- Create and configure a backup policy
- Manage the root user password
- Create relevant security groups
- Create DB instance

"""

import json
from enum import StrEnum
from typing import cast

import pulumi
from pulumi_aws import iam, rds
from pulumi_aws.ec2 import SecurityGroup
from pydantic import (
    BaseModel,
    ConfigDict,
    PositiveInt,
    SecretStr,
    computed_field,
    conint,
    field_validator,
    model_validator,
)

from bridge.lib.magic_numbers import IAM_ROLE_NAME_PREFIX_MAX_LENGTH
from ol_infrastructure.components.aws.cloudwatch import (
    OLCloudWatchAlarmSimpleRDS,
    OLCloudWatchAlarmSimpleRDSConfig,
)
from ol_infrastructure.lib.aws.rds_helper import (
    DBInstanceTypes,
    db_engines,
    engine_major_version,
    get_rds_instance,
    is_minor_version_change,
    max_minor_version,
    parameter_group_family,
    turn_off_deletion_protection,
)
from ol_infrastructure.lib.ol_types import AWSBase

MAX_BACKUP_DAYS = 35
ONE_GIBIBYTE_BYTES = 2**30
MIN_FREE_STORAGE_ALARM_BYTES = 5 * ONE_GIBIBYTE_BYTES
FREE_STORAGE_ALARM_FRACTION = 0.05


class StorageType(StrEnum):
    """Container for constraining available selection of storage types."""

    magnetic = "standard"
    ssd = "gp3"
    performance = "io1"


class OLReplicaDBConfig(BaseModel):
    """Configuration object for defining configuration needed to create a read replica."""  # noqa: E501

    instance_size: str = DBInstanceTypes.medium
    storage_type: StorageType = StorageType.ssd
    public_access: bool = False
    security_groups: list[SecurityGroup] | None = None
    model_config = ConfigDict(arbitrary_types_allowed=True)


class OLDBConfig(AWSBase):
    """Configuration object for defining the interface to create an RDS instance with sane defaults."""  # noqa: E501

    engine: str
    engine_full_version: str | None = None
    engine_major_version: str | int | None = None
    backup_days: conint(ge=0, le=MAX_BACKUP_DAYS, strict=True) = 30  # type: ignore  # noqa: PGH003
    db_name: str  # The name of the database schema to create
    instance_name: str  # The name of the RDS instance
    instance_size: str = DBInstanceTypes.general_purpose_large.value
    # Set to allow for storage autoscaling. Default to 1 TB
    max_storage: PositiveInt | None = 1000
    monitoring_profile_name: str
    multi_az: bool = True
    parameter_overrides: list[dict[str, str | bool | int | float]]
    password: SecretStr
    port: PositiveInt
    prevent_delete: bool = True
    public_access: bool = False
    read_replica: OLReplicaDBConfig | None = None
    security_groups: list[SecurityGroup]
    storage: PositiveInt = 50
    storage_type: StorageType = StorageType.ssd
    # Provisioned IOPS for gp3 (3,000-16,000) or io1 (1,000-256,000).
    # gp3 baseline is 3,000 IOPS at no extra cost; provisioning above that
    # speeds up full-baseline snapshots (blue/green seeding, post-autoscale).
    iops: int | None = None
    # Provisioned throughput in MB/s for gp3 only (125-1,000 MB/s).
    # gp3 baseline is 125 MB/s; higher values shorten snapshot duration.
    storage_throughput: int | None = None
    subnet_group_name: str | pulumi.Output[str]
    take_final_snapshot: bool = True
    use_blue_green: bool = False
    blue_green_timeout_minutes: PositiveInt = 60 * 12
    username: str = "oldevops"  # The name of the admin user for the instance
    enable_iam_auth: bool = True
    # Enhanced Monitoring: OS-level metrics via an agent installed on the DB host.
    # Set to 0 to disable, or to 1/5/10/15/30/60 (seconds) to enable.
    enhanced_monitoring_interval: int = 0
    # IAM path for the Enhanced Monitoring role. None keeps the default "/",
    # which is where every existing monitoring role lives; IAM can't change a
    # role's path in place, so changing it replaces the role. The Concourse
    # infra worker can only create and delete roles under /ol-applications/,
    # /ol-data/ and /ol-infrastructure/, so a new stack it deploys needs one of
    # those.
    enhanced_monitoring_role_path: str | None = None
    # Performance Insights: visibility into database load broken down by wait events.
    performance_insights_enabled: bool = False
    # Retention period for Performance Insights data (days). Must be 7 or 731.
    performance_insights_retention_period: int = 7
    model_config = ConfigDict(arbitrary_types_allowed=True)

    @field_validator("enhanced_monitoring_interval")
    @classmethod
    def is_valid_monitoring_interval(cls, interval: int) -> int:
        """Validate that the enhanced monitoring interval is a supported value."""
        valid_intervals = (0, 1, 5, 10, 15, 30, 60)
        if interval not in valid_intervals:
            msg = (
                f"enhanced_monitoring_interval must be one of {valid_intervals}. "
                f"Got {interval}."
            )
            raise ValueError(msg)
        return interval

    @field_validator("performance_insights_retention_period")
    @classmethod
    def is_valid_pi_retention(cls, retention: int) -> int:
        """Validate that the Performance Insights retention period is supported."""
        valid_retentions = (7, 731)
        if retention not in valid_retentions:
            msg = (
                f"performance_insights_retention_period must be one of "
                f"{valid_retentions}. Got {retention}."
            )
            raise ValueError(msg)
        return retention

    @field_validator("engine")
    @classmethod
    def is_valid_engine(cls, engine: str) -> str:
        valid_engines = db_engines()
        if engine not in valid_engines:
            msg = "The specified DB engine is not a valid option in AWS."
            raise ValueError(msg)
        return engine

    @model_validator(mode="after")
    def engine_version_is_set(self):
        if all((self.engine_full_version, self.engine_major_version)):
            msg = (
                "Only one of 'engine_full_version' and 'engine_major-version' can "
                "be set at the same time. Please set one or the other depending on "
                "your preferred behavior."
            )
            raise ValueError(msg)
        if self.engine_full_version is None and self.engine_major_version is None:
            msg = (
                "You must specify either the major version or the full version of the "
                "database engine."
            )
            raise ValueError(msg)
        return self

    # @field_validator("engine_version")
    # @classmethod
    def is_valid_version(
        self, engine_version: str
    ) -> str:  # , info: ValidationInfo) -> str:
        engine = self.engine
        engines_map = db_engines()
        if engine_version not in engines_map.get(engine, []):
            msg = (
                f"The specified version of the {engine} engine is not supported in AWS."
            )
            raise ValueError(msg)
        return engine_version

    @field_validator("monitoring_profile_name")
    @classmethod
    def is_valid_monitoring_profile(cls, monitoring_profile_name: str) -> str:
        valid_monitoring_profile_names = ("production", "qa", "ci", "disabled")
        if monitoring_profile_name not in valid_monitoring_profile_names:
            msg = f"The specified monitoring profile: {monitoring_profile_name} is not valid."  # noqa: E501
            raise ValueError(msg)
        return monitoring_profile_name

    @computed_field  # type: ignore[prop-decorator]
    @property
    def engine_version(self) -> str:
        # engine_version_is_set guarantees a major version when no full version is set
        major_version = cast("str | int", self.engine_major_version)
        return self.is_valid_version(
            self.engine_full_version or max_minor_version(self.engine, major_version)
        )


class OLPostgresDBConfig(OLDBConfig):
    """Configuration container to specify settings specific to Postgres."""

    engine: str = "postgres"
    engine_major_version: str | int = "18"  # ty: ignore[incompatible-mutable-override]  # pydantic subclass narrows the field
    port: PositiveInt = 5432
    parameter_overrides: list[dict[str, str | bool | int | float]] = [  # noqa: RUF012
        {"name": "autovacuum", "value": 1},
        {"name": "client_encoding", "value": "UTF-8"},
        {"name": "rds.force_ssl", "value": 1},
        {
            "name": "rds.logical_replication",
            "value": 1,
            "apply_method": "pending-reboot",
        },
        # WAL settings for logical replication
        # max_wal_senders: Maximum concurrent WAL sender processes
        # Recommended: replicas + logical replication slots + 2.
        # 20 is a safe default for instances that use blue/green deployments or
        # read replicas; AWS will auto-raise the value if it proves too low.
        {"name": "max_wal_senders", "value": 20, "apply_method": "pending-reboot"},
        # max_replication_slots: Maximum replication slots
        # Each logical replication connection needs one slot
        {
            "name": "max_replication_slots",
            "value": 10,
            "apply_method": "pending-reboot",
        },
        {"name": "timezone", "value": "UTC"},
        {"name": "rds.blue_green_replication_type", "value": "logical"},
        # Log queries taking longer than 1 second (value is in milliseconds).
        # Set to -1 to disable, 0 to log all queries.
        {"name": "log_min_duration_statement", "value": 1000},
    ]


class OLMariaDBConfig(OLDBConfig):
    """Configuration container to specify settings specific to MariaDB."""

    engine: str = "mariadb"
    engine_major_version: str | int = "11.8"  # ty: ignore[incompatible-mutable-override]  # pydantic subclass narrows the field
    port: PositiveInt = 3306
    parameter_overrides: list[dict[str, str | bool | int | float]] = [  # noqa: RUF012
        {"name": "character_set_client", "value": "utf8mb4"},
        {"name": "character_set_connection", "value": "utf8mb4"},
        {"name": "character_set_database", "value": "utf8mb4"},
        {"name": "character_set_filesystem", "value": "utf8mb4"},
        {"name": "character_set_results", "value": "utf8mb4"},
        {"name": "character_set_server", "value": "utf8mb4"},
        {"name": "collation_connection", "value": "utf8mb4_unicode_ci"},
        {"name": "collation_server", "value": "utf8mb4_unicode_ci"},
        {"name": "time_zone", "value": "UTC"},
        # MariaDB 11.x uses log_slow_query / log_slow_query_time (not the MySQL-style
        # slow_query_log / long_query_time names).
        {"name": "log_slow_query", "value": 1},
        {"name": "log_slow_query_time", "value": 2},
        # Enable RDS Optimized Writes, which replaces the InnoDB doublewrite buffer with
        # a more efficient write path. Requires gp3/io1 storage (the default). This is a
        # static parameter and takes effect on the next restart (or blue/green cutover).
        {
            "name": "rds.optimized_writes",
            "value": "AUTO",
            "apply_method": "pending-reboot",
        },
    ]


class OLAmazonDB(pulumi.ComponentResource):
    """Create an RDS instance with sane defaults and manage associated resources."""

    def __init__(  # noqa: C901
        self, db_config: OLDBConfig, opts: pulumi.ResourceOptions | None = None
    ):
        """Create an RDS instance, parameter group, and optionally read replica.

        :param db_config: Configuration object for customizing the deployed database
            instance.
        :type db_config: OLDBConfig

        :param opts: Custom pulumi options to pass to child resources.
        :type opts: pulumi.ResourceOptions
        """
        super().__init__(
            "ol:infrastructure:aws:database:OLAmazonDB",
            db_config.instance_name,
            None,
            opts,
        )

        replica_options = resource_options = (opts or pulumi.ResourceOptions()).merge(
            pulumi.ResourceOptions(parent=self)
        )

        # In order to update the minor versions of an RDS instance with a read replica,
        # the replica has to be upgraded prior to the primary. This block of logic
        # allows us to introspect the state of the primary/replica version and apply the
        # changes to the replica first. This necessitates the program being applied
        # twice in order to update the patch release on the primary.
        primary_engine_version = replica_engine_version = db_config.engine_version
        primary_parameter_group_family = replica_parameter_group_family = (
            parameter_group_family(db_config.engine, db_config.engine_version)
        )
        current_db_state = get_rds_instance(db_config.instance_name)
        deletion_protection_for_primary = db_config.prevent_delete

        # Check if we should ignore minor version changes and rely on
        # auto_minor_version_upgrade. This only applies when the configured version is a
        # minor version ahead of the current version
        if current_db_state and current_db_state.get("EngineVersion"):
            current_version = current_db_state["EngineVersion"]
            if is_minor_version_change(current_version, db_config.engine_version):
                # Add ignore_changes for engine_version to let
                # auto_minor_version_upgrade handle it
                resource_options = pulumi.ResourceOptions.merge(
                    resource_options,
                    pulumi.ResourceOptions(ignore_changes=["engine_version"]),
                )
                replica_options = pulumi.ResourceOptions.merge(
                    replica_options,
                    pulumi.ResourceOptions(ignore_changes=["engine_version"]),
                )

        # Create an IAM role for Enhanced Monitoring when a non-zero interval is set.
        # This role allows the RDS service to publish OS-level metrics to CloudWatch.
        enhanced_monitoring_role_arn = None
        if db_config.enhanced_monitoring_interval > 0:
            enhanced_monitoring_role = iam.Role(
                f"{db_config.instance_name}-enhanced-monitoring-role",
                assume_role_policy=json.dumps(
                    {
                        "Version": "2012-10-17",
                        "Statement": [
                            {
                                "Effect": "Allow",
                                "Principal": {
                                    "Service": "monitoring.rds.amazonaws.com"
                                },
                                "Action": "sts:AssumeRole",
                            }
                        ],
                    }
                ),
                name_prefix=f"{db_config.instance_name}-rds-enhanced-monitoring-"[
                    :IAM_ROLE_NAME_PREFIX_MAX_LENGTH
                ],
                path=db_config.enhanced_monitoring_role_path,
                tags=db_config.tags,
                opts=resource_options,
            )
            iam.RolePolicyAttachment(
                f"{db_config.instance_name}-enhanced-monitoring-policy",
                role=enhanced_monitoring_role.name,
                policy_arn=(
                    "arn:aws:iam::aws:policy/service-role/"
                    "AmazonRDSEnhancedMonitoringRole"
                ),
                opts=resource_options,
            )
            enhanced_monitoring_role_arn = enhanced_monitoring_role.arn

        # Determine whether the enhanced monitoring role ARN is being added, removed, or
        # replaced. enhanced_monitoring_role_arn is a pulumi.Output[str] and cannot be
        # compared synchronously, so we derive the expected IAM role name prefix from
        # the instance name and compare it against the role name embedded in the current
        # MonitoringRoleArn from AWS. If the current role name does not start with the
        # expected prefix the role is different and a blue/green update is needed.
        expected_monitoring_role_prefix = (
            f"{db_config.instance_name}-rds-enhanced-monitoring-"[
                :IAM_ROLE_NAME_PREFIX_MAX_LENGTH
            ]
        )
        current_monitoring_arn = (
            current_db_state.get("MonitoringRoleArn", "") if current_db_state else ""
        )
        monitoring_role_arn_changed = (
            enhanced_monitoring_role_arn is not None
        ) != bool(current_monitoring_arn) or (
            enhanced_monitoring_role_arn is not None
            and bool(current_monitoring_arn)
            and not current_monitoring_arn.split("/")[-1].startswith(
                expected_monitoring_role_prefix
            )
        )

        # There are a handful of cases that will trigger a blue/green update when that
        # is enabled. Those include:
        # - DB Engine Version: Upgrading or downgrading the major or minor version of
        #   your database engine (e.g., changing from PostgreSQL 14 to 15).
        # - DB Instance Class: Modifying the compute and memory capacity of your
        #   instance.
        # - Storage Configuration: Changing the allocated storage size or storage type
        #   (e.g., from gp2 to gp3).
        # - DB Parameter Group: Applying changes to database parameters that require a
        #   restart or are not dynamically applied.
        # - Option Group: Modifying options associated with your database instance.
        # - Multi-AZ Configuration: Enabling or disabling Multi-AZ for your instance.

        # If the current state of the database differs from the configured values for
        # those attributes it will result in starting a blue/green update. In those
        # cases the deletion protection should be disabled, as this will prevent the
        # blue/green deployment from being cleaned up by Pulumi when it is complete. The
        # ResourceOptions will also need to be updated to increase the timeouts to allow
        # for successful completion of the blue/green update process. Currently it is
        # timing out at 1 hour, so we should likely allow for up to at least 3 hours
        # before timing out, with a configurable parameter for the maximum timeout.
        if (
            db_config.use_blue_green
            and current_db_state
            and any(
                (
                    (
                        db_config.engine_version
                        != current_db_state.get("EngineVersion")
                        and not is_minor_version_change(
                            current_version, db_config.engine_version
                        )
                    ),
                    db_config.multi_az != current_db_state.get("MultiAZ"),
                    db_config.storage_type != current_db_state.get("StorageType"),
                    db_config.instance_size != current_db_state.get("DBInstanceClass"),
                    monitoring_role_arn_changed,
                )
            )
        ):
            db_instance_identifier = current_db_state["DBInstanceIdentifier"]
            turn_off_deletion_protection(
                db_instance_identifier,
                currently_protected=bool(current_db_state.get("DeletionProtection")),
            )
            deletion_protection_for_primary = False
            custom_timeouts = pulumi.CustomTimeouts(
                create=f"{db_config.blue_green_timeout_minutes}m",
                update=f"{db_config.blue_green_timeout_minutes}m",
                delete=f"{db_config.blue_green_timeout_minutes}m",
            )
            resource_options = pulumi.ResourceOptions.merge(
                resource_options,
                pulumi.ResourceOptions(custom_timeouts=custom_timeouts),
            )
            replica_options = pulumi.ResourceOptions.merge(
                resource_options,
                pulumi.ResourceOptions(
                    ignore_changes=["engineVersion", "parameterGroupName"]
                ),
            )

        if db_config.read_replica:
            replica_identifier = f"{db_config.instance_name}-replica"
            current_replica_state = get_rds_instance(replica_identifier)
            if (
                current_db_state
                and current_replica_state
                and db_config.engine_version
                not in (
                    current_db_state["EngineVersion"],
                    current_replica_state["EngineVersion"],
                )
                and engine_major_version(db_config.engine_version)
                == engine_major_version(current_db_state["EngineVersion"])
                and not db_config.use_blue_green
            ):
                # Keep the primary engine version pinned while the replica is upgraded
                # first.
                primary_engine_version = current_db_state["EngineVersion"]
                primary_parameter_group_family = parameter_group_family(
                    db_config.engine, primary_engine_version
                )

        if db_config.read_replica and db_config.engine == "postgres":
            # Necessary to allow for long-running sync queries from the replica
            # https://docs.airbyte.com/integrations/sources/postgres/#sync-data-from-postgres-hot-standby-server
            # (TMM 2022-11-02)
            db_config.parameter_overrides.append(
                {"name": "hot_standby_feedback", "value": 1}
            )

        self.parameter_group = primary_parameter_group = rds.ParameterGroup(
            f"{db_config.instance_name}-{db_config.engine}-parameter-group",
            family=primary_parameter_group_family,
            opts=resource_options,
            name_prefix=f"{db_config.instance_name}-{db_config.engine}-",
            tags=db_config.tags,
            parameters=db_config.parameter_overrides,
        )

        # Only pass the retention period when Performance Insights is enabled.
        pi_retention_period = (
            db_config.performance_insights_retention_period
            if db_config.performance_insights_enabled
            else None
        )

        self.db_instance = rds.Instance(
            f"{db_config.instance_name}-{db_config.engine}-instance",
            allocated_storage=db_config.storage,
            allow_major_version_upgrade=True,
            auto_minor_version_upgrade=True,
            apply_immediately=True,
            backup_retention_period=db_config.backup_days,
            blue_green_update={"enabled": db_config.use_blue_green},
            copy_tags_to_snapshot=True,
            db_name=db_config.db_name,
            db_subnet_group_name=db_config.subnet_group_name,
            deletion_protection=deletion_protection_for_primary,
            engine=db_config.engine,
            engine_version=primary_engine_version,
            iam_database_authentication_enabled=db_config.enable_iam_auth,
            final_snapshot_identifier=(
                f"{db_config.instance_name}-{db_config.engine}-final-snapshot"
            ),
            identifier=db_config.instance_name,
            instance_class=db_config.instance_size,
            max_allocated_storage=db_config.max_storage,
            monitoring_interval=db_config.enhanced_monitoring_interval,
            monitoring_role_arn=enhanced_monitoring_role_arn,
            multi_az=db_config.multi_az,
            opts=resource_options,
            parameter_group_name=primary_parameter_group.name,
            password=db_config.password.get_secret_value(),
            performance_insights_enabled=db_config.performance_insights_enabled,
            performance_insights_retention_period=pi_retention_period,
            port=db_config.port,
            publicly_accessible=db_config.public_access,
            skip_final_snapshot=not db_config.take_final_snapshot,
            storage_encrypted=True,
            storage_throughput=db_config.storage_throughput,
            storage_type=db_config.storage_type.value,
            iops=db_config.iops,
            tags=db_config.tags,
            username=db_config.username,
            vpc_security_group_ids=[group.id for group in db_config.security_groups],
        )

        component_outputs = {
            "parameter_group": self.parameter_group,
            "rds_instance": self.db_instance,
        }

        if db_config.read_replica:
            if primary_parameter_group_family != replica_parameter_group_family:
                replica_parameter_group = rds.ParameterGroup(
                    f"{db_config.instance_name}-{db_config.engine}-replica-parameter-group",
                    family=replica_parameter_group_family,
                    opts=resource_options,
                    name_prefix=f"{db_config.instance_name}-{db_config.engine}-replica-",
                    tags=db_config.tags,
                    parameters=db_config.parameter_overrides,
                )
            else:
                replica_parameter_group = self.parameter_group
            self.db_replica = rds.Instance(
                f"{db_config.instance_name}-{db_config.engine}-replica",
                allow_major_version_upgrade=True,
                apply_immediately=True,
                auto_minor_version_upgrade=True,
                engine_version=replica_engine_version,
                identifier=replica_identifier,
                instance_class=db_config.read_replica.instance_size,
                kms_key_id=self.db_instance.kms_key_id,
                max_allocated_storage=db_config.max_storage,
                monitoring_interval=db_config.enhanced_monitoring_interval,
                monitoring_role_arn=enhanced_monitoring_role_arn,
                opts=replica_options,
                parameter_group_name=replica_parameter_group.name,
                performance_insights_enabled=db_config.performance_insights_enabled,
                performance_insights_retention_period=pi_retention_period,
                publicly_accessible=db_config.read_replica.public_access,
                replicate_source_db=self.db_instance.identifier,
                skip_final_snapshot=True,
                storage_encrypted=True,
                storage_type=db_config.read_replica.storage_type.value,
                tags=db_config.tags,
                vpc_security_group_ids=[
                    group.id
                    for group in db_config.read_replica.security_groups
                    or db_config.security_groups
                ],
            )
            component_outputs["rds_replica"] = self.db_replica

        self.register_outputs(component_outputs)

        if db_config.monitoring_profile_name:
            self._create_alarms(db_config)

    def _create_alarms(self, db_config: OLDBConfig) -> None:
        monitoring_profile = self._get_default_monitoring_profile(
            db_config.monitoring_profile_name, db_config.storage
        )
        for alarm_name, alarm_args in monitoring_profile.items():
            alarm_config = OLCloudWatchAlarmSimpleRDSConfig(
                database_identifier=db_config.instance_name,
                name=f"{db_config.instance_name}-{alarm_name}-OLCloudWatchAlarmSimpleRDSConfig",
                tags=db_config.tags,
                **alarm_args,
            )
            OLCloudWatchAlarmSimpleRDS(alarm_config=alarm_config)
        # A replica has its own volume and max_allocated_storage, and replays every
        # write the primary takes, so it can fill independently. Only the storage
        # alarm applies: CPU and latency on a replica track whatever analytics reads
        # are running, not the health of the application.
        if db_config.read_replica and "FreeStorageSpace" in monitoring_profile:
            replica_identifier = f"{db_config.instance_name}-replica"
            OLCloudWatchAlarmSimpleRDS(
                alarm_config=OLCloudWatchAlarmSimpleRDSConfig(
                    database_identifier=replica_identifier,
                    name=f"{replica_identifier}-FreeStorageSpace-OLCloudWatchAlarmSimpleRDSConfig",
                    tags=db_config.tags,
                    **monitoring_profile["FreeStorageSpace"],
                )
            )

    def _get_default_monitoring_profile(self, profile_name: str, storage_gb: int):
        if profile_name == "disabled":
            return {}
        # Allocated storage never drops below the configured size, and autoscaling
        # grows the volume once free space falls to 10% of it. Free space under 5%
        # of the configured size therefore means autoscaling can't keep up: it has
        # hit max_storage, is waiting out its cooldown, or the volume is filling
        # faster than it can grow. A flat 5 GiB alone fired 30 minutes after
        # edxapp-db-mitx-production (1500 GiB) went storage-full on 2026-11-23.
        free_storage_threshold_bytes = max(
            MIN_FREE_STORAGE_ALARM_BYTES,
            int(storage_gb * ONE_GIBIBYTE_BYTES * FREE_STORAGE_ALARM_FRACTION),
        )
        global_profiles = {
            "CPUUtilization": {
                "comparison_operator": "GreaterThanThreshold",
                "description": "RDS - Extended High CPU Utilization",
                "datapoints_to_alarm": 6,
                "level": "warning",
                "period": 300,  # 5 minutes
                "evaluation_periods": 6,  # 30 minutes
                "metric_name": "CPUUtilization",
                "threshold": 90,  # percent
                "unit": "Percent",
            },
            "FreeStorageSpace": {
                "comparison_operator": "LessThanThreshold",
                "description": "RDS - Low Disk Space Remaining",
                "datapoints_to_alarm": 6,
                "level": "warning",
                "period": 300,  # 5 minutes
                "evaluation_periods": 6,  # 30 minutes
                "metric_name": "FreeStorageSpace",
                "threshold": free_storage_threshold_bytes,
                "unit": "Bytes",
            },
            "WriteLatency": {
                "comparison_operator": "GreaterThanThreshold",
                "description": "RDS - High Write Latency",
                "datapoints_to_alarm": 6,
                "level": "warning",
                "period": 300,  # 5 minutes
                "evaluation_periods": 6,  # 30 minutes
                "metric_name": "WriteLatency",
                "threshold": 0.100,  # 100 milliseconds
            },
            "ReadLatency": {
                "comparison_operator": "GreaterThanThreshold",
                "description": "RDS - High Read Latency",
                "datapoints_to_alarm": 2,
                "level": "warning",
                "period": 300,  # 5 minutes
                "evaluation_periods": 2,  # 10 minutes
                "metric_name": "ReadLatency",
                "threshold": 0.020,  # 20 milliseconds
            },
        }

        ci_profiles = {
            alarm_name: {
                **alarm_args,
                "enabled": False,
            }
            for alarm_name, alarm_args in global_profiles.items()
        }

        monitoring_profiles = {
            "ci": ci_profiles,
            "qa": {},
            "production": {
                # There was an EBSIOBalance% alarm here, at < 75% for 2 periods. It
                # was removed because it could not fire, on any database we run.
                #
                # EBSIOBalance% reports how much of a burst-credit bucket is left, and
                # only volume types that have such a bucket ever deplete it. Every one
                # of the 74 RDS instances in us-east-1 is gp3, which has provisioned
                # IOPS and no burst bucket, so the metric is emitted but pinned. Across
                # 30 days and 720 hourly samples the MINIMUM is 99.0 on all seven
                # databases sampled -- ol-etl-db-production, ol-mitlearn-db-production,
                # edxapp-db-mitx-production, keycloak-production,
                # ol-superset-db-production, micromasters-production-app-db and
                # odl-video-service-production. Against a threshold of 75 that is not a
                # quiet alarm, it is an arithmetically impossible one, and all 19 of the
                # alarms this created sat in OK permanently.
                #
                # A constant being reported back as though it were a measurement is the
                # same failure the Dagster pool investigation turned up in CloudWatch
                # DatabaseConnections, which min_pool_size pinned to a flat 900. Both
                # look like healthy signal until you check whether the number can move.
                #
                # This leaves gp3 IO saturation uncovered. The metrics that would cover
                # it are ReadIOPS/WriteIOPS against provisioned IOPS and
                # ReadThroughput/WriteThroughput against provisioned throughput, both
                # per instance -- so a house-wide threshold needs those ratios checked
                # across every database on this profile first. DiskQueueDepth below is
                # the partial stand-in until then: it measures the queue that IO
                # saturation produces, without knowing what the ceiling is.
                "DiskQueueDepth": {
                    "comparison_operator": "GreaterThanThreshold",
                    "description": "RDS - Disk Queue Depth - Requests waiting",
                    "datapoints_to_alarm": 2,
                    "level": "warning",
                    "period": 300,  # 5 minutes
                    "evaluation_periods": 2,  # 10 minutes
                    "metric_name": "DiskQueueDepth",
                    "threshold": 10,  # requests
                },
            },
        }
        return {
            **global_profiles,
            **(monitoring_profiles[profile_name]),
        }

from enum import Enum

from bridge.settings.openedx.types import (
    DeploymentEnvRelease,
    EnvRelease,
    OpenEdxApplicationVersion,
    OpenEdxDeploymentName,
    OpenEdxSupportedRelease,
)


class OpenLearningOpenEdxDeployment(Enum):
    mitx = DeploymentEnvRelease(
        deployment_name="mitx",
        env_release_map=[
            # Residential environments track master across all stages.
            EnvRelease("CI", OpenEdxSupportedRelease["master"]),
            EnvRelease("QA", OpenEdxSupportedRelease["master"]),
            EnvRelease("Production", OpenEdxSupportedRelease["master"]),
        ],
    )
    mitx_staging = DeploymentEnvRelease(
        deployment_name="mitx-staging",
        env_release_map=[
            # Residential environments track master across all stages.
            EnvRelease("CI", OpenEdxSupportedRelease["master"]),
            EnvRelease("QA", OpenEdxSupportedRelease["master"]),
            EnvRelease("Production", OpenEdxSupportedRelease["master"]),
        ],
    )
    mitxonline = DeploymentEnvRelease(
        deployment_name="mitxonline",
        env_release_map=[
            EnvRelease("CI", OpenEdxSupportedRelease["master"]),
            EnvRelease("QA", OpenEdxSupportedRelease["master"]),
            EnvRelease("Production", OpenEdxSupportedRelease["master"]),
        ],
    )
    xpro = DeploymentEnvRelease(
        deployment_name="xpro",
        env_release_map=[
            EnvRelease("CI", OpenEdxSupportedRelease["verawood"]),
            EnvRelease("QA", OpenEdxSupportedRelease["verawood"]),
            EnvRelease("Production", OpenEdxSupportedRelease["verawood"]),
        ],
    )

    @classmethod
    def get_item(cls, key: OpenEdxDeploymentName) -> DeploymentEnvRelease:
        deployment_name_map = {
            "mitx": cls.mitx,
            "mitx-staging": cls.mitx_staging,
            "mitxonline": cls.mitxonline,
            "xpro": cls.xpro,
        }
        try:
            deployment = cls[key]
        except KeyError:
            deployment = deployment_name_map[key]
        return deployment.value


ReleaseMap: dict[
    str,
    dict[OpenEdxDeploymentName, list[OpenEdxApplicationVersion]],
] = {
    "ulmo": {
        "xpro": [
            OpenEdxApplicationVersion(
                application="codejail",
                application_type="IDA",
                release="ulmo",
            ),
            OpenEdxApplicationVersion(
                application="authoring",
                application_type="MFE",
                release="ulmo",
            ),
            OpenEdxApplicationVersion(
                application="communications",
                application_type="MFE",
                release="ulmo",
            ),
            OpenEdxApplicationVersion(
                application="discussions",
                application_type="MFE",
                release="ulmo",
            ),
            OpenEdxApplicationVersion(
                application="edx-platform",
                application_type="IDA",
                release="ulmo",
            ),
            OpenEdxApplicationVersion(
                application="edxapp_theme",
                application_type="IDA",
                release="ulmo",
                branch_override="ulmo",
                origin_override="https://github.com/mitodl/mitxpro-theme",
            ),
            OpenEdxApplicationVersion(
                application="gradebook",
                application_type="MFE",
                release="ulmo",
            ),
            OpenEdxApplicationVersion(
                application="learning",
                application_type="MFE",
                release="ulmo",
            ),
            OpenEdxApplicationVersion(
                application="notes-api",
                application_type="IDA",
                release="ulmo",
            ),
            OpenEdxApplicationVersion(
                application="ora-grading",
                application_type="MFE",
                release="ulmo",
            ),
        ],
    },
    "verawood": {
        "xpro": [
            OpenEdxApplicationVersion(
                application="codejail",
                application_type="IDA",
                release="verawood",
            ),
            OpenEdxApplicationVersion(
                application="admin-console",
                application_type="MFE",
                release="verawood",
            ),
            OpenEdxApplicationVersion(
                application="authoring",
                application_type="MFE",
                release="verawood",
            ),
            OpenEdxApplicationVersion(
                application="communications",
                application_type="MFE",
                release="verawood",
            ),
            OpenEdxApplicationVersion(
                application="discussions",
                application_type="MFE",
                release="verawood",
            ),
            OpenEdxApplicationVersion(
                application="edx-platform",
                application_type="IDA",
                release="verawood",
                # release/verawood plus
                # https://github.com/openedx/openedx-platform/pull/39514 and a
                # follow-up of ours, which repoint course file links at the new
                # run after a rerun or import. Upstream release/verawood commits
                # don't reach this branch until it is rebased. Drop both
                # overrides once release/verawood has the fix.
                branch_override="tmacey/backport-39514-verawood",
                origin_override="https://github.com/mitodl/edx-platform",
            ),
            OpenEdxApplicationVersion(
                application="edxapp_theme",
                application_type="IDA",
                release="verawood",
                branch_override="verawood",
                origin_override="https://github.com/mitodl/mitxpro-theme",
            ),
            OpenEdxApplicationVersion(
                application="gradebook",
                application_type="MFE",
                release="verawood",
            ),
            OpenEdxApplicationVersion(
                application="learning",
                application_type="MFE",
                release="verawood",
            ),
            OpenEdxApplicationVersion(
                application="notes-api",
                application_type="IDA",
                release="verawood",
            ),
            OpenEdxApplicationVersion(
                application="ora-grading",
                application_type="MFE",
                release="verawood",
            ),
        ],
    },
    "master": {
        "mitxonline": [
            OpenEdxApplicationVersion(
                application="codejail",
                application_type="IDA",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="communications",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="authoring",
                application_type="MFE",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="discussions",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
                translation_overrides=[
                    "export ATLAS_OPTIONS='-r mitodl/mitxonline-translations -n main'",
                    "make pull_translations",
                ],
            ),
            OpenEdxApplicationVersion(
                application="edx-platform",
                application_type="IDA",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="edxapp_theme",
                application_type="IDA",
                release="master",
                branch_override="main",
                origin_override="https://github.com/mitodl/mitxonline-theme",
            ),
            OpenEdxApplicationVersion(
                application="learning",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
                translation_overrides=[
                    "export ATLAS_OPTIONS='-r mitodl/mitxonline-translations -n main'",
                    "make pull_translations",
                ],
            ),
            OpenEdxApplicationVersion(
                application="ora-grading",
                application_type="MFE",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="xqwatcher",
                application_type="IDA",
                release="master",
            ),
        ],
        "mitx": [
            OpenEdxApplicationVersion(
                application="codejail",
                application_type="IDA",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="admin-console",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="communications",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="authoring",
                application_type="MFE",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="discussions",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="edx-platform",
                application_type="IDA",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="edxapp_theme",
                application_type="IDA",
                release="master",
                branch_override="master",
                origin_override="https://github.com/mitodl/mitx-theme",
            ),
            OpenEdxApplicationVersion(
                application="gradebook",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="learner-dashboard",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="learning",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="notes-api",
                application_type="IDA",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="ora-grading",
                application_type="MFE",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="xqwatcher",
                application_type="IDA",
                release="master",
            ),
        ],
        "mitx-staging": [
            OpenEdxApplicationVersion(
                application="codejail",
                application_type="IDA",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="admin-console",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="communications",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="authoring",
                application_type="MFE",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="discussions",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="edx-platform",
                application_type="IDA",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="edxapp_theme",
                application_type="IDA",
                release="master",
                branch_override="master",
                origin_override="https://github.com/mitodl/mitx-theme",
            ),
            OpenEdxApplicationVersion(
                application="gradebook",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="learning",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="learner-dashboard",
                application_type="MFE",
                release="master",
                branch_override="legacy-mfe",
            ),
            OpenEdxApplicationVersion(
                application="notes-api",
                application_type="IDA",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="ora-grading",
                application_type="MFE",
                release="master",
            ),
            OpenEdxApplicationVersion(
                application="xqwatcher", application_type="IDA", release="master"
            ),
        ],
    },
}

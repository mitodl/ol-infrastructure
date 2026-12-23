from enum import Enum

from bridge.settings.openedx.types import (
    DeploymentEnvRelease,
    EnvRelease,
    OpenEdxApplicationVersion,
    OpenEdxDeploymentName,
    OpenEdxSupportedRelease,
)

# Every edx-platform build comes from this private repository. Its master is
# upstream master plus our own commits, and its xpro/verawood is
# mitodl/edx-platform's branch of that name plus the same commits. Nothing syncs
# it: rebase both branches to pick up upstream changes. mitx and mitx-staging build
# from a third branch, below, so a commit of ours has to be added to all three.
EDX_PLATFORM_ORIGIN = "git@github.com:mitodl/edx-platform-private"

# Holds mitx and mitx-staging at upstream master commit dd5d4930201 plus our own
# commits. Drop the branch overrides that use it to put them back on master.
RESIDENTIAL_EDX_PLATFORM_BRANCH = "mitx/pinned-dd5d493"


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
                # don't reach this branch until it is rebased. Once release/verawood
                # has the fix, push that branch to the private repository and drop
                # the branch override.
                branch_override="xpro/verawood",
                origin_override=EDX_PLATFORM_ORIGIN,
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
                origin_override=EDX_PLATFORM_ORIGIN,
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
                branch_override=RESIDENTIAL_EDX_PLATFORM_BRANCH,
                origin_override=EDX_PLATFORM_ORIGIN,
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
                branch_override=RESIDENTIAL_EDX_PLATFORM_BRANCH,
                origin_override=EDX_PLATFORM_ORIGIN,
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

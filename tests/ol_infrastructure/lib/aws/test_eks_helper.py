"""Node settings shared by the EKS node groups and Karpenter nodes."""

import pulumi

from ol_infrastructure.lib.aws.eks_helper import (
    DISABLE_SCTP_USER_DATA,
    LAUNCH_TEMPLATE_TYPE,
    NODE_METADATA_OPTIONS,
    require_node_metadata_options,
)


def test_sctp_user_data_is_a_shell_script_that_blocks_the_module():
    # pulumi-eks node_user_data must start with an interpreter directive.
    assert DISABLE_SCTP_USER_DATA.startswith("#!/bin/bash\n")
    assert (
        'echo "install sctp /bin/false" > /etc/modprobe.d/disable-sctp.conf'
        in DISABLE_SCTP_USER_DATA
    )


def _transform_args(type_: str, props: dict) -> pulumi.ResourceTransformArgs:
    return pulumi.ResourceTransformArgs(
        custom=True,
        type_=type_,
        name="node-group-launchTemplate",
        props=props,
        opts=pulumi.ResourceOptions(),
    )


def test_node_metadata_options_keep_imds_tokens_off_pod_networks():
    assert NODE_METADATA_OPTIONS["httpTokens"] == "required"
    assert NODE_METADATA_OPTIONS["httpPutResponseHopLimit"] == 1


def test_transform_sets_metadata_options_on_launch_templates():
    result = require_node_metadata_options(
        _transform_args(LAUNCH_TEMPLATE_TYPE, {"instanceType": "m7i.large"})
    )
    assert result is not None
    assert result.props == {
        "instanceType": "m7i.large",
        "metadataOptions": NODE_METADATA_OPTIONS,
    }


def test_transform_leaves_other_resources_alone():
    assert (
        require_node_metadata_options(
            _transform_args("aws:autoscaling/group:Group", {"maxSize": 3})
        )
        is None
    )

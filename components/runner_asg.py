"""EC2 launch template + Auto Scaling Group for Pulumi CMWR runners."""

from __future__ import annotations

import base64
import textwrap
from dataclasses import dataclass
from pathlib import Path

import pulumi
import pulumi_aws as aws


@dataclass(frozen=True)
class RunnerAsg:
    asg_name: pulumi.Output[str]
    launch_template_id: pulumi.Output[str]


_ROOT = Path(__file__).parent.parent / "runner"


def _read(path: str) -> str:
    return (_ROOT / path).read_text()


def _indent(text: str, spaces: int) -> str:
    return textwrap.indent(text, " " * spaces)


def _build_user_data(
    *,
    pulumi_org: str,
    agent_pool_id: str,
    pat_ssm_parameter: str,
    auth_mode: str,
    runner_agent_version: str,
) -> str:
    agent_service = _read("systemd/pulumi-agent.service")

    # Common config consumed by both modes.
    config_lines = [
        f"PULUMI_ORG={pulumi_org}",
        f"PULUMI_AGENT_ORGANIZATION_NAME={pulumi_org}",
        f"PULUMI_AGENT_RUNNER_POOL_ID={agent_pool_id}",
    ]
    if auth_mode == "oidc":
        config_lines.append("PULUMI_AGENT_OIDC_TOKEN_FILE=/etc/pulumi/oidc.jwt")
    else:
        config_lines.append(f"PULUMI_PAT_SSM_PARAMETER={pat_ssm_parameter}")
    agent_config = "\n".join(f"      {l}" for l in config_lines)

    write_files = ["write_files:",
                   "  - path: /etc/pulumi/agent.config",
                   '    permissions: "0644"',
                   "    content: |",
                   agent_config,
                   "  - path: /etc/systemd/system/pulumi-agent.service",
                   '    permissions: "0644"',
                   "    content: |",
                   _indent(agent_service, 6)]

    if auth_mode == "oidc":
        refresh_script = _read("scripts/refresh-token.py")
        token_refresh_service = _read("systemd/pulumi-token-refresh.service")
        token_refresh_timer = _read("systemd/pulumi-token-refresh.timer")
        write_files += [
            "  - path: /usr/local/bin/refresh-token.py",
            '    permissions: "0755"',
            "    content: |",
            _indent(refresh_script, 6),
            "  - path: /etc/systemd/system/pulumi-token-refresh.service",
            '    permissions: "0644"',
            "    content: |",
            _indent(token_refresh_service, 6),
            "  - path: /etc/systemd/system/pulumi-token-refresh.timer",
            '    permissions: "0644"',
            "    content: |",
            _indent(token_refresh_timer, 6),
        ]
    else:
        bootstrap_script = _read("scripts/bootstrap-token.py")
        write_files += [
            "  - path: /usr/local/bin/bootstrap-token.py",
            '    permissions: "0755"',
            "    content: |",
            _indent(bootstrap_script, 6),
        ]

    write_files_block = "\n".join(write_files)

    version_arg = "" if runner_agent_version == "latest" else f"--version {runner_agent_version}"
    runcmd_lines = [
        "mkdir -p /etc/pulumi /var/lib/pulumi",
        "chmod 0700 /etc/pulumi",
        "dnf install -y docker",
        "systemctl enable --now docker",
        f"HOME=/root sh -c 'curl -fsSL https://raw.githubusercontent.com/pulumi/customer-managed-workflow-agent/main/install.sh | sh -s -- {version_arg}'".strip(),
        "ln -sf /root/.pulumi/bin/customer-managed-workflow-agent/customer-managed-workflow-agent /usr/local/bin/customer-managed-workflow-agent",
    ]
    if auth_mode == "oidc":
        # Mint initial JWT before agent starts so first-poll auth succeeds.
        runcmd_lines.append("/usr/local/bin/refresh-token.py")
        runcmd_lines.append("systemctl daemon-reload")
        runcmd_lines.append("systemctl enable --now pulumi-token-refresh.timer")
    else:
        runcmd_lines.append("/usr/local/bin/bootstrap-token.py")
        runcmd_lines.append("systemctl daemon-reload")
    runcmd_lines.append("systemctl enable --now pulumi-agent.service")
    runcmd = "runcmd:\n" + "\n".join(f"  - {line}" for line in runcmd_lines)

    return f"""#cloud-config
package_update: true
packages:
  - jq

{write_files_block}

{runcmd}
"""


def build(
    *,
    vpc_id: pulumi.Output[str],
    subnet_ids: pulumi.Output[list[str]],
    instance_type: str,
    instance_profile_name: pulumi.Output[str],
    asg_min_size: int,
    asg_max_size: int,
    pulumi_org: str,
    agent_pool_id: pulumi.Output[str],
    pat_ssm_parameter: pulumi.Output[str] | None,
    auth_mode: str,
    runner_agent_version: str,
    root_volume_size_gb: int,
) -> RunnerAsg:
    ami = aws.ec2.get_ami_output(
        owners=["amazon"],
        most_recent=True,
        filters=[
            aws.ec2.GetAmiFilterArgs(name="name", values=["al2023-ami-2023*-x86_64"]),
            aws.ec2.GetAmiFilterArgs(name="virtualization-type", values=["hvm"]),
        ],
    )

    sg = aws.ec2.SecurityGroup(
        "runner-sg",
        vpc_id=vpc_id,
        description="Pulumi CMWR runner egress",
        egress=[aws.ec2.SecurityGroupEgressArgs(
            protocol="-1", from_port=0, to_port=0, cidr_blocks=["0.0.0.0/0"],
        )],
    )

    pat_arn_or_blank: pulumi.Output[str] = (
        pat_ssm_parameter if pat_ssm_parameter is not None
        else pulumi.Output.from_input("")
    )

    user_data_b64 = pulumi.Output.all(
        agent_pool_id=agent_pool_id, pat_ssm_parameter=pat_arn_or_blank,
    ).apply(lambda v: base64.b64encode(_build_user_data(
        pulumi_org=pulumi_org,
        agent_pool_id=v["agent_pool_id"],
        pat_ssm_parameter=v["pat_ssm_parameter"],
        auth_mode=auth_mode,
        runner_agent_version=runner_agent_version,
    ).encode()).decode())

    lt = aws.ec2.LaunchTemplate(
        "runner-lt",
        image_id=ami.id,
        instance_type=instance_type,
        iam_instance_profile=aws.ec2.LaunchTemplateIamInstanceProfileArgs(name=instance_profile_name),
        vpc_security_group_ids=[sg.id],
        user_data=user_data_b64,
        block_device_mappings=[aws.ec2.LaunchTemplateBlockDeviceMappingArgs(
            device_name="/dev/xvda",
            ebs=aws.ec2.LaunchTemplateBlockDeviceMappingEbsArgs(
                volume_size=root_volume_size_gb,
                volume_type="gp3",
                delete_on_termination="true",
                encrypted="true",
            ),
        )],
        tag_specifications=[aws.ec2.LaunchTemplateTagSpecificationArgs(
            resource_type="instance",
            tags={
                "managed-by": "aws-deployments-autoscaling",
                "pulumi:org": pulumi_org,
            },
        )],
    )

    asg = aws.autoscaling.Group(
        "runner-asg",
        min_size=asg_min_size,
        max_size=asg_max_size,
        desired_capacity=asg_min_size,
        vpc_zone_identifiers=subnet_ids,
        launch_template=aws.autoscaling.GroupLaunchTemplateArgs(
            id=lt.id, version="$Latest",
        ),
        tags=[
            aws.autoscaling.GroupTagArgs(
                key="managed-by", value="aws-deployments-autoscaling", propagate_at_launch=True,
            ),
            aws.autoscaling.GroupTagArgs(
                key="pulumi:org", value=pulumi_org, propagate_at_launch=True,
            ),
        ],
    )

    return RunnerAsg(asg_name=asg.name, launch_template_id=lt.id)

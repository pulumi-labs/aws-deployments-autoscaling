"""IAM roles for the autoscaler Lambda and EC2 runners.

Autoscaler Lambda role: granted `sts:GetWebIdentityToken` so it can mint
outbound OIDC JWTs (audience = Pulumi org URN) and exchange them with
Pulumi Cloud for short-lived access tokens.

Runner role: bound to the EC2 instance profile. Granted `ssm:GetParameter`
on the agent-pool PAT parameter only. The PAT is the auto-generated
runner token from the Pulumi agent pool (long-lived).
"""

from __future__ import annotations

from dataclasses import dataclass

import pulumi
import pulumi_aws as aws


@dataclass(frozen=True)
class Roles:
    autoscaler_role: aws.iam.Role
    runner_role: aws.iam.Role
    runner_instance_profile: aws.iam.InstanceProfile


def build(*, log_group_arn: pulumi.Output[str]) -> Roles:
    autoscaler_role = aws.iam.Role(
        "autoscaler-role",
        assume_role_policy=aws.iam.get_policy_document_output(statements=[
            aws.iam.GetPolicyDocumentStatementArgs(
                effect="Allow",
                principals=[aws.iam.GetPolicyDocumentStatementPrincipalArgs(
                    type="Service", identifiers=["lambda.amazonaws.com"],
                )],
                actions=["sts:AssumeRole"],
            ),
        ]).json,
    )

    aws.iam.RolePolicy(
        "autoscaler-role-inline",
        role=autoscaler_role.id,
        policy=pulumi.Output.json_dumps({
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": [
                        "autoscaling:DescribeAutoScalingGroups",
                        "autoscaling:SetDesiredCapacity",
                        "autoscaling:UpdateAutoScalingGroup",
                    ],
                    "Resource": "*",
                    "Condition": {
                        "StringEquals": {
                            "aws:ResourceTag/managed-by": "aws-deployments-autoscaling",
                        },
                    },
                },
                {
                    "Effect": "Allow",
                    "Action": ["autoscaling:DescribeAutoScalingGroups"],
                    "Resource": "*",
                },
                {
                    "Effect": "Allow",
                    "Action": ["cloudwatch:PutMetricData"],
                    "Resource": "*",
                    "Condition": {
                        "StringEquals": {"cloudwatch:namespace": "PulumiAutoscaler"},
                    },
                },
                {
                    "Effect": "Allow",
                    "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                    "Resource": log_group_arn.apply(lambda arn: f"{arn}:*"),
                },
                {
                    "Effect": "Allow",
                    "Action": ["sts:GetWebIdentityToken"],
                    "Resource": "*",
                },
                {
                    "Effect": "Allow",
                    "Action": [
                        "lambda:CheckpointDurableExecution",
                        "lambda:GetDurableExecutionState",
                    ],
                    "Resource": "*",
                },
            ],
        }),
    )

    aws.iam.RolePolicyAttachment(
        "autoscaler-role-basic",
        role=autoscaler_role.name,
        policy_arn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
    )

    runner_role = aws.iam.Role(
        "runner-role",
        assume_role_policy=aws.iam.get_policy_document_output(statements=[
            aws.iam.GetPolicyDocumentStatementArgs(
                effect="Allow",
                principals=[aws.iam.GetPolicyDocumentStatementPrincipalArgs(
                    type="Service", identifiers=["ec2.amazonaws.com"],
                )],
                actions=["sts:AssumeRole"],
            ),
        ]).json,
    )

    aws.iam.RolePolicyAttachment(
        "runner-role-ssm-core",
        role=runner_role.name,
        policy_arn="arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",
    )

    # Allow runners to mint AWS STS web identity JWTs (used in oidc mode).
    # Harmless when in pat mode — keeps IAM stable across mode switches.
    aws.iam.RolePolicy(
        "runner-role-web-identity",
        role=runner_role.id,
        policy=pulumi.Output.json_dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Action": ["sts:GetWebIdentityToken"],
                "Resource": "*",
            }],
        }),
    )

    instance_profile = aws.iam.InstanceProfile(
        "runner-instance-profile",
        role=runner_role.name,
    )

    return Roles(
        autoscaler_role=autoscaler_role,
        runner_role=runner_role,
        runner_instance_profile=instance_profile,
    )

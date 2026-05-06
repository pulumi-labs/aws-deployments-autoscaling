"""IAM roles for the autoscaler Lambda and EC2 runners.

Both roles are granted `sts:GetWebIdentityToken` so they can mint outbound
OIDC JWTs (audience = Pulumi org URN) for exchange with Pulumi Cloud.
The trust policy is the standard service principal trust — the outbound
OIDC feature does not require a special role-trust principal.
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

    aws.iam.RolePolicy(
        "runner-role-inline",
        role=runner_role.id,
        policy=pulumi.Output.json_dumps({
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["sts:GetWebIdentityToken"],
                    "Resource": "*",
                },
            ],
        }),
    )

    aws.iam.RolePolicyAttachment(
        "runner-role-ssm-core",
        role=runner_role.name,
        policy_arn="arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",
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

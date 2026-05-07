"""Pulumi entrypoint for aws-deployments-autoscaling."""

import pulumi
import pulumi_aws as aws

from components import autoscaler as autoscaler_component
from components import dashboard as dashboard_component
from components import iam, network, pulumi_cloud, runner_asg
from components.config import load


def main() -> None:
    cfg = load()
    net = network.resolve(cfg.vpc_id, cfg.subnet_ids)
    caller = aws.get_caller_identity_output()

    log_group_arn = pulumi.Output.concat(
        "arn:aws:logs:", pulumi.Output.from_input(cfg.aws_region),
        ":", caller.account_id,
        ":log-group:/aws/lambda/", pulumi.get_stack(), "-autoscaler",
    )

    roles = iam.build(log_group_arn=log_group_arn)

    pc = pulumi_cloud.build(
        org=cfg.pulumi_org,
        agent_pool_name=cfg.agent_pool_name,
        autoscaler_role_arn=roles.autoscaler_role.arn,
        runner_role_arn=roles.runner_role.arn if cfg.runner_auth_mode == "oidc" else None,
    )

    pat_param_arn: pulumi.Output[str] | None = None
    if cfg.runner_auth_mode == "pat":
        pat_param = aws.ssm.Parameter(
            "pulumi-pat",
            name=pulumi.Output.concat("/", pulumi.get_stack(), "/pulumi-agent-pool-token"),
            type="SecureString",
            value=pc.pat_secret,
        )
        pat_param_arn = pat_param.arn
        aws.iam.RolePolicy(
            "runner-role-ssm",
            role=roles.runner_role.id,
            policy=pulumi.Output.json_dumps({
                "Version": "2012-10-17",
                "Statement": [{
                    "Effect": "Allow",
                    "Action": ["ssm:GetParameter"],
                    "Resource": pat_param.arn,
                }],
            }),
        )

    asg = runner_asg.build(
        vpc_id=net.vpc_id,
        subnet_ids=net.subnet_ids,
        instance_type=cfg.instance_type,
        instance_profile_name=roles.runner_instance_profile.name,
        asg_min_size=cfg.asg_min_size,
        asg_max_size=cfg.asg_max_size,
        pulumi_org=cfg.pulumi_org,
        agent_pool_id=pc.agent_pool_id,
        pat_ssm_parameter=pat_param_arn,
        auth_mode=cfg.runner_auth_mode,
        runner_agent_version=cfg.runner_agent_version,
        root_volume_size_gb=cfg.runner_root_volume_size_gb,
    )

    auto = autoscaler_component.build(cfg=cfg, role=roles.autoscaler_role, asg_name=asg.asg_name)

    if cfg.enable_dashboard:
        dash = dashboard_component.build(
            stack=pulumi.get_stack(),
            org=cfg.pulumi_org,
            pool=cfg.agent_pool_name,
            region=cfg.aws_region,
            asg_name=asg.asg_name,
        )
        pulumi.export("dashboardName", dash.dashboard_name)
        pulumi.export("dashboardUrl", pulumi.Output.concat(
            "https://", cfg.aws_region, ".console.aws.amazon.com/cloudwatch/home?region=",
            cfg.aws_region, "#dashboards:name=", dash.dashboard_name,
        ))

    pulumi.export("asgName", asg.asg_name)
    pulumi.export("agentPoolName", cfg.agent_pool_name)
    pulumi.export("autoscalerFunctionName", auto.function_name)
    pulumi.export("logGroupName", auto.log_group_name)
    pulumi.export("autoscalerRoleArn", roles.autoscaler_role.arn)
    pulumi.export("runnerRoleArn", roles.runner_role.arn)


main()

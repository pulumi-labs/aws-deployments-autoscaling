"""Resolve VPC and subnets from config, falling back to the default VPC."""

from dataclasses import dataclass

import pulumi
import pulumi_aws as aws


@dataclass(frozen=True)
class Network:
    vpc_id: pulumi.Output[str]
    subnet_ids: pulumi.Output[list[str]]


def resolve(vpc_id: str | None, subnet_ids: list[str] | None) -> Network:
    if vpc_id and subnet_ids:
        return Network(
            vpc_id=pulumi.Output.from_input(vpc_id),
            subnet_ids=pulumi.Output.from_input(subnet_ids),
        )

    if vpc_id and not subnet_ids:
        subnets = aws.ec2.get_subnets_output(
            filters=[aws.ec2.GetSubnetsFilterArgs(name="vpc-id", values=[vpc_id])],
        )
        return Network(
            vpc_id=pulumi.Output.from_input(vpc_id),
            subnet_ids=subnets.ids,
        )

    default_vpc = aws.ec2.get_vpc_output(default=True)
    default_subnets = aws.ec2.get_subnets_output(
        filters=[
            aws.ec2.GetSubnetsFilterArgs(name="vpc-id", values=[default_vpc.id]),
        ],
    )
    return Network(vpc_id=default_vpc.id, subnet_ids=default_subnets.ids)

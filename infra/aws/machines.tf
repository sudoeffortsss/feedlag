# One machine that is always on and runs the cluster, and cheap spare machines that do the work.
# AWS may take a spare one back at any time. The group then starts another, and it joins by itself.

data "aws_vpc" "default" {
  default = true
}

# The newest Amazon Linux for ARM. Its number changes every few days; see ignore_changes below.
data "aws_ssm_parameter" "linux" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

# Not every zone offers every kind of machine, and a group that covers one that does not keeps
# failing there.
data "aws_ec2_instance_type_offerings" "zones" {
  location_type = "availability-zone"

  filter {
    name   = "instance-type"
    values = [var.worker_machine]
  }
}

data "aws_subnets" "usable" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }

  filter {
    name   = "availability-zone"
    values = data.aws_ec2_instance_type_offerings.zones.locations
  }
}

# Nothing on the internet can start a conversation with these machines. They talk to each other, and
# they go out.
resource "aws_security_group" "machines" {
  name        = var.name
  description = "Machines of one cluster, closed to everyone else"
  vpc_id      = data.aws_vpc.default.id
}

resource "aws_vpc_security_group_ingress_rule" "each_other" {
  security_group_id            = aws_security_group.machines.id
  referenced_security_group_id = aws_security_group.machines.id
  ip_protocol                  = "-1"
}

resource "aws_vpc_security_group_egress_rule" "out" {
  security_group_id = aws_security_group.machines.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

locals {
  root = "${path.module}/../.."

  # Everything the main machine needs from this repository, by the path it gets below /opt/feedlag.
  files = merge(
    { for path in fileset(local.root, "{k8s/*.yaml,k8s/put.sh,monitor/alarms.yml,release/roll.py}") :
    path => file("${local.root}/${path}") },
    { "forget-machines.sh" = file("${path.module}/forget-machines.sh") },
  )

  # Both kinds of machine start with the same few steps, in start-both.sh.
  start = {
    name = var.name
    both = trimspace(templatefile("${path.module}/start-both.sh", {
      name         = var.name
      region       = var.region
      owner        = split("/", var.image)[1] # ghcr.io/<owner>/feedlag@...
      k3s_version  = "v1.37.4+k3s1"
      k3s_checksum = "01b36617b995c4f796072a711c52eb82631cb7340e0de07884b80ff6125118f0" # arm64
    }))

    # The same as in k3s' own installer. The 0 matters: a small machine may need longer than the 90
    # seconds after which systemd would end it and begin again.
    service = trimspace(<<-END
      Type=notify
      TimeoutStartSec=0
      ExecStartPre=-/sbin/modprobe br_netfilter
      ExecStartPre=-/sbin/modprobe overlay
      KillMode=process
      Delegate=yes
      LimitNOFILE=1048576
      LimitNPROC=infinity
      LimitCORE=infinity
      TasksMax=infinity
      Restart=always
      RestartSec=5s
    END
    )
  }
}

resource "aws_instance" "main" {
  ami                    = data.aws_ssm_parameter.linux.insecure_value
  instance_type          = var.main_machine
  subnet_id              = sort(data.aws_subnets.usable.ids)[0]
  vpc_security_group_ids = [aws_security_group.machines.id]
  iam_instance_profile   = aws_iam_instance_profile.machine["main"].name

  # Compressed, because a start script may not be longer than 16 KB.
  user_data_base64 = base64gzip(templatefile("${path.module}/start-main.sh", merge(local.start, {
    image = var.image
    files = local.files
    settings = {
      FEEDLAG_QUEUE_URL  = aws_sqs_queue.updates.url
      FEEDLAG_TABLE      = aws_dynamodb_table.ledger.name
      FEEDLAG_BUCKET     = aws_s3_bucket.raw.bucket
      AWS_DEFAULT_REGION = var.region
      # A program asks its machine for the role once, and by default it waits only a second for that.
      AWS_METADATA_SERVICE_TIMEOUT      = "5"
      AWS_METADATA_SERVICE_NUM_ATTEMPTS = "5"
    }
  })))

  root_block_device {
    volume_type = "gp3"
    volume_size = 20
    encrypted   = true
  }

  credit_specification {
    cpu_credits = var.cpu_credits
  }

  # Containers ask for the machine's role from one step further away, hence 2.
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
  }

  tags = { Name = "${var.name}-main" }

  # The start script only runs once, on a new machine. To get a new one, ask for it:
  # tofu apply -replace=aws_instance.main
  lifecycle {
    ignore_changes = [ami, user_data_base64]
  }

  depends_on = [aws_iam_role_policy.machine] # it uses its rights in the first half minute
}

resource "aws_launch_template" "worker" {
  name                   = "${var.name}-worker"
  image_id               = data.aws_ssm_parameter.linux.insecure_value
  instance_type          = var.worker_machine
  vpc_security_group_ids = [aws_security_group.machines.id]
  update_default_version = true

  user_data = base64gzip(templatefile("${path.module}/start-worker.sh", merge(local.start, {
    main = aws_instance.main.private_ip
  })))

  iam_instance_profile {
    name = aws_iam_instance_profile.machine["worker"].name
  }

  credit_specification {
    cpu_credits = var.cpu_credits
  }

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
  }

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "${var.name}-worker", project = var.name }
  }

  # A new template replaces the workers, and a new Amazon Linux alone is no reason for that.
  lifecycle {
    ignore_changes = [image_id]
  }

  depends_on = [aws_iam_role_policy.machine]
}

resource "aws_autoscaling_group" "workers" {
  name                = "${var.name}-workers"
  min_size            = var.workers
  max_size            = var.workers + 1 # room to start the next one before the old one is gone
  desired_capacity    = var.workers
  vpc_zone_identifier = data.aws_subnets.usable.ids
  capacity_rebalance  = true # act on the warning, do not wait until the machine has disappeared

  # It is no failure when AWS has no spare machine this minute. The group goes on trying by itself.
  wait_for_capacity_timeout = "0"

  # A new main machine has a new address, and the old workers would go on calling the old one. A new
  # template therefore means new workers, and all of them at once: the old ones are of no more use.
  instance_refresh {
    strategy = "Rolling"
    preferences {
      min_healthy_percentage = 0
    }
  }

  mixed_instances_policy {
    instances_distribution {
      on_demand_percentage_above_base_capacity = var.spare ? 0 : 100
      spot_allocation_strategy                 = "price-capacity-optimized"
    }

    launch_template {
      launch_template_specification {
        launch_template_id = aws_launch_template.worker.id
        version            = aws_launch_template.worker.latest_version
      }
    }
  }
}

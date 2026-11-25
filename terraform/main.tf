terraform {
  required_version = ">= 1.16.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = "eu-central-1"
  default_tags {
    tags = {
      Project = "ec2-backup-restore"
    }
  }
}

# Latest Amazon Linux 2023 for ARM (matches t4g). SSM agent is preinstalled.
data "aws_ami" "al2023" {
  most_recent = true
  owners      = ["amazon"]

  filter {
    name   = "name"
    values = ["al2023-ami-2023.*-arm64"]
  }

  filter {
    name   = "architecture"
    values = ["arm64"]
  }
}

# --- IAM: lets the instance talk to Systems Manager ---

resource "aws_iam_role" "ssm_instance" {
  name = "ec2-backup-restore-ssm"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "ec2.amazonaws.com"
        }
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "ssm_core" {
  role       = aws_iam_role.ssm_instance.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "ssm_instance" {
  name = "ec2-backup-restore-ssm"
  role = aws_iam_role.ssm_instance.name
}

resource "aws_security_group" "instance" {
  name        = "ec2-backup-restore-sg"
  description = "no inbound, outbound for SSM agent"
}

# Terraform removes AWS's default egress rule, so add it back
resource "aws_vpc_security_group_egress_rule" "all_out" {
  security_group_id = aws_security_group.instance.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1" # all protocols
}

resource "aws_instance" "test" {
  ami                    = data.aws_ami.al2023.id
  instance_type          = "t4g.nano"
  iam_instance_profile   = aws_iam_instance_profile.ssm_instance.name
  vpc_security_group_ids = [aws_security_group.instance.id]

  # IMDSv2: credentials endpoint requires a token
  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = 8
    encrypted   = true
  }

  # Throttle CPU instead of billing extra when credits run out
  credit_specification {
    cpu_credits = "standard"
  }

  tags = {
    Name = "ec2-backup-restore-test"
  }
}

# --- Values the API needs ---

output "instance_id" {
  value = aws_instance.test.id
}

output "availability_zone" {
  value = aws_instance.test.availability_zone
}

output "root_device_name" {
  value = aws_instance.test.root_block_device[0].device_name
}
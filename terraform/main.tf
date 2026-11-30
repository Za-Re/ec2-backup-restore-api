# Latest Amazon Linux 2023 for ARM (matches t4g). SSM agent is preinstalled.
data "aws_ami" "al2023" {
  # use a specific AMI ID for production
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
    Name = "ec2-backup-restore-test-instance"
  }
}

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

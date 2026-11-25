output "instance_id" {
  value = aws_instance.test.id
}

output "availability_zone" {
  value = aws_instance.test.availability_zone
}

output "root_device_name" {
  value = aws_instance.test.root_block_device[0].device_name
}

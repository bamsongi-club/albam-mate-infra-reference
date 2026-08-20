output "vpc_id" {
  value = aws_vpc.this.id
}

output "app_subnet_ids" {
  value = [for key in sort(keys(aws_subnet.app)) : aws_subnet.app[key].id]
}

output "data_subnet_ids" {
  value = [for key in sort(keys(aws_subnet.data)) : aws_subnet.data[key].id]
}

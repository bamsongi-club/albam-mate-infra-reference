output "instance_profile_names" {
  value = { for role, profile in aws_iam_instance_profile.node : role => profile.name }
}

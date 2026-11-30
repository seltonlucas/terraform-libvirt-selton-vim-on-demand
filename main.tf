module "kubernetes" {
  source   = "git::https://github.com/seltonlucas/terraform-libvirt-selton-kubernetes.git?ref=0.0.3"
  for_each = var.config


  img               = each.value.img
  libvirt_disk_path = each.value.libvirt_disk_path
  memory            = each.value.memory
  vcpus             = each.value.vcpus
  nodes             = each.value.nodes
  pool              = each.value.pool

  # Optional per entry: a login user created by cloud-init (see docs/ci-setup.md).
  cluster_user        = try(each.value.cluster_user, "packer")
  ssh_authorized_keys = try(each.value.ssh_authorized_keys, [])
}

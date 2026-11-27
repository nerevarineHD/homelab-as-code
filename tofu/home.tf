# CT 116 - home: the LAN start page (Homepage on port 80, http://home.lan). Admin only, LAN only.
# Never behind Caddy: the page links every admin UI. Phase 2 puts a LAN-only Caddy here too.
resource "proxmox_virtual_environment_container" "home" {
  lifecycle {
    ignore_changes = [operating_system[0].template_file_id, initialization[0].user_account]
  }

  node_name     = "pve"
  vm_id         = 116
  unprivileged  = true
  start_on_boot = true
  started       = true

  cpu {
    cores = 1
  }

  memory {
    dedicated = 1024
    swap      = 256
  }

  disk {
    datastore_id = "local-zfs"
    size         = 8
  }

  features {
    nesting = true # Docker (Homepage)
    keyctl  = true
  }

  operating_system {
    template_file_id = local.ct_template
    type             = "debian"
  }

  initialization {
    hostname = "home"

    dns {
      servers = ["1.1.1.1"] # public resolver: the page still loads while Pi-hole is down
    }

    ip_config {
      ipv4 {
        address = "192.168.0.29/24"
        gateway = "192.168.0.1"
      }
    }

    user_account {
      keys = [local.ansible_ssh_key]
    }
  }

  network_interface {
    name     = "eth0"
    bridge   = "vmbr0"
    firewall = true # required for the rules below to apply
  }

  startup {
    order    = 10 # after the services it links to
    up_delay = 5
  }
}

# Inbound: the page from the LAN only, SSH from pve only. Outbound stays open: the tiles'
# status dots and widgets call every service on the LAN and the DMZ.
resource "proxmox_virtual_environment_firewall_options" "home" {
  depends_on = [proxmox_virtual_environment_cluster_firewall.datacenter]

  node_name    = proxmox_virtual_environment_container.home.node_name
  container_id = proxmox_virtual_environment_container.home.vm_id

  enabled       = true
  input_policy  = "DROP"
  output_policy = "ACCEPT"
  ipfilter      = true
  macfilter     = true
  dhcp          = false
  ndp           = false
  radv          = false
  log_level_in  = "nolog"
  log_level_out = "nolog"
}

resource "proxmox_virtual_environment_firewall_rules" "home" {
  depends_on = [proxmox_virtual_environment_firewall_options.home]

  node_name    = proxmox_virtual_environment_container.home.node_name
  container_id = proxmox_virtual_environment_container.home.vm_id

  rule {
    type    = "in"
    action  = "ACCEPT"
    comment = "Ansible from pve"
    source  = "192.168.0.10"
    proto   = "tcp"
    dport   = "22"
  }

  rule {
    type    = "in"
    action  = "ACCEPT"
    comment = "Start page from the LAN only (not IoT, DMZ or the TV VLAN)"
    source  = "192.168.0.0/24"
    proto   = "tcp"
    dport   = "80"
  }
}

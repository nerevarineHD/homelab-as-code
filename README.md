# homelab-as-code

A single-node Proxmox home lab where everything except app data is defined in code:
**OpenTofu** creates the containers, VLAN placement, GPU passthrough and DNS records;
**Ansible** configures the host and every container; secrets live in **Ansible Vault**.
A destroyed container comes back with `tofu apply`, one playbook run and a data restore.
The last drill took **4 min 47 s** from "disk gone" to "fully running".

This is a sanitized, read-only mirror of a private repo, published by
[`scripts/publish-public.sh`](scripts/publish-public.sh). Domains are swapped for
`example.*`, the vault is replaced by [`vault.example.yml`](ansible/group_vars/all/vault.example.yml)
(key names only), and live-config snapshots stay private.

## What runs on it

| CT | Service | Notes |
|---|---|---|
| 100 | Samba file shares | bind mounts from the ZFS pools |
| 101 | Plex: retired 2026-11-06 | |
| 102 | Gluetun VPN, qBittorrent, Prowlarr, Radarr, Sonarr, Seerr, DoplarrRS, Recyclarr, Unpackerr | requests via website or Discord bot; quality profiles and size caps synced from TRaSH Guides by Recyclarr; packed (RAR) releases unpacked by Unpackerr |
| 103 | Omada SDN controller | manages the router, switch and access points |
| 104 | Prometheus, Grafana, Uptime Kuma, pve-exporter | dashboards and alert rules provisioned from this repo |
| 105 | Pi-hole v6 + Unbound | whole-house DNS for every VLAN, split-horizon for the public names |
| 106 | Jellyfin | NVENC transcoding on a passed-through RTX 2060 Super |
| 107 | Caddy + CrowdSec | the only web entry point, on the DMZ |
| 108 | Stardew Valley server | |
| 109 | Valheim server + Cloudflare DDNS | on the DMZ |
| 110 | Ollama + Open WebUI | local models on the GPU, cloud models via OpenRouter (separate ZDR-only key for private chats) |
| 111 | Claude Code agent sandbox | read-only clone of this repo; Proxmox firewall blocks every private range, managed settings + a guard hook block apply/push/secrets |
| 112 | Scheduled scripts | small jobs as systemd timers under a non-root user, each alerting to Discord and heartbeating to Uptime Kuma |
| VM 113 | Home Assistant OS | the only appliance VM; one NIC on the LAN, one on the IoT VLAN with no gateway |
| VM 114 | Codex sandbox VM | non-sudo user, Codex CLI in its own sandbox; Proxmox firewall default-drop, public egress only, read-only copy of the lab docs |
| 115 | Lab wiki | rebuilds the docs every 15 min with MkDocs, nginx for the LAN only (never behind Caddy) |
| 116 | Start page (Homepage) | `http://home.lan`, LAN and admin only: a tile per service with a live status dot, widgets, quick-launch, custom theme; widget keys from the vault, Proxmox firewall allows the LAN to port 80 and nothing else |

Host: Ryzen 9 3900X, 64 GB RAM, NVMe boot pool, three ZFS data pools (media, bulk, an 18 TB backup
target). Containers 100 and 102–104 are privileged (bind mounts, Docker); 105–112, 115 and 116 are unprivileged.

## Network

```mermaid
flowchart LR
  internet((Internet)) --> er707["Omada ER707-M2<br/>IPS: detect + prevent"]
  er707 -- "443/tcp" --> caddy
  er707 -- "2456-2457/udp" --> valheim

  subgraph dmz["VLAN 30 · DMZ"]
    caddy["CT 107 Caddy<br/>wildcard TLS · CrowdSec bouncer"]
    valheim["CT 109 Valheim"]
  end

  subgraph lan["VLAN 1 · LAN"]
    jellyfin["CT 106 Jellyfin :8096"]
    seerr["CT 102 Seerr :5055"]
    pihole["CT 105 Pi-hole"]
    other["CTs 100, 103, 104, 108, 110, 112, 115, 116"]
    agent["CT 111 agent<br/>Proxmox firewall: internet only"]
  end

  subgraph iot["VLAN 20 · IoT"]
    devices["IoT devices"]
  end

  caddy -- "ACL: only :8096" --> jellyfin
  caddy -- "ACL: only :5055" --> seerr
  dmz -. "ACL: DNS only" .-> pihole
  iot -. "ACL: DNS only" .-> pihole
```

Gateway ACLs deny DMZ and IoT traffic into the LAN except the arrows above. Public names are
Cloudflare records kept current by a DDNS container; at home, Pi-hole answers the same names
with the internal addresses, so traffic never hairpins through the router.

## How changes are made

```mermaid
flowchart LR
  edit["edit in git"] --> plan["tofu plan<br/>(never apply a replace/destroy<br/>of an existing CT)"]
  plan --> apply["tofu apply"]
  edit --> check["ansible-playbook --check --diff"]
  check --> run["ansible-playbook"]
  apply --> run
  run --> drift["check run reports changed=0<br/>= code matches reality"]
  edit --> ci["CI: tofu fmt/validate,<br/>ansible-lint, gitleaks"]
```

- [`tofu/`](tofu): one resource per container, pinned IDs/MACs/IPs, Cloudflare DNS (SPF/DMARC "no mail"
  records for domains that never send email). Imported from the running system; no plan diff.
- [`ansible/`](ansible): 23 roles, one play per container, run from the host. Config is managed;
  app data (libraries, databases, metrics) is not, and comes back from backups.
- Grafana is fully provisioned: data source with a pinned UID, dashboards as JSON, alert rules,
  notification policy and the Discord contact point (webhook from the vault). Rules are locked in
  the UI, so the repo is the only place they change.

## Backups

```mermaid
flowchart LR
  pools["ZFS pools<br/>media · bulk"] -- "sanoid snapshots<br/>14 daily · 6 monthly" --> pools
  pools -- "02:30 syncoid" --> backup[("18 TB backup pool<br/>30 daily · 12 monthly")]
  cts["all containers"] -- "03:30 vzdump" --> backup
  backup -- "04:30 restic" --> gdrive[("Google Drive<br/>(encrypted)")]
  host["host /etc, /root,<br/>tofu state"] -- "04:30 restic" --> gdrive
```

The replication and offsite jobs each report to an Uptime Kuma push monitor; Proxmox's own
notifications (vzdump and the rest) go to Discord.

## Disaster recovery

Rebuilding one container (drilled on the monitoring CT):

| Step | | Time |
|---|---|---|
| 1 | Protected vzdump of the CT (or use the newest nightly) | 1:42 |
| 2 | Container destroyed (the simulated loss) | 4 s |
| 3 | `tofu apply`: 1 to add, same ID, MAC and IP | 6 s |
| 4 | Remove the old SSH host key | — |
| 5 | `ansible-playbook site.yml --limit monitoring` on the blank container | 66 s |
| 6 | Extract the app data dirs from the vzdump (`tar --numeric-owner`) | 30 s |
| 7 | Verify: all targets up with history, dashboards, 9 provisioned alert rules, 19/19 monitors, check run `changed=0` | ~2 min |

Lessons from that drill are in the commit history: IDs of imported containers weren't pinned
(a rebuild would have come back under a new ID), a same-day manual vzdump makes retention prune the
nightly one, and a provisioning file Grafana can't read takes all of Grafana down.

## Monitoring and security

- Prometheus scrapes the host (node-exporter, ZFS, SMART), Proxmox and CrowdSec; Grafana alerts on
  pool health and capacity, SMART changes, stale collectors and any scrape target down.
- Uptime Kuma watches every service and every backup job. A script on a separate desktop watches
  the host itself, and a hardware watchdog reboots it if the kernel hangs.
- Guest anomaly alerts: any container or VM holding over 50% CPU for an hour, or pushing steady
  outbound traffic for hours, pages Discord. Added after the
  [2026-11-06 incident](docs/incidents/2026-11-06-plex-compromise.md), where a miner ran unnoticed for 12 days.
- Power: the whole stack runs on a CyberPower 1500 VA UPS. NUT posts power events to Discord and
  powers the host off after 60 s on battery; the router, switch and APs stay up on the UPS for hours,
  and the host comes back with Wake-on-LAN.
- Internet-facing: router IPS in prevent mode, CrowdSec bouncer inside Caddy, everything public on a
  DMZ VLAN. No LAN port is reachable from outside; Jellyfin and Seerr are reached only through the proxy.
- Secrets: Ansible Vault in the repo, rendered to `0600` files on the hosts; a gitleaks scan of the
  full history runs in CI and before every publish.

## Layout

```
tofu/        OpenTofu: containers, VMs, GPU passthrough, firewall rules, Cloudflare DNS
ansible/     inventory, site.yml, 23 roles, group_vars (vault.example.yml here)
scripts/     publish-public.sh, collect.sh (live-config snapshot with secrets scrubbed),
             tofu-env.sh, media-library maintenance scripts
.github/     CI, including docs-check (below)
```

Documentation lives next to the code in the private repo and is rebuilt into a LAN-only wiki
(CT 115); it holds the network map, so it isn't published here. Every agent and human follows
the same rules: docs change in the same PR as the code, and CI fails any PR that touches
`tofu/`, `ansible/`, `scripts/` or `.github/` without adding a changelog entry. In this mirror
that check skips itself, since `docs/` isn't published.

Running it yourself means adapting a lot (IPs, MACs, storage names, bind mounts), but each role is
small and readable. MIT licensed.

## Incidents

- [2026-11-06: Plex container compromised via Plex2Shell](docs/incidents/2026-11-06-plex-compromise.md):
  the one service exposed outside the DMZ was the one that got hit. Contained the same day, no root, no lateral movement.

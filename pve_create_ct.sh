#!/usr/bin/env bash
# pve_create_ct.sh – legt den unprivilegierten Debian-LXC "ha-staging" an.
# Auf dem PROXMOX-HOST als root ausführen. Idempotent: existiert die CTID, passiert nichts.
#
# Beispiel:
#   CTID=150 CT_IP=192.168.1.50/24 CT_GW=192.168.1.1 FW_SUBNET=192.168.1.0/24 ./pve_create_ct.sh
set -Eeuo pipefail

CTID="${CTID:-}"
CT_HOSTNAME="${CT_HOSTNAME:-ha-staging}"
CT_IP="${CT_IP:-}"                 # z. B. 192.168.1.50/24 (feste IP, damit HA "from=" greift)
CT_GW="${CT_GW:-}"                 # z. B. 192.168.1.1
BRIDGE="${BRIDGE:-vmbr0}"
STORAGE="${STORAGE:-local-lvm}"    # Rootfs-Storage
TPL_STORAGE="${TPL_STORAGE:-local}"
DISK_GB="${DISK_GB:-4}"
MEMORY_MB="${MEMORY_MB:-512}"   # 256 MB reicht im Betrieb, apt/dpkg wird damit aber per OOM beendet
SWAP_MB="${SWAP_MB:-256}"
FW_SUBNET="${FW_SUBNET:-}"         # optional: Proxmox-Firewall nur SMB aus diesem Netz

die() { echo "FEHLER: $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "Als root auf dem Proxmox-Host ausführen."
command -v pct >/dev/null || die "pct nicht gefunden – läuft das auf einem Proxmox-Host?"
[[ -n $CTID && -n $CT_IP && -n $CT_GW ]] || die "CTID, CT_IP und CT_GW setzen."

if pct status "$CTID" &>/dev/null; then
    echo "CT $CTID existiert bereits – nichts zu tun."
    exit 0
fi

pveam update >/dev/null
TEMPLATE="$(pveam available --section system | awk '{print $2}' \
    | grep -E '^debian-13-standard_.*_amd64\.tar\.zst$' | sort -V | tail -n1)"
[[ -n $TEMPLATE ]] || die "Kein debian-13-standard-Template gefunden (pveam available prüfen)."

if ! pveam list "$TPL_STORAGE" | grep -q "$TEMPLATE"; then
    pveam download "$TPL_STORAGE" "$TEMPLATE"
fi

# unprivileged=1: Container-root ist auf dem Host UID 100000.
# nesting=1: braucht das systemd von Debian 13 für Namespaces/Sandboxing
#            (sonst z. B. Fehler 226/NAMESPACE bei gehärteten Units).
pct create "$CTID" "${TPL_STORAGE}:vztmpl/${TEMPLATE}" \
    --hostname "$CT_HOSTNAME" \
    --ostype debian \
    --unprivileged 1 \
    --features nesting=1 \
    --cores 1 \
    --memory "$MEMORY_MB" \
    --swap "$SWAP_MB" \
    --rootfs "${STORAGE}:${DISK_GB}" \
    --net0 "name=eth0,bridge=${BRIDGE},ip=${CT_IP},gw=${CT_GW},firewall=1" \
    --timezone host \
    --onboot 1

# Optional: CT-Firewall. Greift nur, wenn die Firewall auf Datacenter-Ebene aktiv ist.
if [[ -n $FW_SUBNET ]]; then
    fw="/etc/pve/firewall/${CTID}.fw"
    if [[ ! -e $fw ]]; then
        cat > "$fw" <<EOF
[OPTIONS]
enable: 1
policy_in: DROP
policy_out: ACCEPT

[RULES]
IN ACCEPT -source ${FW_SUBNET} -p tcp -dport 445 -log nolog
IN ACCEPT -source ${FW_SUBNET} -p tcp -dport 8443 -log nolog
IN ACCEPT -source ${FW_SUBNET} -p icmp -log nolog
EOF
        echo "Firewall-Regeln nach $fw geschrieben."
    fi
fi

pct start "$CTID"
echo "CT $CTID läuft. Weiter IM CONTAINER: pct push $CTID … und pct enter $CTID (Prompt muss root@$CT_HOSTNAME zeigen)"

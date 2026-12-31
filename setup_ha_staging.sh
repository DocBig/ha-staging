#!/usr/bin/env bash
# setup_ha_staging.sh – installiert ha-staging im LXC oder aktualisiert eine bestehende Installation.
# Beim Update bleiben Nutzer, SSH-Key, known_hosts und HA-Ziel aus config.toml sowie das Subnetz
# aus smb.conf erhalten.
#
# Im LXC als root, im entpackten Paketordner ausführen:
#   bash setup_ha_staging.sh
# Neuinstallation, Werte vorgeben:
#   SMB_SUBNET=192.168.1.0/255.255.255.0 HA_HOST=192.168.1.75 HA_PORT=2222 bash setup_ha_staging.sh
set -Eeuo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
cd /   # nie im Paketordner arbeiten (Python-Suchpfad, Rechte von /root)
PREFIX=/opt/ha-staging
CONF_DIR=/etc/ha-staging
STATE_DIR=/var/lib/ha-staging
STAGING=/srv/staging
INSTALL_SMBCLIENT="${INSTALL_SMBCLIENT:-1}"
PURGE_PKGS="${PURGE_PKGS:-postfix}"

log() { printf '[setup] %s\n' "$*"; }
die() { printf '[setup] FEHLER: %s\n' "$*" >&2; exit 1; }
trap 'die "Abbruch in Zeile $LINENO"' ERR

[[ $EUID -eq 0 ]] || die "Als root ausführen."
# Niemals auf dem Proxmox-Host: Das Setup entfernt postfix und installiert Samba.
if [[ -d /etc/pve ]] || command -v pveversion >/dev/null 2>&1 || dpkg -s proxmox-ve &>/dev/null; then
    die "Das ist ein Proxmox-Host. Das Setup gehört in den Container: pct enter <CTID>"
fi
if [[ "$(systemd-detect-virt -c 2>/dev/null || echo none)" == none && ${ALLOW_NON_CONTAINER:-0} != 1 ]]; then
    die "Kein Container erkannt. Gedacht für einen LXC; bewusst trotzdem: ALLOW_NON_CONTAINER=1"
fi
for f in hastage/cli.py hastage/web/app.py etc/smb.conf.in etc/config.toml.in \
         systemd/ha-staging-auto.service.in systemd/ha-staging-auto.timer \
         systemd/ha-staging-web.service.in; do
    [[ -f "$HERE/$f" ]] || die "Datei fehlt im Paket: $f"
done

# --- 0. Locale, dpkg-Reparatur -----------------------------------------------
export LANG=C.UTF-8 LC_ALL=C.UTF-8
unset LANGUAGE
grep -qx 'LANG=C.UTF-8' /etc/default/locale 2>/dev/null || echo 'LANG=C.UTF-8' > /etc/default/locale
export DEBIAN_FRONTEND=noninteractive APT_LISTCHANGES_FRONTEND=none
dpkg --configure -a

# --- 1. Pakete ----------------------------------------------------------------
apt-get update -qq
apt-get -f install -y -qq
pkgs=(samba samba-vfs-modules rsync openssh-client python3 python3-websockets
      python3-fastapi python3-uvicorn python3-jinja2 openssl git ca-certificates)
[[ $INSTALL_SMBCLIENT == 1 ]] && pkgs+=(smbclient)
apt-get install -y -qq --no-install-recommends "${pkgs[@]}"
for p in $PURGE_PKGS; do
    if dpkg -s "$p" &>/dev/null; then log "Entferne $p"; apt-get purge -y -qq "$p"; fi
done
apt-get autoremove -y -qq --purge
python3 -c 'import sys; assert sys.version_info >= (3, 11)' || die "Python >= 3.11 nötig (tomllib)"
python3 -c 'from websockets.sync.client import connect' || die "python3-websockets ohne sync-Client (>= 11 nötig)"
python3 -c 'import fastapi, uvicorn, jinja2' || die "FastAPI/uvicorn/Jinja2 nicht importierbar"

# --- 2. Einstellungen (Update: Werte aus der bestehenden config.toml) ---------
conf_get() {  # conf_get <abschnitt-regex> <schlüssel>: erster Textwert aus config.toml
    [[ -f $CONF_DIR/config.toml ]] || return 0
    sed -nE "/^\\[$1/,/^\\[/ s/^[[:space:]]*$2[[:space:]]*=[[:space:]]*\"([^\"]*)\".*/\\1/p" \
        "$CONF_DIR/config.toml" | head -n1
}
SYNC_USER="${SYNC_USER:-$(conf_get 'general\]' user)}"
SYNC_USER="${SYNC_USER:-ha_stage}"
SSH_KEY="$(conf_get 'targets\.' ssh_key)"
KNOWN_HOSTS="$(conf_get 'targets\.' known_hosts)"
HA_HOST="${HA_HOST:-}"
HA_PORT="${HA_PORT:-22}"
HA_USER="${HA_USER:-root}"
REMOTE_SUDO="${REMOTE_SUDO:-}"

if [[ -z ${SMB_SUBNET:-} && -f /etc/samba/smb.conf ]]; then
    SMB_SUBNET="$(sed -nE 's/^[[:space:]]*hosts allow[[:space:]]*=[[:space:]]*127\.0\.0\.1[[:space:]]+([0-9./]+).*/\1/p' /etc/samba/smb.conf | head -n1)"
fi
# Bestehende config.toml: Host/Port von dort anzeigen (wird nicht überschrieben)
if [[ -z $HA_HOST && -f $CONF_DIR/config.toml ]]; then
    HA_HOST="$(sed -nE 's/^[[:space:]]*host[[:space:]]*=[[:space:]]*"([^"<]*)".*/\1/p' "$CONF_DIR/config.toml" | head -n1)"
    _p="$(sed -nE '/^\[targets\./,/^\[/ s/^[[:space:]]*port[[:space:]]*=[[:space:]]*([0-9]+).*/\1/p' "$CONF_DIR/config.toml" | head -n1)"
    [[ -n $_p ]] && HA_PORT=$_p
fi
[[ -n ${SMB_SUBNET:-} ]] || die "SMB_SUBNET setzen, z. B. SMB_SUBNET=192.168.1.0/255.255.255.0"
[[ $SMB_SUBNET =~ ^[0-9.]+/[0-9.]+$ ]] || die "SMB_SUBNET ungültig: $SMB_SUBNET"
log "Sync-Nutzer: $SYNC_USER · Subnetz: $SMB_SUBNET · HA: ${HA_HOST:-<noch offen>}:$HA_PORT"

# --- 3. Nutzer ----------------------------------------------------------------
if ! id -u "$SYNC_USER" &>/dev/null; then
    log "Lege Systemnutzer $SYNC_USER an"
    useradd --system --user-group --home-dir "$STATE_DIR" --create-home \
            --shell /usr/sbin/nologin "$SYNC_USER"
fi
usermod --shell /usr/sbin/nologin "$SYNC_USER"
passwd --lock "$SYNC_USER" >/dev/null
USER_HOME="$(getent passwd "$SYNC_USER" | cut -d: -f6)"

# --- 4. Verzeichnisse -----------------------------------------------------------
install -d -m 0755 -o root -g root "$PREFIX" "$CONF_DIR" "$CONF_DIR/projects.d"
install -d -m 0750 -o "$SYNC_USER" -g "$SYNC_USER" "$STATE_DIR" "$STATE_DIR/backups" "$STATE_DIR/locks"
install -d -m 0700 -o "$SYNC_USER" -g "$SYNC_USER" "$STATE_DIR/web"
install -d -m 0750 -o "$SYNC_USER" -g "$SYNC_USER" "$USER_HOME"
install -d -m 0700 -o "$SYNC_USER" -g "$SYNC_USER" "$USER_HOME/.ssh"
install -d -m 0755 -o "$SYNC_USER" -g "$SYNC_USER" "$STAGING" "$STAGING/integrations" "$STAGING/cards"

# --- 5. SSH-Key ------------------------------------------------------------------
SSH_KEY="${SSH_KEY:-$USER_HOME/.ssh/id_ed25519_ha}"
KNOWN_HOSTS="${KNOWN_HOSTS:-$USER_HOME/.ssh/known_hosts}"
if [[ ! -f $SSH_KEY ]]; then
    log "Erzeuge SSH-Key $SSH_KEY"
    runuser -u "$SYNC_USER" -- ssh-keygen -q -t ed25519 -N '' \
        -C "${SYNC_USER}@$(hostname)-ha-deploy" -f "$SSH_KEY"
fi
touch "$KNOWN_HOSTS"
chown "$SYNC_USER:$SYNC_USER" "$KNOWN_HOSTS"
chmod 0600 "$KNOWN_HOSTS"

# --- 6. Programm ----------------------------------------------------------------------
rm -rf "$PREFIX/hastage.new"
cp -r "$HERE/hastage" "$PREFIX/hastage.new"
find "$PREFIX/hastage.new" -name '__pycache__' -prune -exec rm -rf {} +
rm -rf "$PREFIX/hastage"
mv "$PREFIX/hastage.new" "$PREFIX/hastage"
chown -R root:root "$PREFIX"
chmod -R u=rwX,go=rX "$PREFIX"
cat > /usr/local/bin/stage <<'EOF'
#!/bin/sh
# ha-staging CLI
# -P: aktuelles Verzeichnis nicht in den Suchpfad (sonst greift z. B. ein entpacktes Paket in ./hastage)
PYTHONPATH=/opt/ha-staging exec /usr/bin/python3 -P -m hastage "$@"
EOF
chmod 0755 /usr/local/bin/stage

# --- 7. Konfiguration --------------------------------------------------------------------
render() {  # render <vorlage> <ziel>
    sed -e "s|@SYNC_USER@|$SYNC_USER|g" -e "s|@HA_HOST@|${HA_HOST:-<HA_IP>}|g" \
        -e "s|@HA_PORT@|$HA_PORT|g" -e "s|@HA_USER@|$HA_USER|g" \
        -e "s|@REMOTE_SUDO@|$REMOTE_SUDO|g" -e "s|@SSH_KEY@|$SSH_KEY|g" \
        -e "s|@KNOWN_HOSTS@|$KNOWN_HOSTS|g" -e "s|@SMB_SUBNET@|$SMB_SUBNET|g" "$1" > "$2"
}
if [[ ! -f $CONF_DIR/config.toml ]]; then
    render "$HERE/etc/config.toml.in" "$CONF_DIR/config.toml"
    chmod 0644 "$CONF_DIR/config.toml"
    log "Konfiguration angelegt: $CONF_DIR/config.toml"
fi
for s in "$HERE"/etc/projects.d/*.sample; do
    install -m 0644 "$s" "$CONF_DIR/projects.d/"
done
if [[ ! -f $CONF_DIR/ha_token ]]; then
    install -m 0600 -o "$SYNC_USER" -g "$SYNC_USER" /dev/null "$CONF_DIR/ha_token"
fi
if [[ ! -f $CONF_DIR/git_token ]]; then
    install -m 0600 -o "$SYNC_USER" -g "$SYNC_USER" /dev/null "$CONF_DIR/git_token"
fi

# --- 8. Samba ---------------------------------------------------------------------------
TMP_SMB="$(mktemp)"
render "$HERE/etc/smb.conf.in" "$TMP_SMB"
sed -i "s|<DEIN_SUBNETZ>/<NETZMASKE>|$SMB_SUBNET|" "$TMP_SMB"
if [[ -f /etc/samba/smb.conf ]] && ! cmp -s "$TMP_SMB" /etc/samba/smb.conf; then
    bak="/etc/samba/smb.conf.bak.$(date +%Y%m%d-%H%M%S)"
    cp -a /etc/samba/smb.conf "$bak"
    log "Alte smb.conf gesichert: $bak"
fi
install -m 0644 -o root -g root "$TMP_SMB" /etc/samba/smb.conf
rm -f "$TMP_SMB"
testparm -s >/dev/null 2>&1 || { testparm -s; die "testparm meldet Fehler."; }
systemctl disable --now nmbd.service &>/dev/null || true
systemctl mask nmbd.service samba-ad-dc.service &>/dev/null || true
systemctl enable smbd.service >/dev/null
systemctl restart smbd.service
if ! pdbedit -L 2>/dev/null | cut -d: -f1 | grep -qx "$SYNC_USER"; then
    if [[ -t 0 ]]; then
        log "Samba-Passwort für $SYNC_USER setzen:"
        smbpasswd -a "$SYNC_USER"
    else
        log "WARNUNG: kein TTY – Passwort später setzen: smbpasswd -a $SYNC_USER"
    fi
fi

# --- 9. Weboberfläche: Zertifikat und Passwort ---------------------------------------------
WEB_DIR="$STATE_DIR/web"
if [[ ! -f $WEB_DIR/cert.pem || ! -f $WEB_DIR/key.pem ]]; then
    CT_IPS="$(hostname -I 2>/dev/null || true)"
    SAN="DNS:$(hostname),DNS:localhost,IP:127.0.0.1"
    for ip in $CT_IPS; do [[ $ip =~ ^[0-9.]+$ ]] && SAN="$SAN,IP:$ip"; done
    log "Erzeuge selbstsigniertes Zertifikat (10 Jahre) für $SAN"
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -days 3650 -nodes \
        -subj "/CN=$(hostname)" -addext "subjectAltName=$SAN" \
        -keyout "$WEB_DIR/key.pem" -out "$WEB_DIR/cert.pem" 2>/dev/null
    chown "$SYNC_USER:$SYNC_USER" "$WEB_DIR/key.pem" "$WEB_DIR/cert.pem"
    chmod 0600 "$WEB_DIR/key.pem"; chmod 0644 "$WEB_DIR/cert.pem"
fi
if [[ ! -f $WEB_DIR/passwd ]]; then
    if [[ -t 0 ]]; then
        log "Passwort für die Weboberfläche setzen (mind. 10 Zeichen):"
        tries=0
        until /usr/local/bin/stage web-passwd; do
            tries=$((tries + 1))
            if (( tries >= 3 )); then log "WARNUNG: Passwort nicht gesetzt – später: stage web-passwd"; break; fi
            log "Bitte erneut versuchen."
        done
    else
        log "WARNUNG: kein TTY – Passwort später setzen: stage web-passwd"
    fi
fi

# --- 10. systemd ------------------------------------------------------------------------
render "$HERE/systemd/ha-staging-auto.service.in" /etc/systemd/system/ha-staging-auto.service
render "$HERE/systemd/ha-staging-web.service.in" /etc/systemd/system/ha-staging-web.service
install -m 0644 "$HERE/systemd/ha-staging-auto.timer" /etc/systemd/system/ha-staging-auto.timer
chmod 0644 /etc/systemd/system/ha-staging-auto.service /etc/systemd/system/ha-staging-web.service
systemctl daemon-reload
systemctl enable ha-staging-web.service >/dev/null
systemctl restart ha-staging-web.service
# Timer bewusst nicht aktiviert: systemctl enable --now ha-staging-auto.timer

# --- 11. PATH für pct enter ---------------------------------------------------------------
if ! grep -q 'ha-staging: PATH' /root/.bashrc 2>/dev/null; then
    # shellcheck disable=SC2016  # $PATH soll wörtlich in .bashrc landen
    printf '\n# ha-staging: PATH fuer pct enter ergaenzen\nexport PATH="/usr/local/sbin:/usr/local/bin:$PATH"\n' >> /root/.bashrc
fi

# --- 12. Abschluss ---------------------------------------------------------------------------
CT_IP1="$(hostname -I | awk '{print $1}')"
WEB_PORT="$(sed -nE 's/^[[:space:]]*port[[:space:]]*=[[:space:]]*([0-9]+).*/\1/p' "$CONF_DIR/config.toml" | tail -n1)"
log "Fertig. Share: \\\\$CT_IP1\\staging · Weboberfläche: https://$CT_IP1:${WEB_PORT:-8443}"
if grep -q '<HA_IP>' "$CONF_DIR/config.toml"; then
    log "Noch offen: host/port in $CONF_DIR/config.toml eintragen"
fi
[[ -s $CONF_DIR/ha_token ]] || log "Für Cards: Long-Lived-Token in $CONF_DIR/ha_token ablegen"
log "Public Key für die HA-SSH-App:"
cat "${SSH_KEY}.pub"
log "Prüfung (stage check):"
/usr/local/bin/stage check || log "stage check meldet Punkte – siehe oben"

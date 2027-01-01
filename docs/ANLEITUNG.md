# ha-staging – Anleitung

[Kurzfassung](../README.de.md) · [English](../README.md)

Ein minimaler Debian-LXC auf Proxmox stellt einen SMB-Share `staging` bereit. Darin liegt pro
Projekt ein Ordner. Mit der CLI `stage` prüfst du einen Stand, rollst ihn per rsync über SSH in
die Home-Assistant-OS-VM aus, sicherst den vorherigen Stand und spielst ihn bei Bedarf zurück.
Bei Cards setzt `stage` zusätzlich die Lovelace-Ressource auf `?v=<hash>`, damit der Browser die
neue Version lädt. Alles, was die CLI kann, geht auch über eine Weboberfläche unter
`https://<LXC_IP>:8443`.

Stand 2.3.0 (01.01.2027) · Kern, CLI und Weboberfläche

---

## Inhalt

1. [Anwendungsszenario](#1-anwendungsszenario)
2. [Architektur und Ablage](#2-architektur-und-ablage)
3. [Neuinstallation Schritt für Schritt](#3-neuinstallation-schritt-für-schritt)
4. [Projekte anlegen](#4-projekte-anlegen)
4a. [Quelle Git (Gitea, GitHub)](#4a-quelle-git-gitea-github)
5. [Befehle](#5-befehle)
6. [Cards und Lovelace-Ressourcen](#6-cards-und-lovelace-ressourcen)
7. [Neustart bündeln](#7-neustart-bündeln)
8. [Backups und Rollback](#8-backups-und-rollback)
9. [Timer-Betrieb](#9-timer-betrieb)
9a. [Weboberfläche](#9a-weboberfläche)
10. [Konfigurationsreferenz](#10-konfigurationsreferenz)
11. [Sicherheitskonzept](#11-sicherheitskonzept)
12. [Fehlerbilder](#12-fehlerbilder)

Änderungen je Version: [CHANGELOG.md](../CHANGELOG.md)

---

## 1. Anwendungsszenario

Du arbeitest parallel an mehreren Projekten, z. B. an den Integrationen `weather_station` und
`door_sensor` und an der `energy-card`. Jedes Projekt hat seinen eigenen
Ordner im Share, eigene Backups und einen eigenen Verlauf.

**Ein typischer Abend:**

1. Am Mac speicherst du Änderungen in `smb://192.168.1.70/staging/integrations/weather_station`
   und in `…/cards/energy-card`.
2. Überblick im Container:
   ```bash
   stage list
   ```
   ```
   weather_station  integration  GEÄNDERT    abgeglichen 2026-12-22 21:23:28  Backups 2
   energy-card      card         GEÄNDERT    abgeglichen 2026-12-21 18:05:12  Backups 10
   door_sensor      integration  synchron    abgeglichen 2026-12-22 21:22:40  Backups 6
   ```
3. Prüfen, was sich auf HA ändern würde:
   ```bash
   stage n weather_station energy-card
   ```
4. Beide ausrollen, danach **ein einziger** Neustart (die Card braucht keinen):
   ```bash
   stage deploy weather_station energy-card --restart
   ```
   Die Card-Ressource steht danach auf `/local/dev/energy-card/energy-card.js?v=<hash>`.
   Ein normales Neuladen des Dashboards zeigt die neue Version.
5. Log kontrollieren:
   ```bash
   stage log weather_station
   ```
6. Wenn etwas schiefgeht:
   ```bash
   stage rollback weather_station --restart
   ```

**Dasselbe im Browser:** `https://192.168.1.70:8443` → Übersicht mit einer Kachel pro Projekt
(gelb = geändert) → Projekt öffnen → **Dry-Run** (Dateiliste, Diff pro Datei) → **Deploy** mit
Haken „Neustart vormerken“. Oben erscheint ein Banner mit Countdown. Folgen 30 Sekunden lang
keine weiteren Deploys, startet HA einmal neu. Über **Jetzt neu starten** geht es sofort, über
**Verwerfen** gar nicht.

## 2. Architektur und Ablage

```
Mac/PC ──SMB3──▶ LXC ha-staging (CT 150) ──rsync/SSH (Key, from= + restrict)──▶ HA-OS-VM
Browser ─HTTPS:8443─▶ /srv/staging/…         ──WebSocket (Token, nur Cards)──▶ :8123
Git-Server ◀─HTTPS (nur lesen)─ LXC        (optional, stage pull)
```

| Pfad | Inhalt |
|---|---|
| `/srv/staging/integrations/<domain>/` | Staging je Integration (Share `staging`) |
| `/srv/staging/cards/<name>/` | Staging je Card |
| `/etc/ha-staging/config.toml` | Grundkonfiguration und Ziele (`[targets.prod]`) |
| `/etc/ha-staging/projects.d/<name>.toml` | ein Projekt pro Datei |
| `/etc/ha-staging/ha_token` | Long-Lived-Token (0600, Sync-Nutzer) |
| `/etc/ha-staging/git_token` | Git-Token, nur Leserecht (0600, Sync-Nutzer) |
| `/var/lib/ha-staging/git/<projekt>.git` | Zwischenspeicher für `stage pull`, darf gelöscht werden |
| `/var/lib/ha-staging/state.db` | Verlauf und vorgemerkter Neustart (SQLite) |
| `/var/lib/ha-staging/backups/<projekt>/<JJJJMMTT-hhmmss>/` | Backups, `latest` als Symlink |
| `/var/lib/ha-staging/web/` | Zertifikat, Schlüssel, Passwort-Hash, Sitzungsgeheimnis (0600) |
| `/opt/ha-staging/hastage/` | Programm (Python; Debian-Pakete `python3-websockets`, `python3-fastapi`, `python3-uvicorn`, `python3-jinja2`) |
| `/usr/local/bin/stage` | CLI |

Ein neuer Ordner im Share wird erst durch eine Projektdatei zum Projekt. So landet nie
versehentlich etwas auf HA.

**Paketinhalt:** `setup_ha_staging.sh` (Installation, Update), `pve_create_ct.sh`
(Container auf dem Proxmox-Host anlegen), `hastage/` (Programm, darin `web/` für die
Oberfläche), `etc/` (Vorlagen für `smb.conf` und `config.toml`, Beispielprojekte), `systemd/`
(Web-Dienst und Timer), `docs/` (diese Anleitung), `tests/`.

## 3. Neuinstallation Schritt für Schritt

Beispielwerte: CT 150, Container-IP `192.168.1.70`, HA-VM `192.168.1.75`, SSH-App-Port `2222`.

**1. Container anlegen (Proxmox-Host):**
```bash
wget https://github.com/DocBigs-Lab/ha-staging/releases/download/v2.3.0/ha-staging-2.3.0.tar.gz
tar -xzf ha-staging-2.3.0.tar.gz && cd ha-staging
CTID=150 CT_IP=192.168.1.70/24 CT_GW=192.168.1.1 FW_SUBNET=192.168.1.0/24 ./pve_create_ct.sh
```
Der Container bekommt 512 MB RAM und 256 MB Swap. Mit `FW_SUBNET` erlaubt die CT-Firewall nur
SMB (445), die Weboberfläche (8443) und ICMP aus diesem Netz. Das greift nur, wenn die
Proxmox-Firewall auf Datacenter-Ebene aktiv ist.

**2. Paket hineinkopieren und Setup ausführen – im Container, nicht auf dem Host:**
```bash
pct push 150 ../ha-staging-2.3.0.tar.gz /root/ha-staging-2.3.0.tar.gz
pct exec 150 -- tar -xzf /root/ha-staging-2.3.0.tar.gz -C /root
pct enter 150
cd /root/ha-staging
SMB_SUBNET=192.168.1.0/255.255.255.0 HA_HOST=192.168.1.75 HA_PORT=2222 bash setup_ha_staging.sh
```
Nach `pct enter 150` muss der Prompt `root@ha-staging` zeigen. Auf dem Proxmox-Host verweigert das Setup ab 2.1.2 den Start, weil es dort postfix entfernen und Samba installieren würde.

Das Setup fragt nach zwei Passwörtern:
- das **Samba-Passwort** für den Share, Nutzer `ha_stage`
- das **Passwort der Weboberfläche**, mindestens 10 Zeichen

Am Ende stehen dort der Public Key und die Adressen. `stage check` meldet zu diesem Zeitpunkt
noch „Host key verification failed“ und „Token-Datei leer“. Das ist richtig, die beiden
folgenden Schritte beheben es.

**3. HA-App einrichten:** Den ausgegebenen Public Key mit `from="192.168.1.70",restrict` in die
App „Advanced SSH & Web Terminal“ eintragen (Konfiguration siehe 12.1), Port `2222` setzen und
die App neu starten.

**4. Host-Key übernehmen** (im Container, Fingerprint mit dem App-Log vergleichen):
```bash
ssh-keyscan -t ed25519 -p 2222 192.168.1.75 2>/dev/null > /tmp/ha_key
ssh-keygen -lf /tmp/ha_key
cat /tmp/ha_key >> /var/lib/ha-staging/.ssh/known_hosts
```

**5. Token für Cards** (HA → Profil → Sicherheit → Langlebige Zugangstoken):
```bash
read -rs T && printf '%s\n' "$T" > /etc/ha-staging/ha_token && unset T
stage check        # erwartet: SSH und rsync OK, HA-API OK
```

**6. Erstes Projekt anlegen:**
```bash
printf 'name = "weather_station"\ntype = "integration"\n' > /etc/ha-staging/projects.d/weather_station.toml
systemctl restart ha-staging-web
```
Am Mac `smb://192.168.1.70/staging` verbinden und den Inhalt der Integration nach
`integrations/weather_station/` kopieren. Den Ordner legt das Setup nicht an, du erstellst ihn
im Finder.

**7. Abgleich:**
```bash
stage n weather_station
```
Liegt die Integration schon auf HA und ist identisch, zeigt das „keine Änderungen“, und der
Zustand steht auf „synchron“. Danach `https://192.168.1.70:8443` im Browser öffnen. Das
selbstsignierte Zertifikat musst du einmal bestätigen.

**Prüfliste nach der Installation:**
- [ ] `systemctl status ha-staging-web` → active (running)
- [ ] `testparm -s` ohne Fehler, `systemctl is-enabled nmbd` → masked
- [ ] `stage check` → SSH und rsync OK, HA-API OK
- [ ] Anmeldung im Browser klappt, nach 5 falschen Versuchen ist 2 Minuten gesperrt
- [ ] Am Mac lässt sich in den Share kopieren, ohne Fehler -43
- [ ] Dry-Run und Deploy im Browser, Banner mit Countdown, Neustart läuft einmal
- [ ] `stage rollback <projekt>` stellt den vorigen Stand her

**Aktualisieren:** Neues Paket wie in Schritt 2 in den Container kopieren, auspacken und
`bash setup_ha_staging.sh` ohne weitere Angaben erneut ausführen. Konfiguration, Projekte, Token, Passwort, Zertifikat und Backups bleiben erhalten.

## 4. Projekte anlegen

Eine Datei pro Projekt in `/etc/ha-staging/projects.d/`. Vorlagen liegen dort als `*.sample`.

**Integration** (`door_sensor.toml`):
```toml
name = "door_sensor"
type = "integration"
```
Staging-Ordner: `/srv/staging/integrations/door_sensor/`, Ziel:
`/config/custom_components/door_sensor/`.

**Card** (`energy-card.toml`):
```toml
name = "energy-card"
type = "card"
```
Staging-Ordner: `/srv/staging/cards/energy-card/`, Ziel:
`/config/www/dev/energy-card/`, Ressource:
`/local/dev/energy-card/energy-card.js?v=<hash>`.

Den Ordner im Share legst du am Mac an und kopierst den **Inhalt** hinein. Danach:
```bash
stage list && stage n <name>
systemctl restart ha-staging-web    # damit die Weboberfläche das neue Projekt kennt
```
`stage list` meldet Fehler in Projektdateien sofort, z. B. einen unzulässigen Namen, ein Ziel
unter `www/community/` oder zwei Projekte mit demselben Ziel.

## 4a. Quelle Git (Gitea, GitHub)

Statt über den Share kann ein Projekt seinen Stand aus einem Git-Repo holen. Der Abruf füllt nur
das Staging. Auf HA landet erst etwas, wenn du deployst.

```
git push ──▶ Gitea ◀──stage pull── Staging ──Dry-Run, Deploy──▶ HA
```

**Einmalig einrichten** (im Container als root):

1. In Gitea unter Einstellungen → Anwendungen einen Token erzeugen, der Repositories nur lesen
   darf, und ablegen:
   ```bash
   read -rs T && printf '%s\n' "$T" > /etc/ha-staging/git_token && unset T
   ```
2. In `/etc/ha-staging/config.toml` ergänzen (bei einem Update fehlt der Abschnitt noch):
   ```toml
   [git]
   url = "https://gitea.example.lan"
   token_file = "/etc/ha-staging/git_token"
   ```

**Projektdatei** (`weather_station.toml`):
```toml
name = "weather_station"
type = "integration"
repo = "https://gitea.example.lan/ich/weather_station.git"
branch = "main"
path = "custom_components/weather_station"
```
Bei Integrationen ist `path` mit `custom_components/<domain>` vorbelegt. Bei Cards ist er
Pflicht: ein Ordner (`"dist"`) oder eine einzelne Datei (`"energy-card.js"`). Mit `"."`
kommt das ganze Repo ins Staging und nach dem Deploy unter `/local/`, wo HA es ohne Anmeldung
ausliefert.

Danach `systemctl restart ha-staging-web` und `stage check`.

**Ablauf:** `git push`, dann **Aus Git holen** (oder `stage pull weather_station`), Dry-Run,
Deploy. Der Verlauf nennt den Commit.

**Anderen Zweig testen:** Auf der Projektseite den Zweig neben **Aus Git holen** wählen und holen,
oder auf der Konsole:
```bash
stage branches weather_station                  # Zweige im Repo
stage pull weather_station --branch feature/x   # Test-Zweig holen
stage pull weather_station --branch main        # zurück zum Standard
```
- Die Auswahl gilt für dieses Projekt, bis du einen anderen Zweig holst, auch für „Holen“ auf der
  Kachel und `stage pull` ohne `--branch`. Die Projektdatei bleibt unverändert, ihr `branch` ist
  der Standard.
- Ein Test-Zweig ist auf Kachel und Projektseite markiert und steht beim Deploy im Verlauf.
- Zurück zum Standard heißt: `main` holen und **erneut deployen**. Vorher läuft auf HA weiter der
  Test-Stand.

**Regeln für den Abruf:**

- **Geprüft wird vor der Übernahme.** Besteht der Commit die Prüfungen nicht, bleibt das Staging,
  wie es war.
- **Handänderungen sind geschützt.** Liegt im Staging etwas, das weder aus Git stammt noch je
  deployt wurde, bricht der Abruf ab. Überschreiben: `stage pull --force` oder die Rückfrage in
  der Weboberfläche bestätigen.
- **In der Weboberfläche gehört zu jedem Deploy ein Dry-Run.** Ändert sich das Staging danach,
  ist ein neuer nötig. `stage deploy` auf der Konsole verlangt das nicht.
- **`DEPLOY_READY` aus dem Repo wird ignoriert**, Symlinks und Submodule werden übersprungen.
  Dateien mit `export-ignore` in `.gitattributes` fehlen im Abruf.
- **GitHub** geht genauso, mit `url = "https://github.com"` und einem Fine-grained Token (Contents:
  Read-only). Öffentliche Repos brauchen weder `url` noch Token. Es gibt nur einen Token, also nur
  einen Server mit privaten Repos.
- Abgerufen wird nur auf Anstoß. Einen Timer oder Webhook gibt es noch nicht.

## 5. Befehle

| Befehl | Wirkung |
|---|---|
| `stage list` | alle Projekte mit Zustand, vorgemerkter Neustart |
| `stage status <p>` | Details: Pfade, Hashes, letzte Aktion, Backups, Ressource |
| `stage pull <p…> [--branch <zweig>] [--force]` | Stand aus Git ins Staging holen, HA bleibt unberührt (Abschnitt 4a) |
| `stage branches <p>` | Zweige im Git-Repo, mit Standard und aktueller Auswahl |
| `stage n <p…>` / `stage dry-run <p…>` | prüfen und zeigen, was sich ändern würde |
| `stage deploy <p…>` | prüfen, Backup ziehen, synchronisieren; bei Cards Ressource setzen |
| `stage deploy <p…> --restart` | danach ein gebündelter Neustart (`ha core check` + `ha core restart`) |
| `stage deploy <p…> --defer-restart` | Neustart nur vormerken |
| `stage deploy <p> --no-delete` | auf HA nichts löschen |
| `stage restart` | vorgemerkten Neustart ausführen (`--force`: auch ohne Vormerkung) |
| `stage rollback <p> [latest\|JJJJMMTT-hhmmss] [--restart]` | Backup zurückspielen |
| `stage backups <p>` | Backups auflisten |
| `stage log <p> [-n 40]` | HA-Log, gefiltert auf Domain bzw. Card-Namen |
| `stage history [<p>] [--limit 20]` | Verlauf |
| `stage auto` | alle Projekte mit `DEPLOY_READY` deployen (Timer) |
| `stage check` | Konfiguration, SSH/rsync, HA-API und Git-Repos prüfen |
| `stage web` | Weboberfläche starten (macht der Dienst `ha-staging-web`) |
| `stage web-passwd` | Passwort der Weboberfläche setzen oder ändern |

Als root gestartet, wechselt `stage` selbst zum Sync-Nutzer. Exit-Codes: 0 OK, 1 Fehler,
2 Konfigurationsfehler.

**Zustände in `stage list`:**

| Zustand | Bedeutung |
|---|---|
| synchron | Staging entspricht dem zuletzt deployten oder per Dry-Run bestätigten Stand |
| GEÄNDERT | Staging weicht davon ab |
| FEHLER | die letzte Aktion ist fehlgeschlagen (Prüfung, rsync, Neustart) |
| unbekannt (Dry-Run) | noch kein Verlauf; ein Dry-Run ohne Änderungen setzt „synchron“ |
| Staging leer | Ordner fehlt oder ist leer |

**Dry-Run-Ausgabe:** `+ neu`, `~ geändert`, `- gelöscht`, `+ Ordner`. Verglichen wird per
Prüfsumme (`--checksum`). Ein nur abweichender Zeitstempel zählt also nicht als Änderung.

**Prüfungen vor jedem Dry-Run, Deploy und Rollback:**
- **Integration:** `manifest.json` ist gültiges JSON, `domain` stimmt, `version` ist gesetzt,
  `__init__.py` ist vorhanden. Alle `.py`-Dateien werden syntaktisch geprüft, alle übrigen
  `.json`-Dateien müssen gültig sein.
- **Card:** Die Einstiegsdatei (`<name>.js`) ist vorhanden und nicht leer.

## 6. Cards und Lovelace-Ressourcen

- Ziel ist `www/dev/<name>/`, nicht der HACS-Ordner `www/community/`. Sonst überschreibt ein
  HACS-Update deinen Stand oder umgekehrt. Ist die Card zusätzlich über HACS installiert, wird
  die HACS-Ressource während der Entwicklung entfernt oder deaktiviert, damit sie nicht doppelt
  geladen wird.
- Nach dem Deploy sucht `stage` über die WebSocket-API die Ressource mit genau dieser URL
  (ohne `?…`). Ist sie vorhanden, setzt es `?v=<erste 8 Zeichen des Staging-Hashs>`. Fehlt sie,
  legt es sie als `module` an.
- Voraussetzung: Die Dashboards laufen im UI-Modus (Storage), und es gibt einen Token mit
  Admin-Rechten. Im YAML-Modus meldet `stage` das, die Dateien sind trotzdem deployt.
- Klappt die Aktualisierung nicht (Token falsch, HA nicht erreichbar), ist der Deploy trotzdem
  erfolgreich. `stage` warnt dann („Ressource NICHT aktualisiert“), und im Browser hilft Strg+F5.
- Mit `resource = "off"` in der Projektdatei rührt `stage` die Ressourcen nicht an.

## 7. Neustart bündeln

- Nur Integrationen merken einen Neustart vor, und nur wenn sich wirklich etwas geändert hat.
  Cards brauchen keinen.
- `stage deploy a b c --restart` rollt alle aus und startet danach genau einmal neu.
- `--defer-restart` sammelt Vormerkungen über mehrere Aufrufe. `stage restart` führt sie aus.
- Vor jedem Neustart läuft `ha core check`. Schlägt er fehl, gibt es keinen Neustart, die
  Vormerkung bleibt stehen, und der Fehler landet im Verlauf.

## 8. Backups und Rollback

- Vor jedem Deploy wird der aktuelle HA-Stand nach
  `/var/lib/ha-staging/backups/<projekt>/<Zeitstempel>/` gezogen. Unveränderte Dateien sind
  Hardlinks auf das vorige Backup, das spart Platz.
- `latest` zeigt immer auf den Stand **vor dem letzten Deploy**. Auch ein Rollback sichert
  vorher, verschiebt `latest` aber nicht. Ein zweites `stage rollback <p>` ändert also nichts
  mehr und macht den ersten Rollback nicht rückgängig.
- Behalten werden `keep_backups` Stände (Standard 10). Das `latest`-Ziel wird nie gelöscht.
- Ein Backup wird vor dem Zurückspielen genauso geprüft wie ein Staging-Stand.
- Gibt es auf HA noch keinen Stand (erstes Deploy), wird kein Backup angelegt.

## 9. Timer-Betrieb

Wer ohne Konsole arbeiten will: Lege eine leere Datei `DEPLOY_READY` in den Projektordner.
`stage auto` deployt alle markierten Projekte und entfernt den Marker nach Erfolg. Übertragen
wird er nie. Integrationen werden nur zum Neustart vorgemerkt, es sei denn,
`auto_restart = true` steht in `config.toml`.

```bash
systemctl enable --now ha-staging-auto.timer     # alle 2 Minuten
journalctl -u ha-staging-auto -f
```

## 9a. Weboberfläche

Adresse: `https://<LXC_IP>:8443`. Der Dienst `ha-staging-web` läuft als Sync-Nutzer, die
Python-Pakete kommen aus Debian, Node gibt es nicht.

| Seite | Inhalt |
|---|---|
| **Projekte** | Kachel pro Projekt mit Zustand (synchron, geändert, Fehler, Abgleich offen), Filter Integrationen/Cards, Dry-Run und Deploy direkt aus der Kachel, letzte Aktivität |
| **Projektseite** | Dry-Run mit Dateiliste (neu, geändert, gelöscht) und Diff pro Datei (HA → Staging); Prüfungen; Backups mit Diff gegen den Staging-Stand und Rollback; Verlauf; Status mit Hashes; HA-Log gefiltert auf das Projekt; Rollback auf `latest` |
| **Verlauf** | die letzten 200 Aktionen aller Projekte |
| **Einstellungen** | Ziele, Token vorhanden ja/nein, Projekte, Web-Einstellungen, „Verbindung prüfen“ (= `stage check`) |

- **Git-Projekte:** Kachel und Projektseite zeigen den geholten Commit und den Knopf „Holen“ bzw.
  „Aus Git holen“. Deploy ist erst nach einem passenden Dry-Run frei (Abschnitt 4a).
- **Live-Ausgabe:** Jede Aktion läuft im Hintergrund. Die Ausgabe erscheint unten in einer
  Konsole, genau wie in der CLI. Sie bleibt offen, bis du sie schließt (auch mit Esc). Die Seite dahinter
  aktualisiert sich von selbst. Pro Projekt läuft immer nur ein
  Vorgang, ein Neustart sperrt alle anderen.
- **Gebündelter Neustart:**
  - Deploy mit „Neustart vormerken“ setzt eine Vormerkung, der Banner zeigt den Countdown.
  - Nach `restart_delay` Sekunden ohne weiteren Deploy laufen `ha core check` und ein Neustart
    (Standard 30, `0` = nur manuell).
  - Scheitert der Check, gibt es keinen Neustart und auch keine automatische Wiederholung,
    bis der nächste Deploy kommt. Der Banner nennt dann den Grund.
  - Während des Neustarts (meist 1–2 Minuten) zeigt der Banner „Neustart läuft …“. Über
    „Ausgabe anzeigen“ siehst du die Ausgabe live, danach aktualisiert sich die Seite selbst.
- **Cards** merken keinen Neustart vor. Nach dem Deploy steht die Ressource auf `?v=<hash>`.
- **Neue Projekte** erkennt die Oberfläche nach `systemctl restart ha-staging-web`.
- **Sicherheit:**
  - Ein Passwort (scrypt-Hash), Session-Cookie `Secure`, `HttpOnly`, `SameSite=Strict`,
    gültig 12 h.
  - CSRF-Token und Origin-Prüfung bei jeder Aktion. Nach 5 Fehlversuchen ist eine IP
    2 Minuten gesperrt.
  - Strenge Content-Security-Policy: nur eigene Dateien, keine Inline-Skripte, keine externen
    Quellen.
  - Die Oberfläche ruft ausschließlich den Kern mit festen Aktionen auf. Projektnamen und
    Backups werden gegen die Konfiguration geprüft.
- **Zugang von unterwegs:** über WireGuard ins LAN. Die Oberfläche gehört nicht ins Internet.
- **Passwort vergessen:** `stage web-passwd` im Container.
- **Eigenes Zertifikat:** `/var/lib/ha-staging/web/cert.pem` und `key.pem` ersetzen (Besitzer
  Sync-Nutzer, `key.pem` 0600), dann `systemctl restart ha-staging-web`.
- **Logs des Dienstes:** `journalctl -u ha-staging-web`.

## 10. Konfigurationsreferenz

**`config.toml`**

| Schlüssel | Standard | Bedeutung |
|---|---|---|
| `general.user` | `ha_stage` | Sync-Nutzer |
| `general.staging_root` | `/srv/staging` | Share-Wurzel |
| `general.state_dir` | `/var/lib/ha-staging` | Verlauf, Backups, Locks |
| `general.keep_backups` | 10 | Backups je Projekt |
| `general.max_delete` | 50 | Abbruch über dieser Anzahl Löschungen |
| `general.marker` | `DEPLOY_READY` | Marker für `stage auto` |
| `general.auto_restart` | false | `stage auto` startet gleich neu |
| `targets.<name>.host` / `port` / `user` | – / 22 / root | SSH zur HA-App |
| `targets.<name>.remote_sudo` | `""` | `"sudo"` bei Nicht-root-Benutzer |
| `targets.<name>.ssh_key` / `known_hosts` | – | Key und Host-Key-Datei |
| `targets.<name>.config_dir` | `/config` | HA-Konfiguration in der App |
| `targets.<name>.ha_url` / `token_file` / `verify_tls` | – | WebSocket-API für Cards |
| `git.url` | `""` | Git-Server, an den der Token geht; andere Repos werden ohne Token gelesen |
| `git.token_file` | `/etc/ha-staging/git_token` | Token mit Leserecht |

**Projektdatei**

| Schlüssel | Integration | Card |
|---|---|---|
| `name` | Pflicht, `a-z 0-9 _` | Pflicht, `a-z 0-9 . _ -` |
| `type` | `integration` | `card` |
| `target` | `prod` | `prod` |
| `source` | `integrations/<name>` | `cards/<name>` |
| `domain` | `<name>` | – |
| `dest` | fest `custom_components/<domain>` | `www/dev/<name>`, muss unter `www/` liegen |
| `entry` | – | `<name>.js` |
| `resource` | – | `update` oder `off` |
| `allow_hacs_path` | – | `false`; erst `true` erlaubt `www/community/` |
| `repo` | leer = SMB-Share, sonst https-Adresse | wie links |
| `branch` | `main` | `main` |
| `path` | `custom_components/<domain>` | Pflicht mit `repo`: Ordner, Datei oder `.` |
| `max_delete`, `keep_backups` | aus `[general]` | aus `[general]` |

**`[web]`**

| Schlüssel | Standard | Bedeutung |
|---|---|---|
| `listen` | `0.0.0.0` | IP, an die gebunden wird |
| `port` | 8443 | HTTPS-Port |
| `restart_delay` | 30 | Sekunden Ruhe nach dem letzten Deploy bis zum automatischen Neustart, 0 = nur manuell |
| `session_hours` | 12 | Gültigkeit einer Anmeldung |
| `tls` | true | HTTPS mit `/var/lib/ha-staging/web/cert.pem` |

Weitere Ziele, etwa eine Dev-HA, legst du als `[targets.dev]` an und weist sie im Projekt mit
`target = "dev"` zu.

## 11. Sicherheitskonzept

- **Samba:** Nur SMB3 mit Verschlüsselung, Signing ist Pflicht, nur NTLMv2. Kein Gastzugriff,
  nur der Sync-Nutzer, `hosts allow` nur fürs LAN, kein NetBIOS, kein Drucken.
  `follow symlinks = no`. Für den Finder ist `vfs_fruit` aktiv, und es gibt bewusst kein
  `veto files`.
- **Container:** Er ist unprivilegiert, und der Sync-Nutzer hat keine Login-Shell.
  Konfigurationsdateien gehören root. Nur der Token gehört dem Sync-Nutzer (0600).
- **SSH:** Eigener ed25519-Key, auf HA-Seite mit `from="<LXC_IP>",restrict` eingeschränkt. Dazu
  `StrictHostKeyChecking=yes` und `BatchMode`.
- **Token:** Er ist so mächtig wie dein HA-Konto. Er liegt nur im Container und wird nur für
  die Lovelace-Ressourcen und `get_config` (`stage check`) benutzt.
- **Git:** Der Container liest nur, und nur über HTTPS mit Zertifikatsprüfung. Der Token geht
  ausschließlich an `[git] url`, Weiterleitungen werden nicht verfolgt. Der Git-Server bekommt keinen Zugriff
  auf HA.
- **Deploy:**
  - Projektnamen, Pfade und Ziele werden vorab geprüft. `..`, absolute Pfade und doppelte
    Ziele sind ausgeschlossen, Integrationen schreiben nur nach `custom_components/<domain>`.
  - Jeder rsync läuft mit `--max-delete` und `--delay-updates`. Ein Lock pro Projekt und einer
    für den Neustart verhindern parallele Läufe.
  - Die Rechte auf HA sind fest `0644/0755`, Besitzer ist root.
  - Ausgeschlossen werden `__pycache__/`, `*.pyc`, `.git/`, `.DS_Store`, `._*`, `Thumbs.db`,
    `desktop.ini`, Finder-Ordner und `DEPLOY_READY`.

## 12. Fehlerbilder

### 12.1 HA-App „Advanced SSH & Web Terminal“: vollständige Konfiguration

Die App verlangt alle Optionen, sonst kommt `Missing option 'compatibility_mode'`.

```yaml
ssh:
  username: root
  password: ""
  authorized_keys:
    - >-
      from="192.168.1.70",restrict ssh-ed25519 AAAAC3...DEIN_KEY... ha_stage@ha-staging-ha-deploy
  sftp: false
  compatibility_mode: false
  allow_agent_forwarding: false
  allow_remote_port_forwarding: false
  allow_tcp_forwarding: false
zsh: true
share_sessions: false
packages:
  - rsync
init_commands: []
```

Port unter „Netzwerk“: `2222`. Nicht 22222, der gehört zum Debug-SSH von HA OS.

### 12.2 Host-Key prüfen (Neuinstallation oder nach Neuinstallation der App)

```bash
HA_IP=192.168.1.75; HA_PORT=2222
KH=$(sed -nE 's/^known_hosts *= *"([^"]*)".*/\1/p' /etc/ha-staging/config.toml | head -n1)
ssh-keyscan -t ed25519 -p "$HA_PORT" "$HA_IP" 2>/dev/null > /tmp/ha_key
ssh-keygen -lf /tmp/ha_key          # mit dem ED25519-Fingerprint im App-Log vergleichen
cat /tmp/ha_key >> "$KH"            # nur wenn er übereinstimmt
```

### 12.3 Meldungen von `stage`

| Meldung | Ursache / Lösung |
|---|---|
| `Konfigurationsfehler: …` | Projekt- oder Konfigurationsdatei fehlerhaft, die Meldung nennt Datei und Grund |
| `[FEHLER] manifest.json: fehlt – Ordner statt Inhalt kopiert?` | Inhalt gehört direkt in `integrations/<domain>/` |
| `[FEHLER] manifest: domain …` | falsche Integration im Ordner |
| `[FEHLER] Python-Syntax: datei.py:12: …` | Syntaxfehler, Datei und Zeile stehen dabei |
| `[FEHLER] <name>.js: fehlt im Staging-Ordner` | Card-Datei fehlt oder `entry` in der Projektdatei setzen |
| `SSH zu HA fehlgeschlagen oder rsync fehlt` | App läuft nicht, `packages: [rsync]` fehlt, Key, `from=`, Port oder Host-Key falsch |
| `Abgebrochen: mehr als N Löschungen` | Dry-Run ansehen; falls gewollt, `max_delete` erhöhen |
| `Für '<p>' läuft bereits ein Vorgang` | Timer oder zweite Sitzung aktiv |
| `Konfigurationsprüfung fehlgeschlagen – KEIN Neustart` | `ha core check` meldet Fehler: Log prüfen, ggf. Rollback |
| `WARNUNG: Token abgelehnt` / `Token-Datei … ist leer` | Token neu anlegen (Abschnitt 3, Schritt 5) |
| `lovelace/resources: … YAML-Modus?` | Ressource in der YAML-Konfiguration selbst pflegen, `resource = "off"` |
| `Zugriff auf … verweigert` | Token in `git_token` oder `url` unter `[git]` falsch, Token ohne Leserecht |
| `Im Staging liegen Änderungen, die nicht aus Git stammen` | erst sichern oder committen, dann `stage pull --force` |
| `Das Staging hat sich seit dem Dry-Run geändert` | neuen Dry-Run ausführen |
| `Zweig '…' gibt es in … nicht` | Zweig gelöscht oder vertippt: anderen wählen, z. B. `--branch main` |
| `git: … certificate …` | Zertifikat des Git-Servers ist im Container nicht vertrauenswürdig: eigene CA nach `/usr/local/share/ca-certificates/` und `update-ca-certificates` |
| `Host key verification failed` | Abschnitt 12.2 |
| Browser: „Verbindung ist nicht privat“ | Selbstsigniertes Zertifikat einmal bestätigen oder eigenes einsetzen (9a) |
| Login: „Kein Passwort gesetzt“ | `stage web-passwd` |
| Login: „Zu viele Fehlversuche“ | 2 Minuten warten oder `systemctl restart ha-staging-web` |
| Weboberfläche nicht erreichbar | `systemctl status ha-staging-web`, `journalctl -u ha-staging-web`; Firewall-Port 8443 |
| Neues Projekt fehlt in der Oberfläche | `systemctl restart ha-staging-web` |

### 12.4 Container, Finder und Dienste

- **`dpkg … received signal 9`:** OOM-Kill bei zu wenig RAM. Mit `pct set 150 --memory 512
  --swap 256` beheben, das Setup repariert dpkg danach selbst.
- **Finder-Fehler -43:** Ursache war `veto files`. Beides ist in der mitgelieferten `smb.conf`
  gelöst (`vfs_fruit`, kein veto).
- **`stage: command not found` nach `pct enter`:** Das Setup ergänzt den PATH in
  `/root/.bashrc`. In der laufenden Sitzung hilft `source /root/.bashrc`.
- **Locale-Warnungen:** Das Setup setzt `LANG=C.UTF-8`.
- **`226/NAMESPACE` im Timer-Dienst:** Am Container fehlt `nesting=1`, oder die `Protect*`-Zeilen
  der Unit vertragen sich nicht mit dem Container.
- **Blocking-Call-Warnungen im HA-Log** kommen aus dem Code der Integration, nicht vom Deploy.
  `stage log <p>` zeigt sie gefiltert.

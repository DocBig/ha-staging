# ha-staging

[English](README.md) · **Deutsch**

Ein kleiner Staging- und Deploy-Knoten für alle, die eigene Home-Assistant-Integrationen und
Custom Cards entwickeln. Er läuft in einem eigenen Debian-LXC auf Proxmox, prüft deinen Code,
zeigt dir, was sich auf Home Assistant ändern würde, rollt ihn aus und bei Bedarf wieder zurück.

![Projektübersicht](docs/img/overview.png)

## Was es kann

- **Zwei Quellen:** ein SMB-Share, in den du direkt speicherst, oder ein Git-Repo (Gitea, GitHub
  und andere per HTTPS). Der Abruf aus Git füllt nur das Staging. Auf Home Assistant landet erst
  etwas, wenn du deployst.
- **Zweige testen:** Auf der Projektseite oder mit `--branch` holst du einen anderen Zweig ins
  Staging, ohne die Konfiguration zu ändern.
- **Prüfungen vor jedem Deploy:** Manifest, Version, Python-Syntax und JSON-Dateien bei
  Integrationen, die Einstiegsdatei bei Cards.
- **Dry-Run:** listet neue, geänderte und gelöschte Dateien, mit Diff pro Datei.
- **Backup und Rollback:** Vor jedem Deploy wird der Stand auf Home Assistant gesichert.
- **Cards:** setzt die Lovelace-Ressource auf `?v=<hash>`, damit der Browser die neue Version lädt.
- **Integrationen:** bündelt Neustarts und führt vorher `ha core check` aus. Schlägt die Prüfung
  fehl, gibt es keinen Neustart.
- **CLI und Weboberfläche** nutzen denselben Kern.

![Projektseite mit Dry-Run](docs/img/project.png)

## Vor der Installation

> [!WARNING]
> Das Werkzeug überschreibt und löscht Dateien unter `custom_components/<domain>` und
> `www/dev/<name>` auf deinem Home Assistant und kann es neu starten. Sein SSH-Key hat Root-Zugriff
> auf die SSH-App von Home Assistant. Halte ein Home-Assistant-Backup bereit und stelle die
> Weboberfläche nicht ins Internet.

Du brauchst:

- Proxmox VE und ein im Netz erreichbares Home Assistant OS
- die Home-Assistant-App **Advanced SSH & Web Terminal** mit `packages: [rsync]`
- für Cards: Dashboards im UI-Modus und ein langlebiges Zugangstoken eines Administrators

Nimm einen eigenen Container. Das Setup entfernt `postfix` und ersetzt `/etc/samba/smb.conf` (mit
Sicherung). Auf einem Proxmox-Host verweigert es den Start.

## Loslegen

- [Installation Schritt für Schritt](docs/ANLEITUNG.md#3-neuinstallation-schritt-für-schritt)
- [Projekte anlegen](docs/ANLEITUNG.md#4-projekte-anlegen)
- [Quelle Git (Gitea, GitHub)](docs/ANLEITUNG.md#4a-quelle-git-gitea-github)
- [Alle Befehle](docs/ANLEITUNG.md#5-befehle)
- [Sicherheitskonzept](docs/ANLEITUNG.md#11-sicherheitskonzept)
- [Fehlerbilder](docs/ANLEITUNG.md#12-fehlerbilder)
- [Änderungen je Version](CHANGELOG.md)

Das Paket `ha-staging-<Version>.tar.gz` liegt unter
[Releases](https://github.com/DocBigs-Lab/ha-staging/releases).

## Entwicklung

Die Tests nutzen einen lokalen Git-Server und eine Attrappe für Home Assistant. Sie brauchen `git`,
`rsync` und `openssl`, aber kein echtes Home Assistant.

```bash
python3 -m venv .venv && .venv/bin/pip install -r tests/requirements.txt
.venv/bin/pytest
```

Die Setup-Skripte decken sie bis auf eine Syntaxprüfung nicht ab.

## Lizenz

[MIT](LICENSE). Das Projekt gehört nicht zu Home Assistant oder der Open Home Foundation.
Sicherheitslücken bitte wie in [SECURITY.md](SECURITY.md) beschrieben melden.

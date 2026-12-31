# Security

Please report vulnerabilities privately through GitHub: **Security → Report a vulnerability** in
this repository. Do not open a public issue. Only the latest version receives fixes.

ha-staging holds an SSH key with root access to the Home Assistant SSH app and, for cards, an admin
token. Run it in its own container on a trusted network, and never expose the web interface to the
internet.

Sicherheitslücken bitte vertraulich über **Security → Report a vulnerability** melden, gern auch
auf Deutsch, und nicht als öffentliches Issue. Korrekturen gibt es nur für die neueste Version.

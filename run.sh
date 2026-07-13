#!/bin/bash
# Lancement en premier plan, pour mise au point uniquement.
# En temps normal le serveur est gere par systemd et demarre tout seul au boot :
#   sudo systemctl {status,restart,stop} serveur-olympus
#   journalctl -u serveur-olympus -f
# Ce script arrete le service le temps de la session, puis le relance en sortant.
cd "$(dirname "$0")" || exit 1
sudo systemctl stop serveur-olympus
trap 'sudo systemctl start serveur-olympus' EXIT
exec ./venv/bin/python app.py

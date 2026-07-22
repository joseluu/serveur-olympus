#!/bin/bash
# Verifications reseau du kiosque.
# Trois liens sont attendus :
#   ens5            : ethernet (route par defaut / Internet)
#   wlxaca7f1789134 : dongle USB RTL8851BU, connecte a l'AP "Mariage"
#   wlan0           : WiFi interne b43, connecte a l'AP de l'appareil photo Olympus
set -u

IF_ETH="ens5"
IF_MARIAGE="wlxaca7f1789134"
IF_OLYMPUS="wlan0"
SSID_MARIAGE="Mariage"
OLYMPUS_IP="192.168.0.10"
SERVICE_WEB="serveur-olympus"
PORT_WEB=5000

# Seuils de place libre sur la carte de l'appareil.
# 18 Mo par photo = ~16 Mo de RAW plus ~1,5 Mo de JPEG, le cas le plus gourmand.
MO_PAR_PHOTO_RAWJPEG=18
CARTE_ALERTE_MO=2048
CARTE_CRITIQUE_MO=512

IW=/usr/sbin/iw
VERT=$(tput setaf 2 2>/dev/null || true)
ROUGE=$(tput setaf 1 2>/dev/null || true)
JAUNE=$(tput setaf 3 2>/dev/null || true)
GRAS=$(tput bold 2>/dev/null || true)
RAZ=$(tput sgr0 2>/dev/null || true)

ok()   { echo "  ${VERT}[OK]${RAZ}    $*"; }
ko()   { echo "  ${ROUGE}[ECHEC]${RAZ} $*"; ECHECS=$((ECHECS+1)); }
# Un avertissement ne compte pas comme un echec : il n'y a rien de casse, seulement
# quelque chose a surveiller. Le code de sortie doit rester le nombre de pannes.
avert(){ echo "  ${JAUNE}[ALERTE]${RAZ} $*"; }
titre(){ echo; echo "${GRAS}== $* ==${RAZ}"; }

ECHECS=0

ip_de() { ip -4 -br addr show "$1" 2>/dev/null | awk '{print $3}' | cut -d/ -f1; }
ssid_de() { $IW dev "$1" link 2>/dev/null | sed -n 's/^[[:space:]]*SSID: //p'; }

verifie_lien() {
    local iface="$1" desc="$2" ssid_attendu="${3:-}"
    if [ ! -d "/sys/class/net/$iface" ]; then
        ko "$desc : interface $iface absente"
        return
    fi
    local etat ipaddr ssid
    etat=$(cat "/sys/class/net/$iface/operstate")
    [ "$etat" = up ] && ok "$desc : $iface est UP" || ko "$desc : $iface est $etat"
    if [ -n "$ssid_attendu" ]; then
        ssid=$(ssid_de "$iface")
        if [ "$ssid" = "$ssid_attendu" ]; then
            ok "$desc : associe au SSID '$ssid'"
        else
            ko "$desc : SSID attendu '$ssid_attendu', obtenu '${ssid:-aucun}'"
        fi
    fi
    ipaddr=$(ip_de "$iface")
    [ -n "$ipaddr" ] && ok "$desc : adresse IP $ipaddr" || ko "$desc : pas d'adresse IPv4"
}

titre "Interfaces"
verifie_lien "$IF_ETH" "Ethernet"
verifie_lien "$IF_MARIAGE" "WiFi Mariage" "$SSID_MARIAGE"
verifie_lien "$IF_OLYMPUS" "WiFi Olympus"

titre "Connectivite"
if ping -c 2 -W 3 -I "$IF_MARIAGE" 8.8.8.8 >/dev/null 2>&1; then
    ok "Internet joignable via $IF_MARIAGE (Mariage)"
else
    ko "Internet injoignable via $IF_MARIAGE (Mariage)"
fi
if ping -c 2 -W 3 8.8.8.8 >/dev/null 2>&1; then
    ok "Internet joignable via la route par defaut"
else
    ko "Internet injoignable via la route par defaut"
fi
if ping -c 2 -W 3 -I "$IF_OLYMPUS" "$OLYMPUS_IP" >/dev/null 2>&1; then
    ok "Appareil photo Olympus joignable ($OLYMPUS_IP)"
    modele=$(curl -s --interface "$IF_OLYMPUS" --max-time 5 "http://$OLYMPUS_IP/get_caminfo.cgi" | sed -n 's:.*<model>\(.*\)</model>.*:\1:p')
    [ -n "$modele" ] && ok "Appareil photo : modele $modele" || ko "Appareil photo : API HTTP muette"
else
    ko "Appareil photo Olympus injoignable ($OLYMPUS_IP) - est-il allume, en mode WiFi ?"
fi

titre "Serveur web Olympus"
if systemctl is-enabled --quiet "$SERVICE_WEB" 2>/dev/null; then
    ok "Service $SERVICE_WEB active au demarrage"
else
    ko "Service $SERVICE_WEB NON active au demarrage (sudo systemctl enable $SERVICE_WEB)"
fi
if systemctl is-active --quiet "$SERVICE_WEB" 2>/dev/null; then
    ok "Service $SERVICE_WEB en cours d'execution (depuis $(systemctl show -p ActiveEnterTimestamp --value "$SERVICE_WEB"))"
else
    ko "Service $SERVICE_WEB arrete (sudo systemctl start $SERVICE_WEB ; journalctl -u $SERVICE_WEB -n 30)"
fi
code=$(curl -s -o /dev/null -m 5 -w '%{http_code}' "http://127.0.0.1:$PORT_WEB/" 2>/dev/null)
if [ "$code" = "200" ]; then
    ok "Page web servie sur le port $PORT_WEB (HTTP 200)"
else
    ko "Page web injoignable sur le port $PORT_WEB (HTTP ${code:-aucune reponse})"
fi
if [ "$(curl -s -m 8 "http://127.0.0.1:$PORT_WEB/api/etat" 2>/dev/null)" = '{"joignable":true}' ]; then
    ok "Le serveur voit l'appareil photo (API /api/etat)"
else
    ko "Le serveur ne voit pas l'appareil photo (API /api/etat)"
fi

titre "Carte SD de l'appareil"
# On passe par le serveur plutot que d'interroger l'appareil en direct : il faut
# basculer le boitier en mode lecture pour l'inventorier, et deux processus qui se
# disputent les modes de l'appareil, c'est la panne assuree.
carte=$(curl -s -m 25 "http://127.0.0.1:$PORT_WEB/api/carte" 2>/dev/null)
if echo "$carte" | grep -q '"fichiers"'; then
    fichiers=$(echo "$carte" | grep -o '"fichiers": *[0-9]*' | grep -o '[0-9]*$')
    utilises=$(echo "$carte" | grep -o '"octets_utilises": *[0-9]*' | grep -o '[0-9]*$')
    ok "Carte lisible : ${fichiers} fichier(s), $((utilises / 1048576)) Mo occupes"

    if echo "$carte" | grep -q '"sature": *true'; then
        # Le compteur de l'appareil est un entier 32 bits : au-dela de 4 Go libres il
        # sature a 0xFFFFFFFF. On ne connait donc pas la valeur exacte, mais savoir
        # qu'il reste plus de 4 Go suffit -- c'est deja plus de 200 photos RAW+JPEG.
        ok "Espace libre : plus de 4 Go (compteur de l'appareil sature, exact indisponible)"
    else
        libres=$(echo "$carte" | grep -o '"octets_libres": *[0-9]*' | grep -o '[0-9]*$')
        if [ -z "$libres" ]; then
            avert "Espace libre : l'appareil n'a renvoye aucune valeur exploitable"
        else
            mo=$((libres / 1048576))
            restantes=$((mo / MO_PAR_PHOTO_RAWJPEG))
            if [ "$mo" -lt "$CARTE_CRITIQUE_MO" ]; then
                ko "Espace libre : ${mo} Mo -- carte pleine, videz-la avant l'evenement"
            elif [ "$mo" -lt "$CARTE_ALERTE_MO" ]; then
                avert "Espace libre : ${mo} Mo, soit ~${restantes} photos RAW+JPEG"
            else
                ok "Espace libre : ${mo} Mo, soit ~${restantes} photos RAW+JPEG"
            fi
        fi
    fi
else
    ko "Inventaire de la carte impossible (API /api/carte)"
fi

titre "Routes"
ip route | sed 's/^/  /'

titre "Resultat"
IP_MARIAGE=$(ip_de "$IF_MARIAGE")
if [ -n "$IP_MARIAGE" ]; then
    echo "  ${GRAS}Adresse IP fournie par l'AP Mariage : ${VERT}${IP_MARIAGE}${RAZ}"
else
    echo "  ${ROUGE}Aucune adresse IP fournie par l'AP Mariage.${RAZ}"
fi
echo
if [ "$ECHECS" -eq 0 ]; then
    echo "  ${VERT}Toutes les verifications sont passees.${RAZ}"
else
    echo "  ${ROUGE}$ECHECS verification(s) en echec.${RAZ}"
fi
exit "$ECHECS"

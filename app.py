#!/usr/bin/env python3
"""Serveur web de pilotage de l'appareil photo Olympus (E-M10 Mark II).

L'appareil photo est un point d'acces WiFi : le kiosque s'y connecte via wlan0
et l'appareil repond en 192.168.0.10. Voir ~/gestion/check.sh pour le diagnostic
reseau.

Liveview : l'appareil diffuse deja du **MJPEG** (des images JPEG completes)
encapsule dans des paquets RTP/UDP. Le kiosque se contente donc de reassembler
les paquets RTP et de re-servir les JPEG tels quels en multipart/x-mixed-replace,
que le navigateur affiche nativement dans une <img>. Aucun transcodage nulle
part : ni sur le kiosque (on ne decode meme pas les JPEG), ni dans le navigateur
au-dela du decodage JPEG natif. Voir bench_liveview.py pour les mesures qui
justifient le choix de LVQTY.
"""

import logging
import os
import queue
import re
import threading
import time
from pathlib import Path
from typing import Optional

import requests
from flask import Flask, Response, jsonify, render_template, request, url_for
from olympuswifi.camera import OlympusCamera, RequestError, ResultError
from olympuswifi.liveview import LiveViewReceiver

RACINE = Path(__file__).parent
CAMERA_URL = "http://192.168.0.10/"
PHOTOS_DIR = RACINE / "static" / "photos"

# Quand un invite fait imprimer une photo, elle part vers deux destinations independantes :
#   - le serveur d'impression du kiosque (github.com/joseluu/serveur-impression) ;
#   - le site des maries, ou elle apparait dans l'onglet "Kiosque" (voir docs/api_kiosque.md
#     du site, resume dans le README).
# L'echec de l'une n'empeche pas l'autre : le resultat est renvoye destination par destination.
URL_IMPRESSION = os.environ.get("URL_IMPRESSION", "http://127.0.0.1:5001/api/impression")
URL_SITE = os.environ.get(
    "URL_SITE", "https://photos-mariage-lisa-damien.duckdns.org/api/kiosque/photo"
)

# Token d'acces au site des maries, dans un fichier a part pour etre changeable sans toucher
# au code (et relu a chaque envoi : pas besoin de redemarrer le serveur).
FICHIER_TOKEN = RACINE / "token-site.txt"

# Une coupure reseau ne doit pas perdre une photo : on rejoue le meme envoi, avec le meme
# external_id, ce que le site sait dedoublonner.
TENTATIVES = 3

# Garde-fou contre le double-clic : si la meme photo est renvoyee a l'impression moins de
# DELAI_DOUBLE secondes apres le dernier envoi, on refuse (409) tant que l'appelant n'a pas
# confirme vouloir un second exemplaire. Le delai se rearme a chaque envoi accepte.
# La garde est ici, et pas seulement dans la page : elle survit ainsi a un rechargement du
# navigateur et vaut aussi quand deux telephones visent la meme photo.
DELAI_DOUBLE = 60.0

# Port UDP sur lequel l'appareil diffuse le flux RTP.
PORT_LIVEVIEW = 40000

# Resolution du liveview. L'appareil en propose cinq (320x240 a 1280x960), mais le
# lien WiFi plafonne vers 8-9 Mbit/s : au-dela, des paquets UDP se perdent, les trames
# arrivent incompletes et sont jetees, ce qui effondre la cadence (1280x960 tombe a
# 4,5-9 img/s pour 115 ko par trame). 640x480 tient 20 a 26 img/s pour 5-6,6 Mbit/s,
# soit une marge confortable sur les 5 img/s voulues, avec une image encore nette sur
# un ecran de kiosque. C'est le meilleur compromis mesure ; 0320x0240 (30 img/s,
# 2,2 Mbit/s) est le repli si le lien se degrade.
LVQTY = "0640x0480"

# Cadence renvoyee au navigateur. L'appareil emet plus vite : on ne transmet que la
# derniere trame recue a cet intervalle, le reste est simplement ignore.
FPS = 5

# Delai de grace avant de couper le flux quand plus personne ne regarde : evite
# d'arreter/relancer le liveview a chaque rechargement de page.
# Compteur d'octets libres de l'appareil : entier 32 bits, sature au-dela de 4 Go.
SATURATION_CAPACITE = 0xFFFFFFFF
GRACE_ARRET = 10.0

# Au-dela de ce silence de l'appareil, on rend la main au navigateur, qui se rebranchera.
# Doit rester superieur a la duree d'une prise de vue (~10 s, jusqu'a 35 s dans le pire cas).
SILENCE_MAX = 60.0

app = Flask(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# L'appareil photo ne traite qu'un dialogue a la fois : on serialise les prises de vue.
_verrou_photo = threading.Lock()

# Derniere impression de chaque photo (horloge monotone), pour la garde anti-double-clic.
_dernieres_impressions: dict[str, float] = {}
_verrou_impressions = threading.Lock()
_camera: Optional[OlympusCamera] = None


def appareil_joignable() -> bool:
    try:
        reponse = requests.get(
            CAMERA_URL + "get_caminfo.cgi",
            headers={"Host": "192.168.0.10", "User-Agent": "OI.Share v2"},
            timeout=5,
        )
        return reponse.status_code == 200
    except requests.RequestException:
        return False


def camera() -> OlympusCamera:
    """Instancie l'appareil photo a la demande.

    OlympusCamera() interroge l'appareil des sa construction : on ne peut donc pas
    le faire au demarrage du serveur, l'appareil pouvant etre eteint a ce moment-la.
    """
    global _camera
    if _camera is None:
        _camera = OlympusCamera()
        app.logger.info("Appareil photo detecte : %s", _camera.get_camera_model())
    return _camera


def oublie_camera() -> None:
    """Force une redetection au prochain appel (apres une erreur de dialogue)."""
    global _camera
    _camera = None


def orientation_rtp(extension: bytes) -> int:
    """Lit l'orientation dans l'extension RTP (memes valeurs qu'en EXIF).

    1 = 0 degre, 3 = 180, 6 = 90 horaire, 8 = 270 horaire. La rotation est appliquee
    par le navigateur en CSS : la faire ici imposerait de decoder puis de reencoder
    chaque trame sur le kiosque.
    """
    i = 0
    while i + 4 <= len(extension):
        func_id = (extension[i] << 8) + extension[i + 1]
        longueur = 4 * ((extension[i + 2] << 8) + extension[i + 3])
        i += 4
        if func_id == 4:
            valeur = extension[i + 3]
            return valeur if valeur in (1, 3, 6, 8) else 1
        i += longueur
    return 1


class _Recepteur(LiveViewReceiver):
    """Reassemble les paquets RTP et pousse la derniere trame vers le Liveview.

    On surcharge process_frame pour ne garder que l'image la plus recente : le
    navigateur n'en consomme que 5 par seconde, empiler les autres n'a aucun interet.
    """

    def __init__(self, liveview: "Liveview"):
        super().__init__(queue.SimpleQueue())
        self.liveview = liveview

    def process_frame(self, frame: bytes) -> None:
        if frame[:2] == self.JPEG_START and frame[-2:] == self.JPEG_END:
            self.liveview.publie(frame, orientation_rtp(self.extension))


class Liveview:
    """Pilote le flux liveview : demarrage a la demande, arret quand plus personne ne regarde."""

    def __init__(self):
        self._cond = threading.Condition()
        self._trame: Optional[bytes] = None
        self._orientation = 1
        self._numero = 0  # incremente a chaque trame, pour que les clients detectent la nouveaute
        self._etat = threading.Lock()
        self._spectateurs = 0
        self._actif = False
        self._en_pause = False  # coupe le temps d'une prise de vue, pas pour de bon
        self._recepteur: Optional[_Recepteur] = None
        self._fil: Optional[threading.Thread] = None
        self._minuteur: Optional[threading.Timer] = None

    # -- cote reception --------------------------------------------------------

    def publie(self, trame: bytes, orientation: int) -> None:
        with self._cond:
            self._trame = trame
            self._orientation = orientation
            self._numero += 1
            self._cond.notify_all()

    def _demarre(self) -> None:
        if self._actif:
            return
        self._recepteur = _Recepteur(self)
        self._fil = threading.Thread(
            target=self._recepteur.receive_packets, args=[PORT_LIVEVIEW], daemon=True
        )
        self._fil.start()
        # Un demarrage a moitie fait est pire qu'un echec franc : le fil de reception
        # tient deja le port UDP 40000, mais _actif reste False si l'appareil refuse le
        # mode rec (503 quand il est occupe). _arrete() ne libere alors jamais ce fil, et
        # toute tentative suivante meurt en EADDRINUSE -- la visee reste morte jusqu'au
        # redemarrage du service. On defait donc explicitement ce qu'on vient de faire.
        try:
            camera().start_liveview(port=PORT_LIVEVIEW, lvqty=LVQTY)
        except BaseException:
            self._libere_recepteur()
            raise
        self._actif = True
        app.logger.info("Liveview demarre (%s, port UDP %d)", LVQTY, PORT_LIVEVIEW)

    def _libere_recepteur(self) -> None:
        """Ferme le fil de reception et rend le port UDP, quel que soit l'etat affiche."""
        if self._recepteur is not None:
            try:
                self._recepteur.shut_down()
            except Exception:
                app.logger.warning("Fermeture du recepteur liveview impossible", exc_info=True)
        if self._fil is not None:
            self._fil.join(timeout=3)
            if self._fil.is_alive():
                app.logger.error("Le fil de reception liveview refuse de s'arreter")
        self._recepteur = None
        self._fil = None

    def _arrete(self) -> None:
        if not self._actif:
            # Meme "a l'arret", un recepteur peut trainer (demarrage interrompu en cours
            # de route) : on le libere quand meme, sinon le port reste pris pour de bon.
            self._libere_recepteur()
            return
        try:
            camera().stop_liveview()
        except (RequestError, ResultError, requests.RequestException):
            app.logger.warning("Arret du liveview : l'appareil n'a pas repondu")
        self._libere_recepteur()
        self._actif = False
        with self._cond:
            self._trame = None
        app.logger.info("Liveview arrete")

    # -- cote spectateurs ------------------------------------------------------

    def entre(self) -> None:
        with self._etat:
            self._spectateurs += 1
            if self._minuteur is not None:
                self._minuteur.cancel()
                self._minuteur = None
            self._demarre()

    def sort(self) -> None:
        with self._etat:
            self._spectateurs = max(0, self._spectateurs - 1)
            if self._spectateurs == 0 and self._minuteur is None:
                self._minuteur = threading.Timer(GRACE_ARRET, self._arret_differe)
                self._minuteur.daemon = True
                self._minuteur.start()

    def _arret_differe(self) -> None:
        with self._etat:
            self._minuteur = None
            if self._spectateurs == 0:
                self._arrete()

    # -- interruption pendant une prise de vue ---------------------------------

    def suspend(self) -> bool:
        """Coupe le flux avant une prise de vue ; renvoie True s'il tournait."""
        with self._etat:
            tournait = self._actif
            self._en_pause = tournait
            self._arrete()
            return tournait

    def reprend(self, tournait: bool) -> None:
        with self._etat:
            self._en_pause = False
            if tournait and self._spectateurs > 0:
                self._demarre()
        with self._cond:
            self._cond.notify_all()

    # -- lecture ---------------------------------------------------------------

    def trames(self):
        """Genere la derniere trame disponible, a la cadence FPS."""
        periode = 1.0 / FPS
        dernier_numero = -1
        prochaine = time.monotonic()
        silences = 0
        while True:
            with self._cond:
                # Attend une trame *nouvelle*. Le timeout couvre les silences de
                # l'appareil : pendant une prise de vue le flux est suspendu, mais on
                # garde la connexion ouverte (sinon le spectateur disparait et le flux
                # ne redemarre jamais apres la photo).
                if not self._cond.wait_for(lambda: self._numero != dernier_numero, timeout=5.0):
                    silences += 1
                    if (self._actif or self._en_pause) and silences < SILENCE_MAX / 5:
                        continue
                    return
                silences = 0
                trame, dernier_numero = self._trame, self._numero
            if trame is None:
                continue
            yield (
                b"--trame\r\nContent-Type: image/jpeg\r\n"
                b"Content-Length: " + str(len(trame)).encode() + b"\r\n\r\n" + trame + b"\r\n"
            )
            prochaine += periode
            retard = prochaine - time.monotonic()
            if retard > 0:
                time.sleep(retard)
            else:
                prochaine = time.monotonic()  # on a pris du retard : on repart de maintenant

    def derniere_trame(self, timeout: float = 4.0) -> Optional[bytes]:
        """Renvoie la trame courante, en attendant la premiere si le flux vient de demarrer."""
        with self._cond:
            if self._trame is None:
                self._cond.wait_for(lambda: self._trame is not None, timeout=timeout)
            return self._trame

    @property
    def orientation(self) -> int:
        return self._orientation

    @property
    def actif(self) -> bool:
        return self._actif

    @property
    def spectateurs(self) -> int:
        return self._spectateurs

    @property
    def numero(self) -> int:
        return self._numero


liveview = Liveview()


def liste_images(cam: OlympusCamera):
    """Liste les images de la carte, en s'assurant d'etre en mode 'play'.

    get_imglist echoue avec errorcode=1001 si l'appareil est reste en mode 'shutter'
    (ce que fait take_picture) : olympuswifi ne rebascule pas de lui-meme.
    """
    if not cam._action_begin(OlympusCamera.CamMode.PLAY):
        raise RuntimeError("L'appareil photo est occupe : passage en mode lecture impossible.")
    try:
        return cam.list_images()
    finally:
        cam._action_end()


def prend_une_photo() -> tuple[str, str]:
    """Declenche une prise de vue, rapatrie l'image, renvoie (URL locale, nom du fichier)."""
    cam = camera()

    avant = {img.file_name for img in liste_images(cam)}
    cam.take_picture()

    # L'ecriture sur la carte SD prend un instant : on attend l'apparition du fichier.
    nouvelle = None
    for _ in range(30):
        time.sleep(1)
        apparues = [
            img
            for img in liste_images(cam)
            if img.file_name not in avant and img.file_name.upper().endswith(".JPG")
        ]
        if apparues:
            nouvelle = max(apparues, key=lambda img: img.date_time)
            break
    if nouvelle is None:
        raise RuntimeError(
            "Photo declenchee, mais aucun nouveau JPEG n'est apparu sur la carte. "
            "L'appareil est-il en mode RAW seul, ou la carte est-elle pleine ?"
        )

    app.logger.info("Nouvelle photo : %s (%d octets)", nouvelle.file_name, nouvelle.file_size)
    contenu = cam.download_image(nouvelle.file_name)

    PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
    # Un horodatage prefixe le nom pour eviter d'ecraser une photo au passage a P1010001.
    nom_local = f"{time.strftime('%Y%m%d-%H%M%S')}-{Path(nouvelle.file_name).name}"
    (PHOTOS_DIR / nom_local).write_bytes(contenu)
    return url_for("static", filename=f"photos/{nom_local}"), nom_local


def etat_carte() -> dict:
    """Inventaire de la carte de l'appareil : fichiers, place occupee, place libre.

    get_unusedcapacity renvoie un nombre d'octets sur 32 bits, qui sature a 0xFFFFFFFF
    des que plus de 4 Go sont libres -- observe avec une carte quasi vide. La valeur ne
    devient donc exploitable qu'en approchant du remplissage, ce qui tombe bien : c'est
    le seul moment ou elle nous interesse. Tant qu'elle sature, on sait au moins qu'il
    reste plus de 4 Go, soit largement de quoi tenir une soiree.
    """
    cam = camera()
    if not cam._action_begin(OlympusCamera.CamMode.PLAY):
        raise RuntimeError("L'appareil photo est occupe : inventaire de la carte impossible.")
    try:
        images = cam.list_images()
        brut = cam.send_command("get_unusedcapacity").text
    finally:
        cam._action_end()

    trouve = re.search(r"<unused>(\d+)</unused>", brut)
    libres = int(trouve.group(1)) if trouve else None
    sature = libres == SATURATION_CAPACITE
    return {
        "fichiers": len(images),
        "octets_utilises": sum(img.file_size for img in images),
        "octets_libres": None if sature else libres,
        "sature": sature,
    }


@app.route("/api/carte")
def api_carte():
    try:
        return jsonify(etat_carte())
    except (RequestError, ResultError, requests.RequestException, RuntimeError) as e:
        app.logger.warning("Inventaire de la carte impossible : %s", e)
        return jsonify({"erreur": str(e)}), 503


def token_site() -> str:
    try:
        return FICHIER_TOKEN.read_text().strip()
    except OSError:
        app.logger.error("Token du site illisible : %s", FICHIER_TOKEN)
        return ""


def horodatage_iso(nom_local: str) -> Optional[str]:
    """Deduit la date de prise de vue du nom du fichier (prefixe AAAAMMJJ-HHMMSS).

    C'est l'heure a laquelle *nous* avons recupere la photo. Le site accepte de s'en passer
    (il retombe alors sur l'EXIF), mais l'horloge de l'appareil n'est pas forcement a l'heure.
    """
    m = re.match(r"(\d{8})-(\d{6})-", nom_local)
    if not m:
        return None
    d, h = m.group(1), m.group(2)
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}T{h[:2]}:{h[2:4]}:{h[4:6]}"


CAUSES = {
    "ConnectionError": "connexion refusee",
    "ConnectTimeout": "delai de connexion depasse",
    "ReadTimeout": "pas de reponse a temps",
    "SSLError": "erreur TLS",
}


def avec_reprises(envoi, quoi: str) -> dict:
    """Rejoue `envoi` en cas d'erreur reseau ou 5xx. Les 4xx sont definitifs : on n'insiste pas."""
    cause = ""
    for tentative in range(1, TENTATIVES + 1):
        try:
            reponse = envoi()
        except requests.RequestException as err:
            nom = type(err).__name__
            cause = CAUSES.get(nom, nom)
            # Le detail complet part au journal ; l'invite, lui, n'a que faire d'une trace.
            app.logger.warning("%s : tentative %d/%d — %s", quoi, tentative, TENTATIVES, err)
        else:
            if reponse.status_code < 500:
                return {"reponse": reponse}
            cause = f"HTTP {reponse.status_code}"
            app.logger.warning("%s : tentative %d/%d — %s", quoi, tentative, TENTATIVES, cause)
        if tentative < TENTATIVES:
            time.sleep(2 * tentative)
    return {"erreur": f"{quoi} injoignable ({cause}), abandon apres {TENTATIVES} tentatives."}


def envoie_a_impression(chemin: Path, pseudo: str) -> dict:
    resultat = avec_reprises(
        lambda: requests.post(
            URL_IMPRESSION,
            files={"image": (chemin.name, chemin.read_bytes(), "image/jpeg")},
            data={"pseudo": pseudo},
            timeout=(10, 60),
        ),
        "Serveur d'impression",
    )
    if "erreur" in resultat:
        return {"ok": False, "erreur": resultat["erreur"]}

    reponse = resultat["reponse"]
    try:
        corps = reponse.json()
    except ValueError:
        corps = {}
    if reponse.status_code not in (200, 202):
        return {"ok": False, "erreur": corps.get("erreur", f"HTTP {reponse.status_code}")}
    return {
        "ok": True,
        "numero": corps.get("numero"),
        "position": corps.get("position"),
        "imprimante": corps.get("imprimante"),
    }


def envoie_au_site(chemin: Path, nom_origine: str) -> dict:
    """Depose la photo sur le site des maries (onglet Kiosque)."""
    token = token_site()
    if not token:
        return {"ok": False, "erreur": "Token du site absent (token-site.txt)."}

    # external_id stable et unique : il permet de rejouer un envoi apres une coupure sans
    # creer de doublon cote site.
    external_id = f"kiosque-{chemin.stem}"[:120]
    champs = {"external_id": external_id, "original_name": nom_origine}
    pris_le = horodatage_iso(chemin.name)
    if pris_le:
        champs["taken_at"] = pris_le

    resultat = avec_reprises(
        lambda: requests.post(
            URL_SITE,
            headers={"X-Access-Token": token},
            files={"file": (nom_origine, chemin.read_bytes(), "image/jpeg")},
            data=champs,
            timeout=(10, 120),
        ),
        "Site des maries",
    )
    if "erreur" in resultat:
        return {"ok": False, "erreur": resultat["erreur"], "external_id": external_id}

    reponse = resultat["reponse"]
    try:
        corps = reponse.json()
    except ValueError:
        corps = {}
    if not corps.get("ok"):
        return {
            "ok": False,
            "erreur": corps.get("error", f"HTTP {reponse.status_code}"),
            "external_id": external_id,
        }
    return {
        "ok": True,
        "id": corps.get("id"),
        "external_id": external_id,
        "doublon": bool(corps.get("duplicate")),
        "url": corps.get("view_url") or corps.get("url"),
    }


@app.route("/api/imprimer", methods=["POST"])
def api_imprimer():
    """Envoie une photo deja prise vers l'imprimante ET vers le site des maries.

    Corps JSON : {"photo": "<nom du fichier dans static/photos>",
                  "pseudo": "<facultatif>",
                  "confirmer": true}   <- pour assumer un second exemplaire (voir DELAI_DOUBLE)
    """
    demande = request.get_json(silent=True) or {}
    # Path(...).name neutralise toute tentative de remonter hors de static/photos.
    nom = Path(str(demande.get("photo", ""))).name
    chemin = PHOTOS_DIR / nom
    if not nom or not chemin.is_file():
        return jsonify({"erreur": f"Photo inconnue : {nom or '(vide)'}"}), 404

    with _verrou_impressions:
        depuis = time.monotonic() - _dernieres_impressions.get(nom, -DELAI_DOUBLE)
        if depuis < DELAI_DOUBLE and not demande.get("confirmer"):
            return jsonify({
                "photo": nom,
                "confirmation_requise": True,
                "message": "Cette photo vient d'etre envoyee a l'impression.",
                "secondes_depuis": round(depuis),
            }), 409
        # Envoi accepte : le delai se rearme, y compris quand on confirme un second exemplaire.
        _dernieres_impressions[nom] = time.monotonic()

    pseudo = re.sub(r"[\x00-\x1f\x7f]", "", str(demande.get("pseudo", "")).strip())[:40] or "anonyme"
    # Le nom d'origine de l'appareil (P7130008.JPG), sans notre prefixe d'horodatage.
    nom_origine = re.sub(r"^\d{8}-\d{6}-", "", nom)

    impression = envoie_a_impression(chemin, pseudo)
    site = envoie_au_site(chemin, nom_origine)
    app.logger.info(
        "Photo %s de '%s' -> impression %s, site %s",
        nom, pseudo,
        "OK" if impression["ok"] else f"ECHEC ({impression['erreur']})",
        "OK" if site["ok"] else f"ECHEC ({site['erreur']})",
    )

    reussites = impression["ok"] + site["ok"]
    code = 200 if reussites == 2 else 207 if reussites == 1 else 502
    return jsonify({"photo": nom, "pseudo": pseudo, "impression": impression, "site": site}), code


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/etat")
def etat():
    return jsonify({"joignable": appareil_joignable()})


@app.route("/api/liveview")
def etat_liveview():
    return jsonify(
        {
            "actif": liveview.actif,
            "orientation": liveview.orientation,
            "lvqty": LVQTY,
            # Expose pour le diagnostic : un compteur qui ne redescend jamais a zero
            # signale des spectateurs fantomes, donc un flux qui ne s'eteindra jamais.
            "spectateurs": liveview.spectateurs,
            "trames": liveview.numero,
        }
    )


@app.route("/liveview.mjpg")
def flux_liveview():
    if not liveview.actif and not appareil_joignable():
        return jsonify({"erreur": "Appareil photo injoignable en 192.168.0.10."}), 503

    # On demarre avant de construire la Response : une erreur ici doit devenir un 503
    # lisible, pas une exception au milieu d'un flux dont les en-tetes 200 sont partis.
    try:
        liveview.entre()
    except (RequestError, ResultError, requests.RequestException, OSError) as e:
        app.logger.warning("Demarrage du liveview impossible : %s", e)
        return jsonify({"erreur": "L'appareil photo n'a pas pu demarrer la visee."}), 503

    def flux():
        try:
            yield from liveview.trames()
        finally:
            liveview.sort()

    return Response(
        flux(),
        mimetype="multipart/x-mixed-replace; boundary=trame",
        headers={"Cache-Control": "no-store", "Age": "0"},
    )


@app.route("/liveview.jpg")
def image_liveview():
    """Derniere trame, en JPEG simple.

    Repli pour les navigateurs qui digerent mal multipart/x-mixed-replace (Safari/iOS
    surtout) : la page interroge cette route 5 fois par seconde. Meme flux, meme JPEG,
    toujours aucun transcodage — seulement une requete HTTP par image au lieu d'une
    connexion unique. Chaque appel compte comme un spectateur ephemere : le delai de
    grace maintient le liveview allume tant que les requetes s'enchainent.
    """
    # Si le flux tourne deja, l'appareil est joignable par definition : inutile de le
    # sonder a chaque image, ce serait 5 requetes HTTP de plus par seconde vers la camera.
    if not liveview.actif and not appareil_joignable():
        return jsonify({"erreur": "Appareil photo injoignable en 192.168.0.10."}), 503
    try:
        liveview.entre()
    except (RequestError, ResultError, requests.RequestException, OSError) as e:
        app.logger.warning("Demarrage du liveview impossible : %s", e)
        return jsonify({"erreur": "L'appareil photo n'a pas pu demarrer la visee."}), 503
    try:
        trame = liveview.derniere_trame()
    finally:
        liveview.sort()
    if trame is None:
        return jsonify({"erreur": "Aucune image recue de l'appareil."}), 503
    return Response(trame, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@app.route("/api/prise-de-vue", methods=["POST"])
def prise_de_vue():
    if not _verrou_photo.acquire(blocking=False):
        return jsonify({"erreur": "Une prise de vue est deja en cours."}), 409
    tournait = False
    try:
        if not appareil_joignable():
            return jsonify(
                {
                    "erreur": "Appareil photo injoignable en 192.168.0.10. "
                    "Verifie qu'il est allume et que son WiFi est actif."
                }
            ), 503
        # Le liveview monopolise le mode 'rec' de l'appareil : on le coupe pendant la
        # prise de vue plutot que de laisser olympuswifi le relancer a chaque appel de
        # liste_images() (soit jusqu'a 30 redemarrages pour une seule photo).
        tournait = liveview.suspend()
        url, fichier = prend_une_photo()
        return jsonify({"url": url, "fichier": fichier})
    except (RequestError, ResultError, requests.RequestException, RuntimeError) as err:
        app.logger.exception("Echec de la prise de vue")
        oublie_camera()
        return jsonify({"erreur": str(err)}), 502
    finally:
        try:
            liveview.reprend(tournait)
        finally:
            _verrou_photo.release()


if __name__ == "__main__":
    # threaded : le flux MJPEG monopolise un fil tant que le navigateur le lit.
    app.run(host="0.0.0.0", port=5000, threaded=True)

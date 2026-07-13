# serveur-olympus

Serveur web qui pilote un appareil photo **Olympus OM-D E-M10 Mark II** par WiFi : une page
affiche la **visée en direct** de l'appareil et un bouton **Prise de vue** déclenche une photo,
qui est aussitôt rapatriée et affichée sous le flux. Un bouton **Imprimer** l'envoie ensuite à
l'imprimante du kiosque et la publie sur le site des mariés.

Conçu pour un usage type borne photo / mariage : l'appareil est posé sur un pied, et les invités
déclenchent depuis leur smartphone en ouvrant la page.

> **Matériel** : développé et testé sur un **Olympus E-M10 Mark II** uniquement. Les autres
> boîtiers Olympus exposant le protocole OPC (via [olympuswifi]) ont de bonnes chances de
> fonctionner, mais rien n'est garanti : les commandes disponibles varient d'un modèle à l'autre,
> et le code s'appuie sur le mode `shutter` et sur le liveview en RTP.

[olympuswifi]: https://pypi.org/project/olympuswifi/

## Comment ça marche

L'appareil photo est lui-même un **point d'accès WiFi** : la machine qui fait tourner ce serveur
s'y connecte, et l'appareil répond en HTTP sur `192.168.0.10`.

Le liveview mérite une explication, parce que c'est là que se joue la performance. L'appareil
diffuse déjà du **MJPEG** — des images JPEG complètes — encapsulé dans des paquets **RTP sur UDP**
(port 40000). Le serveur se contente donc de :

1. **réassembler** les paquets RTP en trames JPEG (il ne les décode même pas) ;
2. les **re-servir telles quelles** en `multipart/x-mixed-replace`, que le navigateur affiche
   nativement dans une `<img>`.

**Aucun transcodage nulle part** : ni sur la machine hôte, ni dans le navigateur au-delà du
décodage JPEG natif. Décoder les images côté serveur coûterait ~4,7 ms par trame pour rien.
Seule exception, l'orientation du boîtier voyage dans l'extension RTP et non dans le JPEG : elle
est appliquée en CSS côté navigateur, ce qui évite d'avoir à décoder puis réencoder le flux.

### Choix de la résolution

L'appareil propose cinq résolutions de liveview. Mesures réelles sur le lien WiFi
(`bench_liveview.py`) :

| lvqty | images/s | ko/trame | débit | décodage JPEG (à titre indicatif) |
|---|---|---|---|---|
| 320×240 | 30 | 9 | 2,2 Mbit/s | 1,3 ms |
| **640×480** | **20–26** | **32** | **5–6,6 Mbit/s** | **4,7 ms** |
| 800×600 | 9–21 | 45 | 3–7,8 Mbit/s | 6,8 ms |
| 1024×768 | 13 | 77 | 8,4 Mbit/s | 11 ms |
| 1280×960 | 4,5–9,3 | 115 | 4–8,6 Mbit/s | 17 ms |

Le lien WiFi plafonne vers 8–9 Mbit/s. Au-delà, des paquets UDP se perdent, les trames arrivent
incomplètes et sont jetées — d'où l'effondrement de la cadence en haute résolution.
**640×480** est le meilleur compromis : large marge sur les 5 images/s servies au navigateur, et
image encore nette sur un écran de téléphone. Repli en cas de lien dégradé : `0320x0240`.
La résolution se règle avec la constante `LVQTY` en tête de `app.py`.

### Cadence et économie de batterie

Le navigateur reçoit **5 images par seconde** : l'appareil émet plus vite, on ne transmet que la
dernière trame reçue à chaque échéance. Le liveview ne démarre que **lorsqu'un spectateur se
connecte** et s'arrête 10 s après le départ du dernier, pour ne pas vider la batterie du boîtier.

Pendant une prise de vue, le liveview est **suspendu** (l'appareil ne peut pas faire les deux),
puis reprend tout seul — la connexion HTTP du flux reste ouverte entre-temps.

## Décompte de la prise de vue

Le bouton **Prise de vue** ne déclenche pas immédiatement : un décompte de **3 secondes** laisse
à l'invité le temps de poser. Le chiffre s'affiche en grand par-dessus la visée (qui reste
visible), accompagné de **trois bips** — deux brefs, puis un plus aigu et plus long au moment du
déclenchement.

Le son est joué **sur l'appareil de l'invité**, pas sur le kiosque : c'est lui qui tient le
téléphone et qui pose. Les trois bips sont programmés d'un coup sur l'horloge de la Web Audio
API plutôt qu'avec des `setTimeout`, que le navigateur peut retarder — la cadence reste
régulière même si la page est occupée.

> L'audio n'est autorisé qu'à la suite d'un geste de l'utilisateur : le clic sur le bouton en est
> un, donc les bips passent. En revanche, **un iPhone en mode silencieux ne les jouera pas** —
> le décompte visuel, lui, fonctionne toujours.

## Impression et publication

Sous la photo, un champ **prénom** et un bouton **Imprimer**. Un clic envoie la photo vers
**deux destinations indépendantes** :

1. le **serveur d'impression** du kiosque ([serveur-impression]), avec le prénom du demandeur ;
2. le **site des mariés**, où elle apparaît dans l'onglet « Kiosque ».

Les deux envois sont indépendants : **l'échec de l'un n'empêche pas l'autre**, et la page affiche
le verdict de chacun. La route répond `200` si les deux ont réussi, `207` si une seule, `502` si
aucune.

En cas d'erreur réseau ou `5xx`, l'envoi est **rejoué** (3 tentatives, attente croissante). Le
site est prévenu du rejeu par un `external_id` stable dérivé du nom du fichier : une photo
renvoyée après une coupure n'y crée **pas de doublon** (il répond alors `duplicate: true`). Les
erreurs `4xx` sont définitives et ne sont pas réessayées.

### Garde contre le double exemplaire

Une photo réimprimée **moins de 60 secondes** après son dernier envoi provoque une boîte de
dialogue : *« Imprimer un deuxième exemplaire ? »*. Le délai se **réarme** à chaque envoi
accepté, y compris celui qu'on vient de confirmer.

La garde est **côté serveur** (`409` + `{"confirmation_requise": true}`, levé par
`{"confirmer": true}`), pas seulement dans la page : elle survit ainsi à un rechargement du
navigateur et vaut aussi lorsque deux téléphones visent la même photo. Elle est **par photo** :
imprimer une autre photo dans la minute ne demande aucune confirmation.

### Token et destinations

Le **token du site** est lu dans le fichier **`token-site.txt`**, à la racine du projet, relu à
chaque envoi : le changer ne demande pas de redémarrer le serveur. Les deux URL de destination
se règlent par variables d'environnement, sans toucher au code :

```bash
URL_IMPRESSION=http://127.0.0.1:5001/api/impression \
URL_SITE=https://…/api/kiosque/photo \
./venv/bin/python app.py
```

> Le token livré est celui du QR code des tables — il est **partagé avec tous les invités** et
> n'est donc pas un secret. Si le vôtre doit l'être, ne le versionnez pas.

[serveur-impression]: https://github.com/joseluu/serveur-impression

## Installation

Sur une machine Linux connectée au WiFi de l'appareil photo :

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

`olympuswifi` importe `tkinter` au niveau module (son visualiseur est en Tk), même pour la partie
réception RTP qu'on réutilise ici. Sur Debian/Ubuntu :

```bash
sudo apt install python3-tk python3-venv
```

## Utilisation

```bash
./run.sh          # premier plan, pour la mise au point
```

Puis ouvrir `http://<ip-de-la-machine>:5000`.

### En service permanent (systemd)

Exemple d'unité, à adapter aux chemins et à l'utilisateur :

```ini
[Unit]
Description=Serveur web de pilotage de l'appareil photo Olympus
After=network-online.target
Wants=network-online.target

[Service]
Type=exec
User=kiosque
WorkingDirectory=/home/kiosque/serveur-olympus
ExecStart=/home/kiosque/serveur-olympus/venv/bin/python /home/kiosque/serveur-olympus/app.py
Restart=always
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/home/kiosque/serveur-olympus/static/photos

[Install]
WantedBy=multi-user.target
```

## Routes

| Route | Rôle |
|---|---|
| `GET /` | la page : bouton, visée en direct, dernière photo |
| `GET /liveview.mjpg` | flux MJPEG (`multipart/x-mixed-replace`), 5 img/s |
| `GET /liveview.jpg` | dernière trame en JPEG simple — repli pour les navigateurs qui digèrent mal le MJPEG multipart (Safari/iOS selon les versions) ; la page bascule dessus toute seule |
| `GET /api/liveview` | état du flux, orientation du boîtier, résolution |
| `GET /api/etat` | l'appareil photo est-il joignable ? |
| `POST /api/prise-de-vue` | déclenche, rapatrie la photo, renvoie son URL et son nom |
| `POST /api/imprimer` | envoie une photo déjà prise à l'imprimante **et** au site des mariés — corps JSON `{"photo": "<nom du fichier>", "pseudo": "<prénom>"}` |

Les photos rapatriées sont écrites dans `static/photos/` (ignoré par git).

## Limites connues

- **Aucune authentification** : quiconque atteint le port 5000 peut déclencher l'appareil et voir
  les photos. À réserver à un réseau de confiance.
- `static/photos/` **grossit indéfiniment** : aucune purge automatique.
- Le serveur de développement Flask est utilisé tel quel. Suffisant pour quelques spectateurs sur
  un réseau local, pas pour une exposition publique.
- Une seule prise de vue à la fois (les appels concurrents reçoivent un `409`).

## Pièges rencontrés (utile si vous adaptez ce code)

- `take_picture()` laisse l'appareil en mode `shutter`, alors que `get_imglist` exige le mode
  `play` : sans rebascule explicite, on récolte un `Error #520 ... errorcode=1001` **après** une
  photo pourtant bien prise. `olympuswifi` ne le fait pas tout seul.
- Laisser `olympuswifi` redémarrer le liveview automatiquement pendant l'attente de la photo
  provoque jusqu'à 30 redémarrages du flux pour une seule prise de vue. On le suspend
  explicitement à la place.
- Si le client du flux est déconnecté pendant la prise de vue, plus personne ne « regarde » et le
  liveview ne repart jamais. La connexion doit rester ouverte pendant la suspension.

## Licence

MIT.

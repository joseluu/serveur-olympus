#!/usr/bin/env python3
"""Mesure le liveview de l'appareil photo pour chaque resolution proposee.

Pour chacune : cadence reelle, taille des trames JPEG, debit sur le WiFi,
dimensions reellement decodees, et cout CPU d'un decodage JPEG (pour juger
s'il faut convertir le flux sur le kiosque ou laisser faire le navigateur).
"""
import io
import queue
import threading
import time

from PIL import Image
from olympuswifi.camera import OlympusCamera
from olympuswifi.liveview import LiveViewReceiver

PORT = 40000
DUREE = 8.0

cam = OlympusCamera()
resolutions = list(cam.get_commands()["switch_cammode"].args["mode"]["rec"]["lvqty"])

print(f"{'lvqty':>10} {'trames':>7} {'fps':>6} {'ko/trame':>9} {'kbit/s':>8} {'dims reelles':>14} {'decode ms':>10}")
print("-" * 72)

for lvqty in resolutions:
    file_queue: queue.SimpleQueue = queue.SimpleQueue()
    recepteur = LiveViewReceiver(file_queue)
    fil = threading.Thread(target=recepteur.receive_packets, args=[PORT], daemon=True)
    fil.start()

    cam.start_liveview(port=PORT, lvqty=lvqty)
    time.sleep(1.0)  # on ignore le regime transitoire du demarrage
    while not file_queue.empty():
        file_queue.get()

    debut = time.monotonic()
    trames = []
    while time.monotonic() - debut < DUREE:
        try:
            trames.append(file_queue.get(timeout=2.0).jpeg)
        except queue.Empty:
            break
    ecoule = time.monotonic() - debut

    cam.stop_liveview()
    recepteur.shut_down()
    fil.join(timeout=3)

    if not trames:
        print(f"{lvqty:>10} {'aucune trame recue':>60}")
        continue

    octets = sum(len(t) for t in trames)
    fps = len(trames) / ecoule
    taille_moy = octets / len(trames)
    debit = octets * 8 / ecoule / 1000

    with Image.open(io.BytesIO(trames[-1])) as img:
        dims = f"{img.width}x{img.height}"

    # Cout d'un decodage JPEG complet sur le kiosque (ce qu'on eviterait
    # en laissant le navigateur decoder lui-meme).
    t0 = time.monotonic()
    for t in trames[:20]:
        with Image.open(io.BytesIO(t)) as img:
            img.load()
    decode_ms = (time.monotonic() - t0) / min(20, len(trames)) * 1000

    print(f"{lvqty:>10} {len(trames):>7} {fps:>6.1f} {taille_moy/1024:>9.1f} "
          f"{debit:>8.0f} {dims:>14} {decode_ms:>10.1f}")

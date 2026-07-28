"""
gcm_gtk4_clipboard_bridge.py

Câble asyncrdp.Client.clipboard (texte, image, fichiers — cf.
asyncrdp.py) sur le presse-papier GTK4 natif (Gdk.Clipboard),
pour intégration dans GCM.

GTK4 a lui-même une API de presse-papier asynchrone (read_text_async /
read_texture_async / read_value_async / set()) — ce pont ne fait que
relier les deux mondes async (asyncio côté asyncrdp, GLib.MainLoop côté
GTK4) sans bloquer ni l'un ni l'autre.

Suppose que GCM tourne asyncio et GTK4 sur le MÊME thread, via un
intégrateur de boucle (ex: gbulb, ou glib.MainLoop imbriquée dans
asyncio via une policy dédiée) — c'est déjà nécessaire pour toute
appli GTK4 utilisant asyncio ailleurs dans GCM (ex: asyncvnc2).
"""

from __future__ import annotations

import asyncio
import os
import struct
import tempfile
from pathlib import Path

import numpy as np
from loguru import logger
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk  # type: ignore

from asyncrdp import Client as RdpClient, RemoteFileInfo


def _pixbuf_to_dib(pixbuf: "GdkPixbuf.Pixbuf") -> bytes:
    """
    Construit un DIB brut (BITMAPINFOHEADER 24bpp + pixels BGR, lignes de
    bas en haut, alignées sur 4 octets) à partir d'un GdkPixbuf.Pixbuf.

    Écrit à la main plutôt que de dépendre du saver BMP de gdk-pixbuf,
    dont la disponibilité (module de sauvegarde bmp) varie selon les
    distributions — la lecture BMP, elle, est quasi universelle (voir
    _dib_to_texture ci-dessous qui s'appuie dessus sans risque).

    Vectorisé avec numpy (slicing/flip/reshape) plutôt qu'une boucle
    Python pixel par pixel — le gain est significatif sur des images de
    résolution bureau (l'ancienne version pur-Python devenait le goulot
    d'étranglement dès quelques centaines de milliers de pixels).
    """
    width = pixbuf.get_width()
    height = pixbuf.get_height()
    n_channels = pixbuf.get_n_channels()
    rowstride = pixbuf.get_rowstride()

    raw = np.frombuffer(pixbuf.get_pixels(), dtype=np.uint8)
    raw = raw[: rowstride * height].reshape(height, rowstride)
    rgb = raw[:, : width * n_channels].reshape(height, width, n_channels)[:, :, :3]

    bgr = rgb[:, :, ::-1]      # RGB -> BGR
    bgr = np.flipud(bgr)       # DIB : lignes de bas en haut

    row_size = ((width * 3 + 3) // 4) * 4
    body = np.zeros((height, row_size), dtype=np.uint8)  # initialisé à 0 : gère le padding de fin de ligne
    body[:, : width * 3] = bgr.reshape(height, width * 3)

    header = struct.pack(
        "<IiiHHIIiiII",
        40,         # biSize (BITMAPINFOHEADER)
        width,      # biWidth
        height,     # biHeight (positif = bottom-up)
        1,          # biPlanes
        24,         # biBitCount
        0,          # biCompression (BI_RGB)
        body.size,  # biSizeImage
        0, 0,       # biXPelsPerMeter, biYPelsPerMeter
        0, 0,       # biClrUsed, biClrImportant
    )
    return header + body.tobytes()


def _dib_to_texture(dib: bytes) -> "Gdk.Texture | None":
    """
    Reconstruit un fichier BMP complet (BITMAPFILEHEADER 14 octets +
    le DIB reçu tel quel) pour le faire décoder par GdkPixbuf, qui sait
    quasi universellement LIRE du BMP (contrairement à l'écriture, cf.
    _pixbuf_to_dib ci-dessus).
    """
    if len(dib) < 4:
        return None
    (header_size,) = struct.unpack_from("<I", dib, 0)

    # BUG RÉEL trouvé en testant contre un vrai serveur RDP (xrdp) avec une
    # image en couleurs indexées (4bpp) : entre le header DIB et les
    # données de pixels se trouve une table de couleurs (palette) pour
    # toute profondeur <= 8bpp — l'ignorer produit un bfOffBits faux.
    # Confirmé octet par octet : un seul octet de différence entre le BMP
    # reconstruit et l'original, exactement sur ce champ ; les pixels
    # eux-mêmes étaient corrects (GdkPixbuf/ImageMagick semblent recalculer
    # l'offset réel plutôt que de faire confiance à bfOffBits déclaré), mais
    # rien ne garantit qu'un décodeur plus strict tolère la même erreur.
    if header_size >= 40 and len(dib) >= 36:
        (bit_count,) = struct.unpack_from("<H", dib, 14)
        (colors_used,) = struct.unpack_from("<I", dib, 32)
    else:
        bit_count, colors_used = 24, 0

    if bit_count <= 8:
        num_colors = colors_used if colors_used else (1 << bit_count)
        palette_size = num_colors * 4  # RGBQUAD = 4 octets par couleur
    else:
        palette_size = 0

    pixel_offset = 14 + header_size + palette_size
    file_header = b"BM" + struct.pack("<IHHI", 14 + len(dib), 0, 0, pixel_offset)
    bmp_bytes = file_header + dib

    try:
        loader = GdkPixbuf.PixbufLoader.new_with_type("bmp")
        loader.write(bmp_bytes)
        loader.close()
        pixbuf = loader.get_pixbuf()
    except GLib.Error as exc:
        logger.warning("Clipboard bridge: DIB reçu non décodable en image ({})", exc)
        return None
    if pixbuf is None:
        return None
    return Gdk.Texture.new_for_pixbuf(pixbuf)


class ClipboardBridge:
    """Un pont par session RDP active (un onglet GCM = un pont)."""

    def __init__(self, rdp_client: RdpClient, gdk_display: Gdk.Display):
        self._rdp = rdp_client
        self._clipboard = gdk_display.get_clipboard()
        self._suppress_next_local_change = False

        # Répertoire temporaire pour matérialiser les fichiers distants
        # avant de les proposer au presse-papier local — Gdk.FileList
        # attend des GFile déjà existants, pas une source à la demande.
        self._download_dir = Path(tempfile.mkdtemp(prefix="gcm-rdp-clipboard-"))

        self._rdp.clipboard.on_remote_text_changed = self._on_remote_text_changed
        self._rdp.clipboard.on_remote_image_changed = self._on_remote_image_changed
        self._rdp.clipboard.on_remote_files_changed = self._on_remote_files_changed

        self._rdp.clipboard.get_local_text = self._get_local_text_sync
        self._rdp.clipboard.get_local_image_dib = self._get_local_image_dib_sync
        self._rdp.clipboard.get_local_files = self._get_local_files_sync

        self._clipboard.connect("changed", self._on_local_clipboard_changed)

        self._local_text_cache: str = ""
        self._local_image_dib_cache: bytes | None = None
        self._local_files_cache: list[str] = []

    # ------------------------------------------------------------------
    # RDP -> local
    # ------------------------------------------------------------------

    def _on_remote_text_changed(self, text: str) -> None:
        logger.debug("Clipboard bridge: RDP -> local (texte), {} caractères", len(text))
        self._local_text_cache = text
        self._suppress_next_local_change = True
        self._clipboard.set(text)

    def _on_remote_image_changed(self, dib: bytes) -> None:
        texture = _dib_to_texture(dib)
        if texture is None:
            return
        logger.debug("Clipboard bridge: RDP -> local (image), {} octets", len(dib))
        self._local_image_dib_cache = dib
        self._suppress_next_local_change = True
        self._clipboard.set_content(Gdk.ContentProvider.new_for_value(texture))

    def _on_remote_files_changed(self, files: list[RemoteFileInfo]) -> None:
        """
        Télécharge immédiatement tous les fichiers annoncés dans un
        répertoire temporaire (en respectant l'arborescence transmise par
        le serveur — les dossiers sont recréés, pas juste ignorés), puis
        propose le résultat au presse-papier local en tant que vrais
        fichiers (Gdk.FileList attend des GFile existants — pas de
        matérialisation paresseuse possible ici).

        Les transferts sont parallélisés (borne à 4 en simultané) plutôt
        que séquentiels : pour une sélection de nombreux petits fichiers,
        c'est la latence réseau par fichier qui dominait, pas la bande
        passante.

        LIMITATION ASSUMÉE : pour une sélection très volumineuse, ce
        téléchargement bloque quand même la disponibilité du presse-papier
        local pendant sa durée totale — une UI réelle voudrait
        probablement une barre de progression plutôt qu'une attente
        silencieuse.
        """
        logger.info("Clipboard bridge: RDP -> local (fichiers), {} entrée(s) annoncée(s)", len(files))
        asyncio.ensure_future(self._download_and_set_files(files))

    async def _download_and_set_files(self, files: list[RemoteFileInfo]) -> None:
        semaphore = asyncio.Semaphore(4)

        async def fetch_one(info: RemoteFileInfo) -> str | None:
            # info.name utilise '\\' comme séparateur (convention
            # MS-RDPECLIP) — à convertir vers le séparateur local.
            rel_path = info.name.replace("\\", os.sep)
            dest = self._download_dir / rel_path

            if info.is_directory:
                dest.mkdir(parents=True, exist_ok=True)
                return None

            dest.parent.mkdir(parents=True, exist_ok=True)
            async with semaphore:
                data = await self._rdp.clipboard.request_remote_file_contents(info.index)
            dest.write_bytes(data)
            logger.debug("Clipboard bridge: {!r} téléchargé ({} octets)", info.name, len(data))
            return str(dest)

        results = await asyncio.gather(*(fetch_one(info) for info in files))

        # Seules les entrées de premier niveau (sans '\\' dans le nom
        # annoncé) vont dans la Gdk.FileList — le contenu imbriqué existe
        # déjà sur disque en dessous, GTK4/Nautilus s'attend à recevoir le
        # dossier racine, pas chacun de ses fichiers individuellement.
        local_paths = [
            path for info, path in zip(files, results)
            if path is not None and "\\" not in info.name
        ]
        if not local_paths:
            return

        gfiles = [Gio.File.new_for_path(p) for p in local_paths]
        file_list = Gdk.FileList.new_from_list(gfiles)
        self._suppress_next_local_change = True
        self._clipboard.set_content(Gdk.ContentProvider.new_for_value(file_list))

    # ------------------------------------------------------------------
    # local -> RDP
    # ------------------------------------------------------------------

    def _on_local_clipboard_changed(self, clipboard: Gdk.Clipboard) -> None:
        if self._suppress_next_local_change:
            self._suppress_next_local_change = False
            return

        formats = clipboard.get_formats()
        if formats.contain_gtype(Gdk.FileList):
            logger.debug("Clipboard bridge: changement local détecté (fichiers)")
            clipboard.read_value_async(Gdk.FileList, GLib.PRIORITY_DEFAULT, None,
                                        self._on_local_files_read)
        elif formats.contain_gtype(Gdk.Texture):
            logger.debug("Clipboard bridge: changement local détecté (image)")
            clipboard.read_texture_async(None, self._on_local_texture_read)
        else:
            logger.debug("Clipboard bridge: changement local détecté (texte)")
            clipboard.read_text_async(None, self._on_local_text_read)

    def _on_local_text_read(self, clipboard: Gdk.Clipboard, result: object) -> None:
        try:
            text = clipboard.read_text_finish(result)
        except GLib.Error as exc:
            logger.debug("Clipboard bridge: lecture locale (texte) impossible ({}), ignoré", exc)
            return
        if text is None:
            return
        self._local_text_cache = text
        logger.debug("Clipboard bridge: local -> RDP (texte), {} caractères", len(text))
        self._rdp.clipboard.announce_local_text(text)

    def _on_local_texture_read(self, clipboard: Gdk.Clipboard, result: object) -> None:
        try:
            texture = clipboard.read_texture_finish(result)
        except GLib.Error as exc:
            logger.debug("Clipboard bridge: lecture locale (image) impossible ({}), ignoré", exc)
            return
        if texture is None:
            return
        pixbuf = Gdk.pixbuf_get_from_texture(texture)
        if pixbuf is None:
            logger.warning("Clipboard bridge: conversion texture -> pixbuf échouée")
            return
        dib = _pixbuf_to_dib(pixbuf)
        self._local_image_dib_cache = dib
        logger.debug("Clipboard bridge: local -> RDP (image), {} octets", len(dib))
        self._rdp.clipboard.announce_local_image()

    def _on_local_files_read(self, clipboard: Gdk.Clipboard, result: object) -> None:
        try:
            file_list = clipboard.read_value_finish(result)
        except GLib.Error as exc:
            logger.debug("Clipboard bridge: lecture locale (fichiers) impossible ({}), ignoré", exc)
            return
        paths = [f.get_path() for f in file_list.get_files() if f.get_path()]
        if not paths:
            return
        self._local_files_cache = paths
        logger.debug("Clipboard bridge: local -> RDP (fichiers), {} entrée(s)", len(paths))
        self._rdp.clipboard.announce_local_files(paths)

    # ------------------------------------------------------------------
    # Réponses synchrones attendues par asyncrdp.Clipboard (voir la note
    # dans _get_local_text_sync — même limitation structurelle pour les
    # trois : le serveur RDP attend une réponse immédiate, alors que les
    # lectures GTK4 sont asynchrones. On sert donc toujours depuis un
    # cache tenu à jour par les callbacks *_read ci-dessus.
    # ------------------------------------------------------------------

    def _get_local_text_sync(self) -> str:
        return self._local_text_cache

    def _get_local_image_dib_sync(self) -> bytes | None:
        return self._local_image_dib_cache

    def _get_local_files_sync(self) -> list[str]:
        return self._local_files_cache

    def close(self) -> None:
        """À appeler quand l'onglet GCM correspondant se ferme."""
        self._rdp.clipboard.on_remote_text_changed = None
        self._rdp.clipboard.on_remote_image_changed = None
        self._rdp.clipboard.on_remote_files_changed = None
        self._rdp.clipboard.get_local_text = None
        self._rdp.clipboard.get_local_image_dib = None
        self._rdp.clipboard.get_local_files = None
        # Nettoyage best-effort du répertoire temporaire de téléchargement.
        for f in self._download_dir.glob("*"):
            try:
                f.unlink()
            except OSError:
                pass
        try:
            self._download_dir.rmdir()
        except OSError:
            pass
        logger.debug("Clipboard bridge fermé")

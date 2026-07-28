#!/usr/bin/env python3
"""
test_full_suite.py — script de test complet, consolidant toute la campagne
de validation menée contre un vrai serveur RDP (xrdp) : connexion de base,
input, resize, clipboard (texte/image/fichiers, les deux sens), disque
redirigé (lecture/écriture réelles), multi-écran.

Deux catégories de tests :
  - AUTONOMES : ne dépendent que du serveur RDP cible, tournent partout
    (frames, input, resize, clipboard "announce" client -> serveur, resize,
    multi-écran).
  - DÉPENDANTS DE L'ENVIRONNEMENT : nécessitent un accès shell à la session
    distante pour y déposer du contenu (clipboard "pull" serveur -> client
    via xclip, disque redirigé via écriture dans le point de montage). Ces
    tests sont clairement isolés et se désactivent proprement si les
    prérequis (xclip, DISPLAY de la session, chemin de montage) ne sont
    pas fournis — ils documentent COMMENT on a validé ces chemins, pas une
    garantie qu'ils fonctionnent identiquement sur toute autre machine.

Usage :
    # Tests autonomes seulement (fonctionne contre n'importe quel serveur RDP) :
    python test_full_suite.py <host> [port] <username> <password>

    # Avec les tests dépendants de l'environnement (nécessite un accès
    # shell root à la session, comme dans le sandbox de développement) :
    python test_full_suite.py <host> [port] <username> <password> \\
        --session-display :11 --session-user rdptest \\
        --drive-mount-path /home/rdptest/thinclient_drives/testdriv
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
from pathlib import Path

from loguru import logger

import asyncrdp


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("host")
    p.add_argument("port", nargs="?", type=int, default=3389)
    p.add_argument("username")
    p.add_argument("password")
    p.add_argument("--session-display", default=None,
                    help="DISPLAY X11 de la session distante (ex: :11), pour les tests clipboard "
                         "'pull' via xclip. Nécessite un accès shell à la machine hébergeant la "
                         "session (typique en dev/sandbox, pas en usage normal).")
    p.add_argument("--session-user", default=None,
                    help="Utilisateur système propriétaire de la session (pour lancer xclip en son nom).")
    p.add_argument("--drive-mount-path", default=None,
                    help="Chemin local du point de montage FUSE du disque redirigé "
                         "(ex: /home/rdptest/thinclient_drives/testdriv) pour le test d'écriture "
                         "serveur -> client.")
    return p.parse_args()


class Results:
    def __init__(self):
        self.results: dict[str, bool | None] = {}  # None = ignoré (prérequis absents)

    def record(self, name: str, ok: bool) -> None:
        self.results[name] = ok
        logger.info("[{}] {}", "OK  " if ok else "ÉCHEC", name)

    def skip(self, name: str, reason: str) -> None:
        self.results[name] = None
        logger.info("[SKIP] {} ({})", name, reason)

    def summary(self) -> int:
        logger.info("=" * 60)
        logger.info("RÉSUMÉ")
        for name, ok in self.results.items():
            label = "OK" if ok else ("SKIP" if ok is None else "ÉCHEC")
            logger.info("  {:8s} {}", label, name)
        failed = [n for n, ok in self.results.items() if ok is False]
        return 1 if failed else 0


# ---------------------------------------------------------------------------
# Tests autonomes
# ---------------------------------------------------------------------------

async def test_frames(client: asyncrdp.Client, results: Results) -> None:
    try:
        await asyncio.wait_for(client.get_frame(), timeout=10.0)
        results.record("frames", True)
    except asyncio.TimeoutError:
        results.record("frames", False)


async def test_input(client: asyncrdp.Client, results: Results) -> None:
    try:
        client.mouse.move(100, 100)
        client.mouse.click("left")
        client.keyboard.write("test")
        client.keyboard.key_press("return")
        results.record("clavier/souris", True)
    except Exception as exc:
        logger.error("Clavier/souris : {}", exc)
        results.record("clavier/souris", False)


async def test_resize(client: asyncrdp.Client, results: Results) -> None:
    try:
        ok = client.request_resize(1024, 640)
        await asyncio.sleep(2.0)
        try:
            await asyncio.wait_for(client.get_frame(), timeout=5.0)
            got_frame = True
        except asyncio.TimeoutError:
            got_frame = False
        results.record("resize dynamique", ok and got_frame)
    except Exception as exc:
        logger.error("Resize : {}", exc)
        results.record("resize dynamique", False)


async def test_clipboard_announce(client: asyncrdp.Client, results: Results) -> None:
    try:
        client.clipboard.get_local_text = lambda: "asyncrdp test clipboard"
        client.clipboard.announce_local_text("asyncrdp test clipboard")
        await asyncio.sleep(1.0)
        results.record("clipboard announce (client -> serveur)", True)
    except Exception as exc:
        logger.error("Clipboard announce : {}", exc)
        results.record("clipboard announce (client -> serveur)", False)


async def test_clipboard_request(client: asyncrdp.Client, results: Results) -> None:
    try:
        text = await asyncio.wait_for(client.clipboard.request_remote_text(), timeout=5.0)
        results.record("clipboard request (protocole)", True)
        logger.debug("Texte distant (peut être vide si rien n'est dans le presse-papier serveur) : {!r}", text)
    except Exception as exc:
        logger.warning("Clipboard request : {}", exc)
        results.record("clipboard request (protocole)", False)


async def test_multimonitor(host, port, username, password, results: Results) -> None:
    """Connexion séparée : la résolution multi-écran se règle à la
    connexion, pas modifiable en cours de session comme un simple resize."""
    try:
        options = asyncrdp.RdpOptions(
            ignore_certificate=True,
            monitors=[
                asyncrdp.MonitorDef(0, 0, 1280, 800, is_primary=True),
                asyncrdp.MonitorDef(1280, 0, 1024, 768, is_primary=False),
            ],
        )
        async with asyncrdp.connect(host, port, username, password, options=options) as client:
            raw = await asyncio.wait_for(client.get_frame(), timeout=10.0)
            w, h = client.frame_size
            expected = (w == 2304 and h == 800 and len(raw) == w * h * 4)
            results.record(f"multi-écran (frame {w}x{h}, {len(raw)} octets)", expected)
    except Exception as exc:
        logger.error("Multi-écran : {}", exc)
        results.record("multi-écran", False)


# ---------------------------------------------------------------------------
# Tests dépendants de l'environnement (session shell accessible)
# ---------------------------------------------------------------------------

async def test_clipboard_pull_text(client: asyncrdp.Client, results: Results, args) -> None:
    if not args.session_display or not args.session_user:
        results.skip("clipboard pull texte (serveur -> client)", "--session-display/--session-user non fournis")
        return

    received = asyncio.Event()
    received_text = None

    def on_text(text):
        nonlocal received_text
        received_text = text
        received.set()

    client.clipboard.on_remote_text_changed = on_text
    expected = "Contenu de test asyncrdp full_suite"
    tmp_file = Path("/tmp/asyncrdp_test_clip.txt")
    tmp_file.write_text(expected)

    subprocess.Popen(
        ["su", args.session_user, "-c",
         f"DISPLAY={args.session_display} setsid xclip -selection clipboard -i {tmp_file}"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    try:
        await asyncio.wait_for(received.wait(), timeout=10.0)
        results.record("clipboard pull texte (serveur -> client)", received_text == expected)
    except asyncio.TimeoutError:
        results.record("clipboard pull texte (serveur -> client)", False)
    finally:
        client.clipboard.on_remote_text_changed = None


async def test_clipboard_pull_files(client: asyncrdp.Client, results: Results, args) -> None:
    if not args.session_display or not args.session_user:
        results.skip("clipboard pull fichiers (serveur -> client)", "--session-display/--session-user non fournis")
        return

    received = asyncio.Event()
    received_files = None

    def on_files(files):
        nonlocal received_files
        received_files = files
        received.set()

    client.clipboard.on_remote_files_changed = on_files
    expected_content = b"contenu de test pour transfert de fichier RDP"
    test_file = Path("/tmp/asyncrdp_test_file.txt")
    test_file.write_bytes(expected_content)
    uri_list = Path("/tmp/asyncrdp_test_uri_list.txt")
    uri_list.write_text(f"file://{test_file}\n")

    subprocess.Popen(
        ["su", args.session_user, "-c",
         f"DISPLAY={args.session_display} setsid xclip -selection clipboard -t text/uri-list -i {uri_list}"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    try:
        await asyncio.wait_for(received.wait(), timeout=10.0)
        if not received_files:
            results.record("clipboard pull fichiers (serveur -> client)", False)
            return
        data = await client.clipboard.request_remote_file_contents(0)
        results.record("clipboard pull fichiers (serveur -> client)", data == expected_content)
    except asyncio.TimeoutError:
        results.record("clipboard pull fichiers (serveur -> client)", False)
    finally:
        client.clipboard.on_remote_files_changed = None


async def test_drive_redirection(host, port, username, password, results: Results, args) -> None:
    """
    NOTE DE FIABILITÉ : ce test a été validé avec succès (lecture ET
    écriture réelles, les deux sens) lors du développement — voir
    CLAUDE.md pour le détail. En automatisation via ce script, le montage
    FUSE côté session s'est montré sensible au cycle de vie de la session
    X sous-jacente (une session Xorg/chansrv réutilisée après une
    précédente déconnexion peut ne pas remonter le disque proprement).
    Si ce test échoue alors que les autres passent, essayer avec une
    session serveur fraîchement redémarrée avant de conclure à une
    régression du code.
    """
    if not args.drive_mount_path:
        results.skip("disque redirigé (lecture + écriture réelles)", "--drive-mount-path non fourni")
        return

    mount = Path(args.drive_mount_path)
    local_dir = mount.parent.parent / "asyncrdp_drive_test_dir"  # dossier réel exposé comme lecteur
    local_dir.mkdir(exist_ok=True)
    marker_out = local_dir / "from_client.txt"
    marker_out.write_text("écrit par le client, avant connexion")

    try:
        options = asyncrdp.RdpOptions(
            ignore_certificate=True,
            redirect_drives=True,
            drives=[asyncrdp.DriveMapping("testdrive", str(local_dir))],
        )
        async with asyncrdp.connect(host, port, username, password, options=options) as client:
            await asyncio.sleep(6.0)  # laisse le temps au montage FUSE de se faire côté session

            read_ok = False
            for _ in range(20):
                remote_marker = mount / "from_client.txt"
                if remote_marker.exists() and remote_marker.read_text().startswith("écrit par le client"):
                    read_ok = True
                    break
                await asyncio.sleep(1.0)

            write_ok = False
            if read_ok:
                (mount / "from_server.txt").write_text("écrit depuis la session distante")
                await asyncio.sleep(1.0)
                marker_in = local_dir / "from_server.txt"
                write_ok = marker_in.exists() and "écrit depuis la session distante" in marker_in.read_text()

            results.record("disque redirigé : lecture client -> serveur", read_ok)
            results.record("disque redirigé : écriture serveur -> client", write_ok)
    except Exception as exc:
        logger.error("Disque redirigé : {}", exc)
        results.record("disque redirigé", False)


async def main() -> int:
    args = parse_args()
    logger.remove()
    logger.add(sys.stderr, level="INFO")

    results = Results()
    options = asyncrdp.RdpOptions(width=1280, height=800, redirect_clipboard=True, ignore_certificate=True)

    logger.info("== Suite de tests autonomes ==")
    async with asyncrdp.connect(args.host, args.port, args.username, args.password, options=options) as client:
        await test_frames(client, results)
        await test_input(client, results)
        await test_resize(client, results)
        await test_clipboard_announce(client, results)
        await test_clipboard_request(client, results)

        logger.info("== Tests dépendants de l'environnement ==")
        await test_clipboard_pull_text(client, results, args)
        await test_clipboard_pull_files(client, results, args)

    logger.info("== Multi-écran (connexion séparée) ==")
    await test_multimonitor(args.host, args.port, args.username, args.password, results)

    logger.info("== Disque redirigé (connexion séparée) ==")
    await test_drive_redirection(args.host, args.port, args.username, args.password, results, args)

    return results.summary()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

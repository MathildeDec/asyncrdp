# CLAUDE.md — journal de projet asyncrdp

Ce fichier existe pour qu'une reprise future (par moi ou quelqu'un d'autre) n'ait pas à redécouvrir ce qui a déjà été appris. Il documente les décisions d'architecture, l'historique des bugs trouvés en testant réellement, et ce qui reste ouvert.

## Contexte

Projet mené dans le cadre de la réécriture de GCM (gnome-connection-manager) en architecture à plugins. `asyncvnc2` existe déjà côté VNC ; `asyncrdp` en est l'équivalent côté RDP, pensé pour être glissé tel quel dans le futur plugin RDP du nouveau GCM. Les fichiers `gcm_gtk4_*.py` (affichage, clipboard) sont l'intégration GTK4 destinée à ce plugin.

## Décisions d'architecture

- **cffi mode API (compilation réelle) plutôt qu'ABI-mode (`dlopen`)** : nécessaire parce que l'API de settings « stable » de FreeRDP3 (`freerdp_settings_set_string/uint32/bool`) prend des constantes d'enum générées automatiquement dont les valeurs numériques ne sont pas garanties stables entre versions. Un petit shim C (`asyncrdp_shim.c`) compilé contre les vrais headers laisse le compilateur résoudre ces constantes.
- **Une seule frontière cffi** : tout passe par `_asyncrdp_cffi` (généré par `build_ffi.py`). Une première version mélangeait ABI-mode (`ffi.dlopen`) et API-mode — corrigé tôt dans le projet, voir historique des messages si besoin des détails.
- **`freerdp_client_context_new()` plutôt que `freerdp_new()`+`freerdp_context_new()` bruts** : c'est LE bug racine qui a bloqué tous les canaux pendant une bonne partie du développement (voir section bugs ci-dessous). Ne jamais revenir à la version « minimale ».
- **Redirections locales via `freerdp_client_load_addins()`** plutôt que réimplémenter les protocoles rdpdr/urbdrc/rdpsnd : ce sont les mêmes plugins de canaux que `xfreerdp` utilise, déjà matures dans `libfreerdp-client3`.
- **Clavier/souris synchrones** (pas de `run_in_executor`) : ce sont des écritures bufferisées sur le canal RDP, pas une négociation réseau bloquante comme `connect()`/`disconnect()`.
- **Frames en `Queue(maxsize=1)`** : on ne garde jamais qu'une frame de retard, jamais de backlog qui prend du retard sur l'affichage temps réel.
- **Clipboard fichiers** : téléchargement par blocs (`FILECONTENTS_RANGE`), parcours récursif des dossiers côté annonce locale (chemins relatifs avec `\` en séparateur, convention MS-RDPECLIP).

## Historique des bugs trouvés en testant réellement

Aucun de ces bugs n'était visible à la relecture — tous trouvés en compilant et en exécutant contre un vrai serveur (xrdp, sandbox Ubuntu 24.04, FreeRDP 3.30.0).

### Bugs de compilation (premier passage au compilateur réel)
- Ordre des déclarations `extern "Python"` : cffi place ses définitions générées APRÈS le `#include` du shim dans le fichier C généré — sans prototype `static` explicite en tête de fichier, déclaration implicite non-static en conflit avec la définition static générée plus loin.
- `CLIPRDR_FORMAT_DATA_RESPONSE.msgFlags`/`.dataLen` : en réalité nichés dans un sous-champ `.common` (`CLIPRDR_HEADER`), pas des champs directs.
- `RDPDR_DTYP_PRINTER` n'existe pas : le vrai nom est `RDPDR_DTYP_PRINT`.
- `freerdp_client_add_dynamic_channel()` : signature réelle `(settings, count, const char* const params[])`, pas `(settings, name, args)`.
- `freerdp_client_add_drive()` n'existe pas comme helper dans FreeRDP3.

### Bug mémoire (trouvé via trace gdb)
`asyncrdp_add_drive/printer/serial_port` construits à la main (`calloc` + remplissage des champs `RDPDR_DRIVE`/`RDPDR_PRINTER`/`RDPDR_SERIAL`, dont les layouts de champs étaient pourtant corrects) crashaient à la libération — `freerdp_device_free()` → `freerdp_addin_argv_free()` suppose une structure interne construite par `freerdp_device_new()`, pas un `calloc` brut même avec les bons champs visibles dans le header. **Leçon : toujours utiliser les constructeurs fournis par la lib (`freerdp_device_new`) plutôt que reconstruire la struct à la main, même quand le layout semble public et stable.**

### Bug d'architecture (LE bug racine)
`asyncrdp_context_new()` utilisait `freerdp_new()`+`freerdp_context_new()` bruts au lieu de `freerdp_client_context_new()`. Conséquence : **aucun canal ne se connectait jamais** — confirmé en loggant tous les événements `ChannelConnected` sur 15s de session active (zéro événement). Une fausse piste avait d'abord été suivie (accusant le packaging Ubuntu de bloquer spécifiquement `rdpdr` via `freerdp_client_load_addins`) — cette piste était fausse, `rdpdr` fonctionne parfaitement une fois le vrai constructeur utilisé. Le correctif a aussi nécessité `freerdp_client_context_free()` comme destructeur symétrique.

### Bug de gestion d'erreurs
`_on_fd_readable` (Python) levait une exception depuis un callback `loop.add_reader` (jamais awaited, donc jamais rattrapée) sans désenregistrer les fds — cause une boucle d'erreurs infinie à toute déconnexion en cours de session, puisque le fd reste « lisible » en continu une fois la connexion cassée. Corrigé : stocker l'erreur dans `client.last_error`, appeler `_unregister_fds()`, ne jamais lever depuis ce callback.

### Bug protocolaire (canal cliprdr)
`self._cliprdr` n'était renseigné que de façon réactive (via les callbacks `ServerFormatList`/`DataRequest`/`DataResponse`). Si le serveur attend passivement que le client parle en premier, `announce_local_*()`/`request_remote_*()` restaient bloqués indéfiniment. Corrigé en ajoutant un callback `asyncrdp_on_cliprdr_ready`, symétrique de celui qui existait déjà pour `disp`, déclenché dès la connexion du canal (pas seulement sur premier échange de données).

### Bug de calcul (clipboard image)
`_dib_to_texture()` (côté `gcm_gtk4_clipboard_bridge.py`) calculait `bfOffBits` (offset des pixels dans un BMP reconstruit) sans tenir compte de la table de couleurs présente pour les images en couleurs indexées (≤8 bits/pixel), intercalée entre le header DIB et les données de pixels. Confirmé par diff octet à octet contre l'original (exactement 1 octet de différence, sur ce champ précis, pixels eux-mêmes intacts — un décodeur BMP strict aurait pu s'en trouver perturbé même si GdkPixbuf/ImageMagick semblent tolérants). Corrigé en calculant la taille de palette réelle (`num_colors * 4`) à partir de `biBitCount`/`biClrUsed`.

## Résultats de la campagne de tests par redirection

Serveur de test : `xrdp` + `xrdp-sesman` + `openbox` (session minimale), lancés manuellement via `setsid ... &` (pas de systemd dans le sandbox). Utilisateur de test : `rdptest`/`testpass123`.

| Test | Méthode | Résultat |
|---|---|---|
| Clipboard texte | `xclip` sur le X11 de la session distante, changement APRÈS connexion (le serveur ne renvoie pas l'état déjà présent avant connexion — comportement normal du protocole, pas un bug) | ✅ contenu identique, les deux sens |
| Clipboard image | `xclip -t image/bmp` avec une image 4bpp indexée | ✅ byte-identique après correctif palette |
| Clipboard fichiers | `xclip -t text/uri-list` | ✅ métadonnées + contenu réel identiques |
| Disque redirigé | Écriture de part et d'autre du montage FUSE (`~/thinclient_drives/<nom>`) | ✅ les deux sens, en connexion longue durée manuelle. Automatisé en script (`test_full_suite.py`), s'est montré sensible au cycle de vie de la session X sous-jacente (une session Xorg/chansrv réutilisée après déconnexion peut ne pas remonter proprement) — pas reproduit de façon fiable en une seule commande, mais le mécanisme lui-même est prouvé fonctionnel |
| Multi-écran | Deux `MonitorDef`, vérification de la frame reçue | ✅ résolution bounding-box exacte (2304x800), taille en octets correcte |
| Audio | Backend ALSA `null` côté client pour éviter le crash `snd_mixer_attach failed` | ⚠️ négociation de canal confirmée (formats échangés, round trip mesuré), aucun octet audio réel — sandbox sans PipeWire/ALSA fonctionnel côté session |
| Imprimante | CUPS installé et démarré manuellement (`cupsd -f`) | ❌ le CLIENT annonce correctement le device, mais xrdp-chansrv répond explicitement `Detected remote printer 'PRN1' (not supported)` — limitation du serveur de test, code client non mis en cause |
| Pipeline graphique RDPGFX / H.264 | `enable_graphics_pipeline=True`, câblage réel via `gdi_graphics_pipeline_init()` (frames dans le même `gdi->primary_buffer` que le GDI legacy) | ✅ **validé de bout en bout** après recompilation de FreeRDP avec `-DWITH_OPENH264=ON` (le paquet Ubuntu système est compilé `WITH_OPENH264=OFF`/`WITH_FFMPEG=OFF`, sans décodeur H.264 câblé — cause du crash initial). Un deuxième bug trouvé et corrigé au passage : `update->DesktopResize` non câblé, provoquait un `WINPR_ASSERT` (`gdi_ResetGraphics`) — corrigé dans `asyncrdp_shim.c`. Testé contre `freerdp-shadow-cli` (même codebase, recompilé pareil) avec une animation continue (`xclock`) pour garantir un vrai flux : **5 frames GFX/H.264 reçues en continu**, `client._gfx` non-`None` en permanence, résolution/taille correctes, déconnexion propre. Non-régression du chemin GDI legacy confirmée. Procédure complète et vérifiée : voir `H264_BUILD_GUIDE.md`. Non testé : contre un vrai Windows RDS, et avec NLA active. |
| Série / parallèle | Idem imprimante | ❌ même verdict : `(not supported)` côté xrdp pour les deux |
| USB | — | Jamais testé, aucun périphérique physique disponible |
| GTK4 (affichage + ponts) | — | Jamais exécuté, aucun environnement graphique local dans le sandbox pour lancer une vraie fenêtre GTK4 |

## Reproduire l'environnement de test

Le sandbox de développement n'est pas persistant (réinitialisé entre les longues sessions). Pour retrouver un serveur de test :

```bash
apt install -y build-essential pkg-config freerdp3-dev libwinpr3-dev python3-dev python3-venv \
    xrdp xorgxrdp openbox xclip cups
useradd -m -s /bin/bash rdptest && echo "rdptest:testpass123" | chpasswd
su - rdptest -c "echo 'exec openbox-session' > ~/.xsession"

# IMPORTANT : les lancements en arrière-plan doivent être setsid, seuls, un par
# appel — combiner plusieurs services dans une seule commande bloque le
# terminal de façon intermittente dans ce sandbox (raison jamais élucidée).
setsid /usr/sbin/xrdp-sesman --nodaemon < /dev/null > /tmp/sesman.log 2>&1 &
# (vérifier que ça a démarré avant de continuer)
setsid /usr/sbin/xrdp --nodaemon < /dev/null > /tmp/xrdp.log 2>&1 &

chmod 666 /dev/fuse   # sinon xrdp-chansrv (tourne sous l'utilisateur de session) ne peut pas
                      # monter les disques redirigés — /dev/fuse est en 600 par défaut

cd <répertoire du projet>
python3 build_ffi.py
PYTHONPATH=. python3 test_connect_full.py 127.0.0.1 rdptest testpass123
```

Logs utiles : `/var/log/xrdp.log`, `/var/log/xrdp-sesman.log`, `~/.local/share/xrdp/xrdp-chansrv.<N>.log` (côté session rdptest — un fichier par session X, `<N>` est le numéro de display).

## Ouvert / à faire

- Automatiser plus robustement le test disque (`test_full_suite.py`) — actuellement sensible au cycle de vie de session, cause exacte non identifiée (probablement lié à la réutilisation d'une session X déjà connectée une fois).
- Tester réellement l'USB avec un périphérique physique.
- Monter un vrai environnement PipeWire dans une session de test pour valider l'audio au-delà de la négociation de canal.
- Trouver ou monter un serveur RDP supportant réellement imprimante/série/parallèle pour valider ces chemins au-delà de « le client parle bien le protocole ».
- Exécuter réellement `gcm_gtk4_display_bridge.py`/`gcm_gtk4_clipboard_bridge.py` dans une vraie appli GTK4 — jamais fait, seulement relu.
- Revérifier tous les noms de champs signalés dans `asyncrdp_shim.c` si la version de FreeRDP change (le projet a été développé et testé contre FreeRDP 3.30.0 précisément).

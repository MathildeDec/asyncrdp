#!/usr/bin/env bash
# setup_build.sh — installe les dépendances système et compile _asyncrdp_cffi.
#
# Usage :
#   chmod +x setup_build.sh
#   ./setup_build.sh
#
# Testé visé : Debian/Ubuntu récent avec FreeRDP3 packagé. Si votre distro
# n'a que FreeRDP2 (libfreerdp2-dev), le code shim vise l'API FreeRDP3
# (freerdp_settings_set_string/uint32/bool, freerdp_client_load_addins) —
# des ajustements seront nécessaires, voir la note en bas de ce script.

set -euo pipefail

echo "== 1. Dépendances système =="
sudo apt update
sudo apt install -y \
    build-essential pkg-config \
    libfreerdp-dev libfreerdp-client3-dev libwinpr-dev \
    python3-dev python3-venv

echo "== 2. Environnement Python =="
if [ ! -d ".venv" ]; then
    python3 -m venv .venv
fi
source .venv/bin/activate
pip install --upgrade pip
pip install cffi loguru

echo "== 3. Vérification des symboles clés avant compilation =="
# Ces deux points sont signalés comme incertains dans les commentaires du
# shim — on vérifie ici plutôt que de découvrir l'échec au link.
FREERDP_LIB=$(pkg-config --variable=libdir freerdp3 2>/dev/null || echo "/usr/lib/x86_64-linux-gnu")
echo "Recherche de freerdp_get_last_error_string vs _name :"
for lib in "$FREERDP_LIB"/libfreerdp3.so* ; do
    [ -e "$lib" ] || continue
    nm -D "$lib" 2>/dev/null | grep -o "freerdp_get_last_error_[a-z]*" | sort -u || true
done
echo "(ajustez asyncrdp_get_last_error_string() dans asyncrdp_shim.c selon le résultat ci-dessus)"

echo "== 4. Compilation du module cffi =="
python build_ffi.py

echo "== OK =="
echo "Module compilé : _asyncrdp_cffi*.so"
echo "Test minimal : .venv/bin/python test_connect_minimal.py <host> <user> <password>"

# ---------------------------------------------------------------------
# Note FreeRDP2 vs FreeRDP3 :
# Si seul libfreerdp2-dev est disponible, l'API de settings change
# fondamentalement (accès direct aux champs de rdpSettings plutôt que
# freerdp_settings_set_*), et freerdp_client_load_addins n'existe pas
# sous ce nom dans toutes les versions 2.x. Dans ce cas, adapter
# asyncrdp_shim.c est un vrai travail de portage, pas un simple ajustement
# de nom de symbole — à évaluer avant de s'engager dans cette voie si
# FreeRDP3 n'est pas disponible sur la distribution cible.
# ---------------------------------------------------------------------

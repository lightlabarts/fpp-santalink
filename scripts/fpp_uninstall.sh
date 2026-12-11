#!/bin/sh
# Stops only our own verified worker. Removes own data unless FPP_PLUGIN_REINSTALL=1.
# Exits non-zero (and keeps the data) if tickets with uncertain output still exist.
set -eu
: "${FPPDIR:=/opt/fpp}"
. "${FPPDIR}/scripts/common"
PLUGIN_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python3 "${PLUGIN_DIR}/playbackctl.py" --stop --data "${MEDIADIR}/plugindata/fpp-santalink"
python3 "${PLUGIN_DIR}/pluginctl.py" uninstall --media "${MEDIADIR}" --logdir "${LOGDIR}"

python3 "${PLUGIN_DIR}/media_assets.py" uninstall --media "${MEDIADIR}"

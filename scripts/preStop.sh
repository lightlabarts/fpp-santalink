#!/bin/bash
# Sole stop path. Signals only a PID verified as this plugin's worker.
# FPP common uses Bash syntax and legacy optional variables. Apply our strict mode only after it loads.
set +eu
: "${FPPDIR:=/opt/fpp}"
. "${FPPDIR}/scripts/common"
PLUGIN_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python3 "${PLUGIN_DIR}/playbackctl.py" --stop --data "${MEDIADIR}/plugindata/fpp-santalink"
python3 "${PLUGIN_DIR}/pluginctl.py" stop --media "${MEDIADIR}" --logdir "${LOGDIR}" >/dev/null 2>&1 || true

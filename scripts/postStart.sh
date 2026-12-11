#!/bin/bash
# Sole start path. Returns within ~2s; starts nothing unless own settings say enabled.
# FPP common uses Bash syntax and legacy optional variables. Apply our strict mode only after it loads.
set +eu
: "${FPPDIR:=/opt/fpp}"
. "${FPPDIR}/scripts/common"
PLUGIN_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python3 "${PLUGIN_DIR}/pluginctl.py" start --media "${MEDIADIR}" --logdir "${LOGDIR}" >/dev/null 2>&1 || true

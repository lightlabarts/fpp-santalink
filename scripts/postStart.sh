#!/bin/sh
# Sole start path. Returns within ~2s; starts nothing unless own settings say enabled.
: "${FPPDIR:=/opt/fpp}"
. "${FPPDIR}/scripts/common"
PLUGIN_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python3 "${PLUGIN_DIR}/pluginctl.py" start --media "${MEDIADIR}" --logdir "${LOGDIR}" >/dev/null 2>&1 || true

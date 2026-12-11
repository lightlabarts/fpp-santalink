#!/bin/bash
# Prepares own private data only (disabled). No service, port, package or FPP setting change.
# FPP common uses Bash syntax and legacy optional variables. Apply our strict mode only after it loads.
set +eu
: "${FPPDIR:=/opt/fpp}"
. "${FPPDIR}/scripts/common"
set -eu
PLUGIN_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python3 "${PLUGIN_DIR}/pluginctl.py" install --media "${MEDIADIR}" --logdir "${LOGDIR}"
python3 "${PLUGIN_DIR}/media_assets.py" install --media "${MEDIADIR}"

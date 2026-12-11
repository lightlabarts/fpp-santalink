#!/bin/sh
# Prepares own private data only (disabled). No service, port, package or FPP setting change.
set -eu
: "${FPPDIR:=/opt/fpp}"
. "${FPPDIR}/scripts/common"
PLUGIN_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python3 "${PLUGIN_DIR}/pluginctl.py" install --media "${MEDIADIR}" --logdir "${LOGDIR}"
python3 "${PLUGIN_DIR}/media_assets.py" install --media "${MEDIADIR}"

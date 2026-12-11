#!/bin/bash
# Restart only our opted-in worker; never fppd or the show.
# FPP common uses Bash syntax and legacy optional variables. Apply our strict mode only after it loads.
set +eu
: "${FPPDIR:=/opt/fpp}"
. "${FPPDIR}/scripts/common"
set -eu
case "${MEDIADIR:-}" in /*) ;; *) echo "SantaLink: invalid media directory; cleanup refused." >&2; exit 1;; esac
[ -d "${MEDIADIR}" ] || { echo "SantaLink: media directory unavailable; cleanup refused." >&2; exit 1; }
set -eu
PLUGIN_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python3 "${PLUGIN_DIR}/native_video.py" --stop --data "${MEDIADIR}/plugindata/fpp-santalink" || {
 code=$?
 echo "SantaLink: native cleanup refused (code ${code}); ownership retained. Run native_video.py --reconcile with the private profile and data directory before retrying. Do not delete its journal." >&2
 exit "${code}"
}
python3 "${PLUGIN_DIR}/playbackctl.py" --stop --data "${MEDIADIR}/plugindata/fpp-santalink"
python3 "${PLUGIN_DIR}/pluginctl.py" stop --media "${MEDIADIR}" --logdir "${LOGDIR}"
python3 "${PLUGIN_DIR}/pluginctl.py" install --media "${MEDIADIR}" --logdir "${LOGDIR}"
python3 "${PLUGIN_DIR}/media_assets.py" install --media "${MEDIADIR}"
python3 "${PLUGIN_DIR}/pluginctl.py" start --media "${MEDIADIR}" --logdir "${LOGDIR}"

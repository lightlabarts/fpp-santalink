#!/bin/bash
# Sole stop path. Signals only a PID verified as this plugin's worker.
# FPP common uses Bash syntax and legacy optional variables. Apply our strict mode only after it loads.
set +eu
: "${FPPDIR:=/opt/fpp}"
. "${FPPDIR}/scripts/common"
set -eu
case "${MEDIADIR:-}" in /*) ;; *) echo "SantaLink: invalid media directory; cleanup refused." >&2; exit 1;; esac
[ -d "${MEDIADIR}" ] || { echo "SantaLink: media directory unavailable; cleanup refused." >&2; exit 1; }
PLUGIN_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python3 "${PLUGIN_DIR}/native_video.py" --stop --data "${MEDIADIR}/plugindata/fpp-santalink" || {
 code=$?
 echo "SantaLink: native cleanup refused (code ${code}); ownership retained. Run native_video.py --reconcile with the private profile and data directory before retrying. Do not delete its journal." >&2
 exit "${code}"
}
python3 "${PLUGIN_DIR}/playbackctl.py" --stop --data "${MEDIADIR}/plugindata/fpp-santalink"
python3 "${PLUGIN_DIR}/pluginctl.py" stop --media "${MEDIADIR}" --logdir "${LOGDIR}" >/dev/null 2>&1 || true

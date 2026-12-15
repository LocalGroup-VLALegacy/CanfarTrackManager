#!/usr/bin/env bash
# Build a qa_review reference bundle inside a headless session (or anywhere).
#   bash run_qa_reference.sh <qa_review.yaml> [build-reference options, e.g. --jobs 8]
#   bash run_qa_reference.sh <qa_review.yaml> --benchmark [benchmark options, e.g. --jobs 8]
# Installs the `qa-review` extra (numpy, pandas, openpyxl, pyarrow) into the repo's shared
# .pydeps/py<ver>-qareview/ when the image lacks it. Logs to <reference_root>/logs/.
set -euo pipefail
REPO=$(dirname "$(dirname "$(readlink -f "$0")")")
CONFIG=$(readlink -f "$1"); shift
CMD=build-reference
if [[ ${1:-} == --benchmark ]]; then CMD=benchmark; shift; fi
PY=${TM_PYTHON:-python3}
DEPS="$REPO/.pydeps/py$("$PY" -c 'import sys; print(f"{sys.version_info[0]}{sys.version_info[1]}")')-qareview"
[[ -d $DEPS ]] && export PYTHONPATH="$DEPS:${PYTHONPATH:-}"
ROOT=$("$PY" -c 'import sys, yaml, os; c = yaml.safe_load(open(sys.argv[1])); r = c["reference_root"]
print(r if os.path.isabs(r) else os.path.join(os.path.dirname(sys.argv[1]), r))' "$CONFIG")
mkdir -p "$ROOT/logs"
exec > >(tee -a "$ROOT/logs/${CMD%%-*}-$(date -u +%Y%m%dT%H%M%SZ)-${skaha_sessionid:-nosession}.log") 2>&1
NEED=()
for m in numpy pandas openpyxl pyarrow; do "$PY" -c "import $m" 2>/dev/null || NEED+=("$m"); done
if (( ${#NEED[@]} )); then
    echo "installing ${NEED[*]} into $DEPS"
    "$PY" -m pip install --quiet --target "$DEPS" "${NEED[@]}"
    export PYTHONPATH="$DEPS:${PYTHONPATH:-}"
fi
export PYTHONPATH="$REPO:${PYTHONPATH:-}"
cd "$REPO"   # relative options resolve in the repo, not the session home
echo "$(date -u +%FT%TZ) qa_review $CMD on $(hostname) session ${skaha_sessionid:-?}; $("$PY" -V 2>&1); $(nproc) cpus; commit $(git -C "$REPO" rev-parse --short HEAD 2>/dev/null)"
"$PY" -u -m trackmanager.qa_review "$CMD" --config "$CONFIG" "$@"
echo "$(date -u +%FT%TZ) done"

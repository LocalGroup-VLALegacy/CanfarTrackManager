#!/usr/bin/env bash
# Launch a qa_review reference build as a headless CANFAR session.
#   bash submit_qa_reference.sh <qa_review.yaml> [build-reference options]
#   bash submit_qa_reference.sh <qa_review.yaml> --benchmark [benchmark options]
# Resources: TM_QA_CPU (default 8), TM_QA_RAM GB (default 16), TM_QA_IMAGE (default skaha/base-notebook).
# Pass --jobs to match TM_QA_CPU. Session IDs are appended to <reference_root>/submitted_sessions.txt.
set -euo pipefail
REPO=$(dirname "$(dirname "$(readlink -f "$0")")")
CONFIG=$(readlink -f "${1:?usage: submit_qa_reference.sh <qa_review.yaml> [build-reference options]}"); shift
PY=${TM_PYTHON:-python3}
ROOT=$("$PY" -c 'import sys, yaml, os; c = yaml.safe_load(open(sys.argv[1])); r = c["reference_root"]
print(r if os.path.isabs(r) else os.path.join(os.path.dirname(sys.argv[1]), r))' "$CONFIG")
mkdir -p "$ROOT"
# the pinned client, not the `canfar` on PATH (scripts/pydeps.sh)
source "$REPO/scripts/pydeps.sh"
tm_pydeps "$PY" "$CONFIG" canfar
"$PY" -c 'from canfar.cli.main import main; main()' create headless "${TM_QA_IMAGE:-images.canfar.net/skaha/base-notebook:latest}" \
    --name qa-reference --cpu "${TM_QA_CPU:-8}" --memory "${TM_QA_RAM:-16}" \
    -- bash "$REPO/scripts/run_qa_reference.sh" "$CONFIG" "$@" | tee -a "$ROOT/submitted_sessions.txt"

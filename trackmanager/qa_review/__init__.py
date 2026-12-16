"""QA review corpus and reference products (plan: docs/qa_review/README.md).

Builds, from the manual-flag history, the VLA RFI survey and the pipeline products, a versioned
*reference bundle* that a review agent (and a human) reads to judge one track: which frequencies
reviewers usually flag, which antennas are often bad, what "normal" pipeline metrics look like.

Needs the ``qa-review`` extra (numpy, pandas, openpyxl, pyarrow); the controller never imports this
package, so the core stays stdlib + pyyaml.

    python -m trackmanager.qa_review build-reference --config qa_review.yaml
"""
from __future__ import annotations

MISSING: list[str] = []
for _mod in ("numpy", "pandas", "openpyxl", "pyarrow"):
    try:
        __import__(_mod)
    except ImportError:  # pragma: no cover - depends on the environment
        MISSING.append(_mod)


def require():
    """Raise a clear error when the optional dependencies are not installed."""
    if MISSING:
        raise ImportError(f"trackmanager.qa_review needs {', '.join(MISSING)} "
                          "(pip install 'canfar-track-manager[qa-review]')")

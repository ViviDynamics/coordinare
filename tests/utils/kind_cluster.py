"""Keep destructive integration fixtures on the documented disposable clusters."""
from __future__ import annotations

import os
import subprocess


def kind_context() -> str | None:
    """Check the selected context locally before probing a Kubernetes API."""
    if os.environ.get("KUBERNETES_SERVICE_HOST") or os.environ.get("HELM_KUBEAPISERVER"):
        return None
    try:
        result = subprocess.run(
            ["kubectl", "config", "current-context"], capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    context = result.stdout.strip()
    if result.returncode or context not in {"kind-coordinare-dev", "kind-coordinare-ci"}:
        return None
    if os.environ.get("HELM_KUBECONTEXT") not in {None, "", context}:
        return None
    return context

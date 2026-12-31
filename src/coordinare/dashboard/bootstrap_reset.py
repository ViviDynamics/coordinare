"""The manual bootstrap reset, as the response the trigger endpoint answers with (436: kept out of the router)."""
from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

from coordinare.services.env_bootstrap_control import request_env_bootstrap_reset
from coordinare.services.environment_attempt import EnvironmentDiscoveryError


async def reset_bootstrap_budget_response(
    state: Any, name: str, cache_state: Any, actor: str, activity_log: Any,
) -> JSONResponse | None:
    """Translate reset refusal and cooldown into the existing endpoint responses."""
    try:
        next_reset = await request_env_bootstrap_reset(state, name, cache_state, actor, activity_log)
    except EnvironmentDiscoveryError as exc:
        return JSONResponse({"error": str(exc), "status": exc.code}, status_code=409)
    if next_reset is not None:
        allowed_at = next_reset.isoformat()
        return JSONResponse({
            "error": f"Manual bootstrap reset cooldown; next reset is allowed at {allowed_at}",
            "status": "bootstrap_reset_cooldown", "next_reset_at": allowed_at,
        }, status_code=429)
    return None

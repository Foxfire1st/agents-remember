"""The digest that identifies one requested launch, independent of its receipt."""

from __future__ import annotations

from agents_remember.application.role_launch_context import RoleLaunchContext, selection_binding
from agents_remember.cli.role_launch_digest import digest
from agents_remember.models.role_launcher import RoleDispatchRequest, RoleSelection


def request_digest(
    context: RoleLaunchContext | RoleSelection,
    request: RoleDispatchRequest,
    *,
    role_name: str | None = None,
) -> str:
    override = (
        request.agent_override.model_dump(mode="json", by_alias=True, exclude_none=True)
        if request.agent_override
        else None
    )
    if override is not None and not override.get("featureValues"):
        override.pop("featureValues", None)
    return digest(
        {
            "selection": {
                **selection_binding(context),
                **({"role": role_name} if role_name else {}),
            },
            "agentOverride": override,
            **({"stepUp": request.step_up} if request.step_up is not None else {}),
        }
    )

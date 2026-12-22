"""Prepare and reserve one start, before the launch route publishes its receipt."""

from __future__ import annotations

from typing import TYPE_CHECKING

from agents_remember.application.role_launch_context import (
    resolve_role_launch_context,
    selection_binding,
)
from agents_remember.cli import role_launch_routes as route
from agents_remember.cli.role_launch_liveness import _reconcile_prior_execution, _Replacement
from agents_remember.cli.role_launch_preparation import prepare_role_handover
from agents_remember.cli.role_launch_receipts import (
    _migrate_taskless_legacy_receipt,
    _read_receipt,
    _receipt_path,
    _refuse_reused_request_id,
    _request_digest,
)
from agents_remember.cli.role_step_up_runtime import step_up_request
from agents_remember.models.role_identity import TASKLESS_ROLES
from agents_remember.tasks.launch_review_read import tolerate_unreadable_review

if TYPE_CHECKING:
    from fastapi.responses import JSONResponse

    from agents_remember.cli.paseo_launch import StartingAgent
    from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
    from agents_remember.models.role_launcher import RoleDispatchRequest


def _maybe_start_curator_pipeline(
    config: McpRuntimeConfig,
    context: object,
    request: RoleDispatchRequest,
    start_ctx: object,
) -> JSONResponse | None:
    from agents_remember.cli.pipeline.dispatch import (  # noqa: PLC0415
        start_pipeline_curator_execution,
    )
    from agents_remember.cli.pipeline.options import (  # noqa: PLC0415
        resolve_effective_curator_decision,
    )

    decision = resolve_effective_curator_decision(
        config,
        context,  # type: ignore[arg-type]
        step_up=request.step_up,
        agent_override=request.agent_override,
    )
    if decision.targets_pipeline:
        pipeline_response = start_pipeline_curator_execution(
            config,
            context,  # type: ignore[arg-type]
            request,
            start_ctx,  # type: ignore[arg-type]
            decision=decision,
        )
        if pipeline_response is not None:
            return pipeline_response
    route._require_paseo_runtime(config)
    return None


@tolerate_unreadable_review()
def start_execution(
    config: McpRuntimeConfig,
    request: RoleDispatchRequest,
    started_by: StartingAgent | None = None,
    *,
    held: bool = False,
    opening_message: str | None = None,
) -> JSONResponse:
    # The dispatch helpers are read through the route module, where launch-boundary tests
    # replace them.

    context = resolve_role_launch_context(config, request)
    binding = selection_binding(request)
    request_digest = _request_digest(context, request)
    if request.role in TASKLESS_ROLES:
        _migrate_taskless_legacy_receipt(config, request)
    path = _receipt_path(
        config, request, request.request_id if request.role in TASKLESS_ROLES else None
    )
    if route._receipt_carries_request(path, request):
        route._refuse_another_starter(path, request, started_by)
        prior = _reconcile_prior_execution(
            config,
            path,
            request,
            request_digest,
            _Replacement(
                started_by,
                request.replaces_agent_id,
                request.replaces_interrupt_turn,
                str(request.request_id),
            ),
        )
        if prior is not None:
            return prior
    _refuse_reused_request_id(config, path, request)
    if request.role == "curator":
        from agents_remember.cli.pipeline.dispatch import (  # noqa: PLC0415
            PipelineStartContext,
        )

        pipeline_response = _maybe_start_curator_pipeline(
            config,
            context,
            request,
            PipelineStartContext(
                started_by=started_by,
                held=held,
                path=path,
                request_digest=request_digest,
            ),
        )
        if pipeline_response is not None:
            return pipeline_response
    handover_args = {"step_up": request.step_up} if request.step_up is not None else {}
    if request.role == "manager" and started_by is not None:
        architect_id = route._architect_behind(config, started_by)
        if architect_id is not None:
            handover_args["owning_architect_id"] = architect_id
    role_handover = prepare_role_handover(
        config,
        context,
        agent_override=request.agent_override,
        request_id=request.request_id,
        started_by=started_by,
        **handover_args,
    )
    request = step_up_request(request, role_handover.session_options, _read_receipt(path))
    prepared = role_handover.handover
    prepared["stepUp"] = role_handover.session_options.get("stepUp")
    route._refuse_another_starter(path, request, started_by)
    projection, replaces, created, prior = route._reserve_message_binding_projection(
        config, route._BindingReservation(path, request, request_digest, prepared, started_by)
    )
    if prior is not None:
        return prior
    start = route._PreparedRoleStart(
        config=config,
        request=request,
        context=context,
        binding=binding,
        request_digest=request_digest,
        receipt_path=path,
        role_handover=role_handover,
        message_binding_projection=projection,
        replaces_agent_id=replaces,
        started_by=started_by,
        created_message_binding=created,
        held=held,
        opening_message=opening_message,
    )
    return route._launch_prepared_role_session(start, prompt=prepared["prompt"])


__all__ = ["start_execution"]

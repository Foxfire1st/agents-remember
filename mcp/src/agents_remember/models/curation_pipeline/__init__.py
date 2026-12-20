"""The curated-pipeline wire vocabulary: backend kinds, profiles, calls and run records.

Every type here is immutable data with no behavior beyond its own shape. The settings parser
builds the profile shapes, the backends read them, and a run's summary is assembled from the
records. Nothing in this package imports a service or a backend; profile configuration reads
shared validation helpers from the settings kernel.
"""

from agents_remember.models.curation_pipeline.calls import (
    LLMCallRequest,
    LLMCallResult,
    Stage3CoherenceJudgmentModel,
    Stage3CoherenceResponseModel,
    Stage3RepairPatchResponseModel,
    StageItemsResponseModel,
    response_schema_for_model,
    stage_response_schema,
)
from agents_remember.models.curation_pipeline.contracts import (
    CoherencePublicationOutcome,
    RepairAction,
    RepairDirective,
    StructuredCitation,
    ValidationProblem,
    ValidationSection,
    WriteManifest,
)
from agents_remember.models.curation_pipeline.kinds import BackendKind, StopReason
from agents_remember.models.curation_pipeline.profiles import (
    DEFAULT_HARNESS_OVERHEAD_TOKENS,
    DEFAULT_MAX_ITEMS_PER_BATCH_HOST_SEAT,
    DEFAULT_MAX_ITEMS_PER_BATCH_OPENAI,
    DEFAULT_MAX_TOKENS,
    DEFAULT_SMALL_CONTEXT_MAX_TOKENS,
    DEFAULT_STRUCTURED_OUTPUT,
    DEFAULT_TIMEOUT_SECONDS,
    CuratorPipelineProfile,
    CuratorPipelineSettings,
    HostSeatProfileConfig,
    OpenAICompatProfileConfig,
    StructuredOutputMode,
    default_max_tokens_for_context,
)
from agents_remember.models.curation_pipeline.records import (
    DeterministicAlignmentRecord,
    DroppedChunkError,
    PipelineRunSummary,
    QuoteDowngradeRecord,
)

__all__ = [
    "DEFAULT_HARNESS_OVERHEAD_TOKENS",
    "DEFAULT_MAX_ITEMS_PER_BATCH_HOST_SEAT",
    "DEFAULT_MAX_ITEMS_PER_BATCH_OPENAI",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_SMALL_CONTEXT_MAX_TOKENS",
    "DEFAULT_STRUCTURED_OUTPUT",
    "DEFAULT_TIMEOUT_SECONDS",
    "BackendKind",
    "CoherencePublicationOutcome",
    "CuratorPipelineProfile",
    "CuratorPipelineSettings",
    "DeterministicAlignmentRecord",
    "DroppedChunkError",
    "HostSeatProfileConfig",
    "LLMCallRequest",
    "LLMCallResult",
    "OpenAICompatProfileConfig",
    "PipelineRunSummary",
    "QuoteDowngradeRecord",
    "RepairAction",
    "RepairDirective",
    "Stage3CoherenceJudgmentModel",
    "Stage3CoherenceResponseModel",
    "Stage3RepairPatchResponseModel",
    "StageItemsResponseModel",
    "StopReason",
    "StructuredCitation",
    "StructuredOutputMode",
    "ValidationProblem",
    "ValidationSection",
    "WriteManifest",
    "default_max_tokens_for_context",
    "response_schema_for_model",
    "stage_response_schema",
]

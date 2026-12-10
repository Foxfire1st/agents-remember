"""The curated-pipeline wire vocabulary: backend kinds, profiles, calls and run records.

Every type here is immutable data with no behavior beyond its own shape. The settings parser
builds the profile shapes, the backends read them, and a run's summary is assembled from the
records. Nothing in this package imports a service, a backend or the settings kernel.
"""

from agents_remember.models.curation_pipeline.calls import LLMCallRequest, LLMCallResult
from agents_remember.models.curation_pipeline.kinds import BackendKind, StopReason
from agents_remember.models.curation_pipeline.profiles import (
    DEFAULT_HARNESS_OVERHEAD_TOKENS,
    DEFAULT_MAX_TOKENS,
    DEFAULT_TIMEOUT_SECONDS,
    CuratorPipelineProfile,
    CuratorPipelineSettings,
    HostSeatProfileConfig,
    OpenAICompatProfileConfig,
)
from agents_remember.models.curation_pipeline.records import (
    DeterministicAlignmentRecord,
    DroppedChunkError,
    PipelineRunSummary,
    QuoteDowngradeRecord,
)

__all__ = [
    "DEFAULT_HARNESS_OVERHEAD_TOKENS",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_TIMEOUT_SECONDS",
    "BackendKind",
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
    "StopReason",
]

"""The curated pipeline's model backends: one protocol, two implementations and their factory."""

from agents_remember.application.curation_pipeline.backends.factory import build_backend
from agents_remember.application.curation_pipeline.backends.host_seat import HostSeatBackend
from agents_remember.application.curation_pipeline.backends.openai_compat import (
    OpenAICompatBackend,
)
from agents_remember.application.curation_pipeline.backends.protocol import CurationModelBackend

__all__ = [
    "CurationModelBackend",
    "HostSeatBackend",
    "OpenAICompatBackend",
    "build_backend",
]

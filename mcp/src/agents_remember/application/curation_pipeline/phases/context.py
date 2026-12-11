"""The shared run objects every phase body receives, so no phase repeats a long argument list."""

from __future__ import annotations

from dataclasses import dataclass

from ..ar_bridge import InProcessARBridge
from ..assembler import HandoffDraft
from ..config import PipelineConfig
from ..model_calls import PipelineModelClient
from ..phases.phase0_prep import Phase0State
from ..provenance import ProvenanceLedger


@dataclass(frozen=True, slots=True)
class PhaseRun:
    """One run's fixed collaborators: the config, Phase 0 facts, bridge, model and draft."""

    cfg: PipelineConfig
    p0: Phase0State
    bridge: InProcessARBridge
    llm: PipelineModelClient
    draft: HandoffDraft
    provenance: ProvenanceLedger


__all__ = ["PhaseRun"]

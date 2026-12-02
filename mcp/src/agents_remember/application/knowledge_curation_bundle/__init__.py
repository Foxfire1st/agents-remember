"""The shared curation-bundle builder: one worklist run, one normalized JSON/Markdown pair.

Both mounted routes use this package: ``knowledge_read(view="curation_bundle", contractPath=...)``
and the command line's ``knowledge-worklist --bundle-dir``. The builder is the same function in
both, so the two cannot answer differently.
"""

from __future__ import annotations

from .builder import (
    BUNDLE_SCHEMA,
    BuiltBundle,
    BundleInputs,
    CurationBundleUnreadable,
    build_curation_bundle,
    build_incomplete_bundle,
)
from .render_md import render_curation_bundle_markdown
from .view import (
    BUNDLE_VIEW,
    REPORT_STEM,
    BundleIncomplete,
    BundleRefusal,
    BundleRequest,
    build_for_request,
    run_curation_bundle_view,
    write_bundle_pair,
)

__all__ = [
    "BUNDLE_SCHEMA",
    "BUNDLE_VIEW",
    "REPORT_STEM",
    "BuiltBundle",
    "BundleIncomplete",
    "BundleInputs",
    "BundleRefusal",
    "BundleRequest",
    "CurationBundleUnreadable",
    "build_curation_bundle",
    "build_for_request",
    "build_incomplete_bundle",
    "render_curation_bundle_markdown",
    "run_curation_bundle_view",
    "write_bundle_pair",
]

"""Named explainer refusals, shared without importing workspace or durable state."""

from agents_remember.errors import SeatRefusal


class ExplainerRefused(SeatRefusal):
    """A named refusal. The reason is a value the page or the tool shows; never a server error."""


class ExplainerStateError(ValueError):
    """A durable explainer fact could not be read or is not what it claims."""

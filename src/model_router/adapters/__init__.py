"""Provider adapters (P6). The core never imports a provider SDK.

`openai_compatible` needs the `server` extra and `bedrock` needs a Bedrock runtime client,
so neither is imported here.
"""

from .base import (
    Adapter,
    Completion,
    Delta,
    ProviderError,
    StreamEnd,
    Usage,
    reported_model_matches,
)
from .fake import ScriptedAdapter, Step

__all__ = [
    "Adapter",
    "Completion",
    "Delta",
    "ProviderError",
    "ScriptedAdapter",
    "Step",
    "StreamEnd",
    "Usage",
    "reported_model_matches",
]

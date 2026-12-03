"""PAx — Prior Authorization Intelligence Runtime.

Not an application: an inference layer that payer and provider systems (and
their agents) call from their own runtime.
"""
__version__ = "0.1.0"

from .engine import Engine  # noqa: E402
from .explain import to_json, to_markdown, to_text  # noqa: E402
from .extractors import KeywordExtractor, LLMExtractor  # noqa: E402
from .models import (  # noqa: E402
    ActionCode, Attestation, Decision, NextAction, PARequest, Perspective, Requirement, Status,
)
from .policy import PolicyPack, PolicyRegistry  # noqa: E402
from .sources import FhirBundleSource, FhirServerSource, InMemorySource  # noqa: E402

__all__ = [
    "Engine", "PARequest", "Attestation", "Decision", "NextAction", "Perspective", "Requirement", "Status", "ActionCode",
    "PolicyPack", "PolicyRegistry", "FhirBundleSource", "FhirServerSource", "InMemorySource",
    "KeywordExtractor", "LLMExtractor", "to_json", "to_text", "to_markdown",
]

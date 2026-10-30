"""Compatibility imports for the domain-owned prior-context command contract."""

from scarecrow.prior_context.commands import (
    PriorContextCommandError,
    require_key,
)
from scarecrow.prior_context.commands import (
    validate_standard_payload as validate_payload,
)

__all__ = ["PriorContextCommandError", "require_key", "validate_payload"]

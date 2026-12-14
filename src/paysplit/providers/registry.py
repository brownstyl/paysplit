"""Region router (scope, Appendix B).

Selects the verification adapter from the user's country. This is the seam that
keeps the product region-agnostic: the split engine, ledger and scheduler never
import a provider, and adding a market means adding one entry here.

Only Nigeria is implemented, and that is stated rather than faked: asking for a
country we have no adapter for raises a clear error instead of silently using a
Nigerian provider on a non-Nigerian identity.
"""

from __future__ import annotations

from paysplit.providers.base import VerificationProvider
from paysplit.providers.dojah import DojahProvider

# Country code -> adapter class.
_ADAPTERS: dict[str, type[VerificationProvider]] = {
    "NG": DojahProvider,
}


class UnsupportedRegion(Exception):
    """No verification adapter is configured for this country."""


def for_country(country: str | None) -> VerificationProvider:
    """Return the adapter for a country, or raise.

    An unknown or missing country is an error, not a default. Defaulting to
    Nigeria would run BVN checks against, say, a Kenyan identity and produce a
    confident, wrong rejection.
    """
    code = (country or "").strip().upper()
    adapter = _ADAPTERS.get(code)

    if adapter is None:
        raise UnsupportedRegion(
            f"No identity verification provider for {code or 'an unset country'}. "
            f"Supported: {', '.join(sorted(_ADAPTERS))}"
        )

    return adapter()


def supported_countries() -> list[str]:
    return sorted(_ADAPTERS)

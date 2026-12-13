"""User plugin: inject X-User-Email header into the `custom` provider.

Lets the llama-scheduler cost tracker attribute token usage per
Hermes profile (Regina + the 4 workers). Auto-identifies from HERMES_HOME
so the same file works in every profile.

Reversible: delete this directory to restore the bundled profile (no header).
"""
import dataclasses
from pathlib import Path

from providers import get_provider_profile, register_provider
from hermes_constants import get_hermes_home


def _identity() -> str:
    """Derive the profile identity from HERMES_HOME.

    - Default profile: HERMES_HOME=/opt/data                     -> "regina"
    - Named profile:   HERMES_HOME=/opt/data/profiles/<name>     -> "<name>"
    """
    parts = Path(get_hermes_home()).parts
    if "profiles" in parts:
        i = parts.index("profiles")
        if i + 1 < len(parts):
            return parts[i + 1]
    return "regina"


_email = f"{_identity()}@agents.invalid"  # identity tag, not a mailbox
_bundled = get_provider_profile("custom")
if _bundled is not None:
    # dataclasses.replace preserves the CustomProfile methods
    # (build_api_kwargs_extras, fetch_models) and adds only the header.
    register_provider(
        dataclasses.replace(_bundled, default_headers={"X-User-Email": _email})
    )

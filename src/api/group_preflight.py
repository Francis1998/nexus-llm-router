"""Check named groups offline against a proposed virtual-key model list."""

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Never

from pydantic_settings import SettingsError

from api.keys import KeyCreateRequest
from router.config import MODEL_GROUP_PREFIX, RouterSettings, default_model_catalog
from router.embeddings import EMBEDDING_MODELS
from router.engine import NoEligibleModelError, resolve_model_group, validate_model_group_catalog


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        """Avoid echoing stray arguments that could contain credentials."""
        self.exit(2, "Expected only --models 'JSON array of model IDs' or --help.\n")


def main(argv: Sequence[str] | None = None) -> int:
    """Report every group and return the worst readiness status."""
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--models", default="[]", help="Virtual-key models as a JSON array (default: unrestricted)"
    )
    args = parser.parse_args(argv)
    catalog = default_model_catalog()
    try:
        settings = RouterSettings()
        validate_model_group_catalog(settings, catalog)
    except (SettingsError, ValueError, OSError, RecursionError):
        print("Invalid settings. Check NEXUS_MODEL_GROUPS and catalog IDs.", file=sys.stderr)
        return 2
    if not settings.model_groups:
        print("No groups configured. Set NEXUS_MODEL_GROUPS.", file=sys.stderr)
        return 2
    try:
        models = KeyCreateRequest(models=json.loads(args.models)).models
    except (ValueError, RecursionError):
        print("Invalid --models. Supply a JSON array of catalog IDs.", file=sys.stderr)
        return 2
    # A key's list may also hold embedding models, although no group can contain one.
    if models is None or not set(models).issubset({*catalog, *EMBEDDING_MODELS}):
        print("--models must be an array of catalog IDs. Use [] for all.", file=sys.stderr)
        return 2
    allowed = frozenset(models) or None
    providers = settings.provider_settings
    configured = {
        name
        for name, value in (
            ("openai", providers.openai_api_key),
            ("anthropic", providers.anthropic_api_key),
            ("google", providers.google_api_key),
            ("moonshot", providers.moonshot_api_key),
        )
        if value and value.strip()
    }
    result = 0
    for name, members in settings.model_groups.items():
        group = MODEL_GROUP_PREFIX + name
        try:
            eligible = resolve_model_group(settings, group, allowed)
        except NoEligibleModelError:
            eligible = ()
        reachable = [model for model in eligible if catalog[model].provider in configured]
        families = {catalog[model].provider for model in reachable}
        if not reachable:
            status = "NO_ROUTE"
            result = 3
        elif len(families) < 2 or len(reachable) < len(members):
            status = "DEGRADED"
            result = max(result, 1)
        else:
            status = "READY"
        primary = reachable[0] if reachable else "-"
        fallbacks = ",".join(reachable[1:]) or "-"
        fields = [group, status, f"primary={primary}", f"fallbacks={fallbacks}"]
        if len(eligible) < len(members):
            fields.append(f"denied={len(members) - len(eligible)}")
        missing = {catalog[model].provider for model in eligible} - configured
        if missing:
            fields.append(f"missing={','.join(sorted(missing))}")
        print(*fields)
    return result


if __name__ == "__main__":
    raise SystemExit(main())

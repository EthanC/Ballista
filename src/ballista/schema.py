"""Generate the JSON Schema for config.toml from the registered services.

Regenerate the committed schema after adding a service or changing a config model:
``uv run python -m ballista.schema config.schema.json``. Without a path it prints
the schema to stdout.
"""

import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic.json_schema import JsonSchemaValue, models_json_schema

from ballista.config import InstanceConfig
from ballista.services import discover
from ballista.services.base import Service

DRAFT: str = "http://json-schema.org/draft-07/schema#"
"""Draft-07 is the newest draft every TOML editor integration understands."""


def build_schema(registry: Mapping[str, type[Service[Any]]]) -> dict[str, Any]:
    """Build a JSON Schema describing config.toml for the given services.

    Each service accepts a single table or an array of tables, each validated
    against its ``config_model``; ``claim`` is pinned to false for services that
    cannot claim.
    """
    services: list[tuple[str, type[Service[Any]]]] = sorted(registry.items())
    models: list[type[InstanceConfig]] = list(
        dict.fromkeys(service.config_model for _, service in services)
    )
    refs: dict[tuple[Any, Any], JsonSchemaValue]
    definitions: JsonSchemaValue
    refs, definitions = models_json_schema(
        [(model, "validation") for model in models],
        ref_template="#/definitions/{model}",
    )
    properties: dict[str, JsonSchemaValue] = {}

    for definition in definitions.get("$defs", {}).values():
        definition.pop("description", None)  # model docstrings are for developers

    for slug, service in services:
        entry: JsonSchemaValue = refs[(service.config_model, "validation")]

        if not service.supports_claim:
            entry = {
                "allOf": [
                    entry,
                    {
                        "properties": {
                            "claim": {
                                "const": False,
                                "description": f"{service.name} does not support claiming.",
                            }
                        }
                    },
                ]
            }

        properties[slug] = {
            "title": service.name,
            "description": (
                f"{service.name} instances: one table, or an array of tables for "
                f"several. Queries are spaced at least {service.min_interval:g}s apart."
            ),
            "anyOf": [entry, {"type": "array", "items": entry}],
        }

    return {
        "$schema": DRAFT,
        "title": "Ballista configuration",
        "description": "Service instances for Ballista (config.toml).",
        "type": "object",
        "properties": {
            "services": {
                "description": "Service instances, keyed by service slug.",
                "type": "object",
                "properties": properties,
                "additionalProperties": False,
            }
        },
        "additionalProperties": False,
        "definitions": definitions.get("$defs", {}),
    }


def main(argv: Sequence[str] | None = None) -> None:
    """Write the schema for every discovered service to a path, or to stdout."""
    args: Sequence[str] = sys.argv[1:] if argv is None else argv
    text: str = json.dumps(build_schema(discover()), indent=2) + "\n"

    if args:
        Path(args[0]).write_text(text, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()

"""Tests for the config.toml JSON Schema generator."""

import json
from pathlib import Path
from typing import Any

from ballista.schema import build_schema, main
from ballista.services import discover
from tests.conftest import FakeService, NoClaimService

SCHEMA_PATH: Path = Path(__file__).parent.parent / "config.schema.json"


def test_committed_schema_is_current() -> None:
    """config.schema.json matches the schema generated from the shipped services."""
    shipped = {
        slug: service
        for slug, service in discover().items()
        if service.__module__.startswith("ballista.services.")
    }
    committed: dict[str, Any] = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    assert committed == build_schema(shipped), (
        "config.schema.json is stale; run: uv run python -m ballista.schema config.schema.json"
    )


def test_services_accept_table_or_array() -> None:
    """Each service accepts one table or an array of tables of its config model."""
    schema: dict[str, Any] = build_schema({"fake": FakeService})
    services: dict[str, Any] = schema["properties"]["services"]

    assert services["additionalProperties"] is False
    assert services["properties"]["fake"]["anyOf"] == [
        {"$ref": "#/definitions/FakeConfig"},
        {"type": "array", "items": {"$ref": "#/definitions/FakeConfig"}},
    ]


def test_definitions_describe_config_model() -> None:
    """Definitions carry required keys, extra keys, field docs and constraints."""
    schema: dict[str, Any] = build_schema({"fake": FakeService})
    model: dict[str, Any] = schema["definitions"]["FakeConfig"]

    assert model["additionalProperties"] is False
    assert model["required"] == ["usernames", "delay"]
    assert "token" in model["properties"]
    assert "description" not in model
    assert model["properties"]["usernames"]["uniqueItems"] is True
    assert model["properties"]["usernames"]["minItems"] == 1
    assert model["properties"]["delay"]["minimum"] == 0
    assert model["properties"]["claim"]["description"]


def test_claim_pinned_false_without_claim_support() -> None:
    """Services that cannot claim only accept claim = false."""
    schema: dict[str, Any] = build_schema({"noclaim": NoClaimService})
    entry: dict[str, Any] = schema["properties"]["services"]["properties"]["noclaim"][
        "anyOf"
    ][0]

    assert entry["allOf"][0] == {"$ref": "#/definitions/InstanceConfig"}
    assert entry["allOf"][1]["properties"]["claim"]["const"] is False


def test_main_writes_file(tmp_path: Path) -> None:
    """main() writes the schema as JSON with a trailing newline."""
    path: Path = tmp_path / "schema.json"

    main([str(path)])

    text: str = path.read_text(encoding="utf-8")

    assert text.endswith("}\n")
    assert json.loads(text)["title"] == "Ballista configuration"

"""Service registration, discovery and the Service base helpers."""

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from textwrap import dedent

import pytest
from niquests import Response

import ballista.services
from ballista.models import Availability, ClaimResult
from ballista.services import discover, registry
from ballista.services.base import Service
from tests.conftest import FakeService, NoClaimService


def test_registry_contains_conftest_services() -> None:
    services = registry()

    assert services["fake"] is FakeService
    assert services["noclaim"] is NoClaimService


def test_registry_returns_a_copy() -> None:
    registry().clear()

    assert "fake" in registry()


def test_discover_imports_service_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "demo.py").write_text(
        dedent(
            """
            from ballista.models import Availability
            from ballista.services.base import Service

            class Demo(Service):
                slug = "demo"
                name = "Demo"
                min_interval = 2

                async def check(self, username):
                    return Availability.UNKNOWN
            """
        ),
        encoding="utf-8",
    )
    (tmp_path / "_private.py").write_text(
        "raise RuntimeError('must not be imported')\n"
    )
    monkeypatch.setattr(
        ballista.services, "__path__", [*ballista.services.__path__, str(tmp_path)]
    )

    services = discover()

    assert services["demo"].name == "Demo"
    assert services["demo"].__module__ == "ballista.services.demo"


def test_duplicate_slug_raises() -> None:
    with pytest.raises(TypeError, match="slug 'fake' is used by both"):

        class Duplicate(Service):
            slug = "fake"
            name = "Duplicate"
            min_interval = 1

            async def check(self, username: str) -> Availability:
                return Availability.UNKNOWN


def test_missing_class_attributes_raise() -> None:
    with pytest.raises(TypeError, match="must define: name, min_interval"):

        class Incomplete(Service):
            slug = "incomplete"

            async def check(self, username: str) -> Availability:
                return Availability.UNKNOWN


@pytest.mark.parametrize(
    ("attributes", "message"),
    [
        (
            {"slug": "", "name": "X", "min_interval": 1},
            "slug must be a non-empty string",
        ),
        (
            {"slug": "x", "name": "X", "min_interval": "1"},
            "min_interval must be a number",
        ),
        (
            {"slug": "x", "name": "X", "min_interval": -1},
            "min_interval must not be negative",
        ),
        (
            {"slug": "x", "name": "X", "min_interval": 1, "config_model": dict},
            "config_model must subclass InstanceConfig",
        ),
        (
            {"slug": "x", "name": "X", "min_interval": 1, "username_pattern": "[a-z]+"},
            "username_pattern must be a compiled regular expression",
        ),
    ],
)
def test_invalid_class_attributes_raise(
    attributes: dict[str, object], message: str
) -> None:
    async def check(self: Service, username: str) -> Availability:
        return Availability.UNKNOWN

    with pytest.raises(TypeError, match=message):
        type("Invalid", (Service,), {**attributes, "check": check})


def test_abstract_subclasses_are_not_registered() -> None:
    class Base(Service):
        """An intermediate base without check() or slug."""

    class Concrete(Base):
        slug = "concrete"
        name = "Concrete"
        min_interval = 1

        async def check(self, username: str) -> Availability:
            return Availability.UNKNOWN

    assert Base not in registry().values()
    assert registry()["concrete"] is Concrete


def test_supports_claim_is_derived_from_override() -> None:
    assert FakeService.supports_claim is True
    assert NoClaimService.supports_claim is False


def response(headers: dict[str, str]) -> Response:
    """A bare response carrying ``headers``."""
    result: Response = Response()

    result.headers.update(headers)

    return result


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, None),
        ({"Retry-After": "12"}, 12.0),
        ({"Retry-After": "1.5"}, 1.5),
        ({"Retry-After": "-3"}, 0.0),
        ({"Retry-After": "nan"}, None),
        ({"Retry-After": "soon"}, None),
        ({"X-RateLimit-Reset": "30"}, 30.0),
        ({"X-Rate-Limit-Reset": "45"}, 45.0),
        ({"X-RateLimit-Reset": "abc"}, None),
    ],
)
def test_retry_after_numeric(headers: dict[str, str], expected: float | None) -> None:
    assert Service.retry_after(response(headers)) == expected


def test_retry_after_http_date() -> None:
    when: datetime = datetime.now(UTC) + timedelta(seconds=120)
    wait: float | None = Service.retry_after(
        response({"Retry-After": format_datetime(when, usegmt=True)})
    )

    assert wait is not None and 115 <= wait <= 121


@pytest.mark.parametrize(
    "render",
    [
        lambda when: when.isoformat(),
        lambda when: when.isoformat().replace("+00:00", "Z"),
        lambda when: when.replace(tzinfo=None).isoformat(),
    ],
    ids=["offset", "zulu", "naive-utc"],
)
def test_retry_after_reset_iso(render: Callable[[datetime], str]) -> None:
    when: datetime = datetime.now(UTC) + timedelta(seconds=90)
    wait: float | None = Service.retry_after(
        response({"X-RateLimit-Reset": render(when)})
    )

    assert wait is not None and 85 <= wait <= 91


def test_retry_after_reset_iso_in_the_past() -> None:
    assert (
        Service.retry_after(response({"X-RateLimit-Reset": "2000-01-01T00:00:00Z"}))
        == 0.0
    )


@pytest.mark.parametrize("scale", [1, 1000])
def test_retry_after_reset_timestamp(scale: int) -> None:
    reset: int = int((time.time() + 60) * scale)
    wait: float | None = Service.retry_after(
        response({"X-RateLimit-Reset": str(reset)})
    )

    assert wait is not None and 55 <= wait <= 61


def test_claim_requires_current_username() -> None:
    with pytest.raises(TypeError, match="must also override current_username"):

        class Claimer(Service):
            slug = "claimer"
            name = "Claimer"
            min_interval = 1

            async def check(self, username: str) -> Availability:
                return Availability.UNKNOWN

            async def claim(self, username: str) -> ClaimResult:
                return ClaimResult(success=True)

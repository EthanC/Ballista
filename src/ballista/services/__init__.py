"""Service registry and discovery.

Every non-underscore module in this package is imported by ``discover()``; each
concrete ``Service`` subclass it defines registers itself by slug. Adding a service
is dropping one module here.
"""

import importlib
import pkgutil
from typing import Any

from ballista.services.base import Service, registry

__all__: list[str] = ["Service", "discover", "registry"]


def discover() -> dict[str, type[Service[Any]]]:
    """Import every service module in this package and return the registry.

    Raises:
        Exception: A service module failed to import or defines an invalid service.
    """
    for module in pkgutil.iter_modules(__path__):
        if not module.name.startswith("_"):
            importlib.import_module(f"{__name__}.{module.name}")

    return registry()

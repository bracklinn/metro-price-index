"""Adapter registry.  Adding a retailer = one module that subclasses
:class:`RetailerAdapter` and is decorated with ``@register``."""

from __future__ import annotations

import importlib
from typing import Dict, List, Type

from .base import RetailerAdapter

_REGISTRY: Dict[str, Type[RetailerAdapter]] = {}


def register(cls: Type[RetailerAdapter]) -> Type[RetailerAdapter]:
    if not cls.name:
        raise ValueError(f"{cls.__name__} must set a non-empty 'name'")
    if cls.name in _REGISTRY and _REGISTRY[cls.name] is not cls:
        raise ValueError(f"adapter name {cls.name!r} already registered by {_REGISTRY[cls.name].__name__}")
    _REGISTRY[cls.name] = cls
    return cls


def available() -> List[str]:
    return sorted(_REGISTRY)


def get_adapter_class(name: str) -> Type[RetailerAdapter]:
    try:
        return _REGISTRY[name]
    except KeyError:
        raise KeyError(f"unknown retailer {name!r}; available: {available()}") from None


def load_plugin(dotted_module: str) -> None:
    """Import a module that registers adapters (``--adapter-module my_pkg.my_adapter``)."""
    importlib.import_module(dotted_module)


# built-in adapters (imported last: they call register)
from . import mcdonalds  # noqa: E402,F401

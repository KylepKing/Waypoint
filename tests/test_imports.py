"""Every backend module imports. Catches runtime-only errors that type checking can't, such as a
subscripted annotation on a class that isn't generic at runtime."""

import importlib
import pkgutil

import pytest

import backend

MODULES = sorted(m.name for m in pkgutil.walk_packages(backend.__path__, "backend."))


@pytest.mark.parametrize("module", MODULES)
def test_module_imports(module: str) -> None:
    importlib.import_module(module)

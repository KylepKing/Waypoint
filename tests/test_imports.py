"""Every backend module imports. Catches runtime-only errors that type checking can't, such as a
subscripted annotation on a class that isn't generic at runtime."""

import importlib
import pkgutil
import subprocess
import sys

import pytest

import backend

MODULES = sorted(m.name for m in pkgutil.walk_packages(backend.__path__, "backend."))


@pytest.mark.parametrize("module", MODULES)
def test_module_imports(module: str) -> None:
    importlib.import_module(module)


# Deferring a job is where Procrastinate imports an app's task modules, at runtime, where
# import-linter can't see it. Run in a fresh interpreter, so other tests' imports don't hide it.
API_DEFERS_A_JOB = """
import sys
from backend.api import main, trips
trips.jobs.configure_task("plan_trip")
loaded = sorted(m for m in sys.modules if m.startswith(("backend.harness", "backend.solvers")))
assert not loaded, loaded
"""


def test_the_api_process_never_loads_the_harness_or_solvers() -> None:
    result = subprocess.run(
        [sys.executable, "-c", API_DEFERS_A_JOB], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr

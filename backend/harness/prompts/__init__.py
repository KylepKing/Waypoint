"""Prompt files: one per prompt in this directory, each starting with a `version: N` line.

The version is recorded with every trip (spec: prompt handling), so a prompt change is a git diff
and evaluation results can be attributed to a specific prompt version. Placeholders use
`$name` (string.Template), so prompts can contain JSON braces freely.
"""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from string import Template

DIRECTORY = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Prompt:
    name: str
    version: int
    template: str

    @property
    def id(self) -> str:
        return f"{self.name}@v{self.version}"

    def render(self, **values: object) -> str:
        return Template(self.template).substitute({k: str(v) for k, v in values.items()})


@lru_cache
def load(name: str) -> Prompt:
    text = (DIRECTORY / f"{name}.md").read_text(encoding="utf-8")
    first, _, body = text.partition("\n")
    key, _, value = first.partition(":")
    if key.strip() != "version" or not value.strip().isdigit():
        raise ValueError(f"prompt {name!r} must start with a 'version: N' line")
    return Prompt(name, int(value), body.strip() + "\n")

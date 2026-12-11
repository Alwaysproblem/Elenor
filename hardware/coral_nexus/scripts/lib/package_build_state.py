"""Public six-state W5 build result, shared by the CLI and class-specific builders."""

from __future__ import annotations

STATES = ("AUTHORED", "COMPILED", "MEASURED", "RECHECKED", "SEALED", "LOADED")


class BuildError(Exception):
  def __init__(self, state: str, code: str, detail: str) -> None:
    super().__init__(f"{state}: {code}: {detail}")
    self.state = state
    self.code = code
    self.detail = detail

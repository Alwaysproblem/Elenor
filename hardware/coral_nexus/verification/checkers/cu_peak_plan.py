"""T043-P: closed original-service diagnostic roster, independent of candidate enrollment."""

from __future__ import annotations

from dataclasses import dataclass

from hardware.coral_nexus.verification.contracts import cu_perf_work_v2 as work

# All T040/T041 targets plus the other BF16 modes authorized by the same R5 providers.
# Distinguish the *libraries* even when target and arithmetic are identical.
MODES = {"legacy": "BF16-MAC-TK2", "tk2": "BF16-MAC-TK2", "tk1": "BF16-MAC-TK1", "tm12": "BF16-TAIL"}
PARENTS = 4  # Distinct K operands resident in the VRF before the first MAC.


@dataclass(frozen=True, slots=True)
class Program:
  n: int
  kind: str
  chains: int = 1

  @property
  def name(self) -> str:
    return f"cu_peak_{self.kind}_n{self.n}" + ("_pair" if self.chains == 2 else "")

  @property
  def mode(self) -> str:
    return MODES[self.kind]

  @property
  def target(self) -> str:
    return f"cu_c2_n{self.n}"

  @property
  def r5(self) -> bool:
    return self.kind != "legacy"

  @property
  def provider(self) -> str:
    return f"cu_exec_r5_n{self.n}" if self.r5 else self.target

  @property
  def m(self) -> int:
    return work._MODES[self.mode][0]

  @property
  def tn(self) -> int:
    return work._TE

  @property
  def tk(self) -> int:
    return work._MODES[self.mode][1]

  @property
  def k(self) -> int:
    return PARENTS * self.tk

  @property
  def shapes(self) -> tuple[tuple[int, int], ...]:
    return (
      (self.chains * self.k, self.m),
      (self.chains * self.k, self.tn),
      (self.chains * self.m, self.tn),
    )


@dataclass(frozen=True, slots=True)
class Experiment:
  program: Program
  instance: int

  @property
  def name(self) -> str:
    return f"{self.program.name}_i{self.instance}"

  @property
  def programs(self) -> tuple[Program, ...]:
    # One peer and probe use the same resident text with disjoint private data.
    # A two-slot peer instead needs a distinct image, placed first in slot A.
    p = self.program
    return (Program(p.n, p.kind, 2), p) if self.instance == 2 else (p,)


EXPERIMENTS = tuple(
  Experiment(Program(n, kind), inst) for n in (1, 2, 3) for kind in MODES for inst in range(n)
)
PROGRAMS = tuple(dict.fromkeys(p for x in EXPERIMENTS for p in x.programs))

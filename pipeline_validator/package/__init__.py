"""Executable Package IR for the runtime-level simulator."""

from __future__ import annotations

from .binding_ir import (
  PackageError,
  canonical_approximation,
  canonical_equations,
  canonical_reduction_bounds,
  encode,
  kernel_registration,
  layouts_coexist,
  parse_strict,
  patch_allowed,
  validate,
)
from .loader import LoadedPackage, check_target, load_file, load_text
from .package_ir import (
  DeviceCaps,
  ElenorPackage,
  GraphSchedule,
  PackageHeader,
  PackageSection,
  RelocationEntry,
  validate_package,
)
from .seal import (
  coverage_table_projection,
  package_hash,
  seal,
  verify,
  verify_control_plane,
  verify_image,
  verify_native_entry,
  verify_rvv_coverage,
)
from .vme_policy import (
  ChainEntry,
  ModeEntry,
  TransitionEntry,
  VmePolicyPayload,
  compile_vme_policy,
  decode_policy_words,
  validate_mode_table_static,
)

__all__ = [
  "ChainEntry",
  "DeviceCaps",
  "ElenorPackage",
  "GraphSchedule",
  "LoadedPackage",
  "ModeEntry",
  "PackageError",
  "PackageHeader",
  "PackageSection",
  "RelocationEntry",
  "TransitionEntry",
  "VmePolicyPayload",
  "canonical_approximation",
  "canonical_equations",
  "canonical_reduction_bounds",
  "check_target",
  "compile_vme_policy",
  "coverage_table_projection",
  "decode_policy_words",
  "encode",
  "kernel_registration",
  "layouts_coexist",
  "load_file",
  "load_text",
  "package_hash",
  "parse_strict",
  "patch_allowed",
  "seal",
  "validate",
  "validate_mode_table_static",
  "validate_package",
  "verify",
  "verify_control_plane",
  "verify_image",
  "verify_native_entry",
  "verify_rvv_coverage",
]

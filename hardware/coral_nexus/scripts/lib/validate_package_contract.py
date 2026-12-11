"""Validate the C014 cn_package/v1 contract (w5_package.contract.yaml) and its derived artifacts.

What it checks:

1. Every `source: {file, line, needle}` anywhere in the contract is READ BACK from the pinned tree or the
   validator (one whole-tree walk, so a nested citation cannot escape).
2. The required contract is held HERE, not in the YAML: version domains, required outer/image/entry/view/
   helper fields, dtype and permission sets, the supported-kernel registry, build states, and the explicit
   trust boundary. A synchronized edit that weakens the YAML and its guard together cannot pass.
3. Unsourced quantities stay `unresolved` with an owner and a reason: slot count and slot capacity may not
   be filled with a number (the C010/C013 rule), and the fixed upstream defaults are read back.
4. `kernels/bindings/schema.json` is DERIVED from the YAML; it is recomputed here and must match, so the two
   cannot drift. The committed legal example is run through the strict consumer.
5. The consumer is exercised on the committed example: a complete binding seals and reloads.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import yaml

LIB = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB))

import package_contract as pc  # noqa: E402

H = LIB.parents[1]
REPO = LIB.parents[3]
UPSTREAM = H / "upstream" / "coralnpu"
SCHEMA = H / "kernels" / "bindings" / "schema.json"
EXAMPLES = H / "kernels" / "bindings" / "examples"
EXAMPLE = EXAMPLES / "k_vme_bf16_acc.package.json"
EXAMPLE_SCALAR = EXAMPLES / "k_scalar_add7.package.json"
REQUEST = H / "protocol" / "field_requests" / "w5.yaml"
CATALOG = H / "protocol" / "cn_protocol_v1.yaml"

# ---------------------------------------------------------------------------------------------------
# The required contract. Held here so one edit cannot weaken the YAML and its guard together.
# ---------------------------------------------------------------------------------------------------
REQUIRED_DOMAINS = ("package", "control_plane", "hardware_yaml", "legacy_package")
REQUIRED_DOMAIN_VALUES: dict[str, Any] = {
  "package": {"id": "cn_package/v1"},
  "control_plane": {"schema_version": 3, "compiler_abi": "v3", "wrapped_unchanged": True},
  "hardware_yaml": {"schema_version": 2},
  "legacy_package": {"package_abi_version": 1, "status": "not_inherited"},
}
REQUIRED_OUTER_FIELDS = (
  "package_schema",
  "control_plane",
  "image",
  "binding_manifest",
  "resource_manifest",
  "target_fingerprint",
  "numeric_profile_id",
  "patch_mask",
  "package_hash",
)
REQUIRED_STRICT = ("unknown_fields", "duplicate_keys", "non_finite_numbers", "wrong_version", "wrong_types")
REQUIRED_HASH_COVERS = (
  "image_sha256",
  "binding_manifest",
  "resource_manifest",
  "target_fingerprint",
  "patch_mask",
  "numeric_profile_id",
  "control_plane_artifact_hash",
)
REQUIRED_IMAGE_FIELDS = ("bytes_sha256", "text_bytes", "entry", "link_layout", "provenance")
REQUIRED_LINK_FIELDS = ("text_base", "text_bytes", "data_base", "data_bytes")
REQUIRED_PROVENANCE = ("builder", "toolchain_lock_sha256", "source_sha256")
REQUIRED_ENTRY_FIELDS = (
  "kernel_id",
  "kernel_version",
  "source_node",
  "ins",
  "outs",
  "initial",
  "scratch",
  "clobber",
  "events",
  "numeric_profile",
  "mode_table",
  "region",
  "patch_mask",
  "helpers",
)
REQUIRED_VIEW_FIELDS = ("handle", "shape", "dtype", "layout", "permission", "alias", "actual_view")
REQUIRED_DTYPES = ("bf16", "f32", "i32")
REQUIRED_PERMISSIONS = ("r", "w", "rw")
REQUIRED_INITIAL = ("vtzero", "vtmv", "tile_load")
REQUIRED_FAMILIES = (
  "matmul",
  "gather",
  "scatter",
  "softmax",
  "softmax_online",
  "norm",
  "reduce_sum",
  "pow",
  "add",
  "recurrence",
  "scan",
  "relu",
  "rope",
  "packing",
)
REQUIRED_KERNELS = {
  "K-VME-BF16-ACC": {"version": 1, "family": "matmul", "class": "vme", "mode_table": "reference"},
  "K-SCALAR-ADD7": {"version": 1, "family": "scalar", "class": "scalar"},
  # Authorized C041 G1 reopen: registry-only additions; ADD7 stays and unknown ids/versions stay rejected.
  "K-SCALAR-FLAGSCLR": {"version": 1, "family": "scalar", "class": "scalar"},
  "K-SCALAR-REDIRECT": {"version": 1, "family": "scalar", "class": "scalar"},
  "K-SCALAR-ISA": {"version": 1, "family": "scalar", "class": "scalar"},
  # Authorized C048 G1 reopen: the four C048 tensor families, one full kernel and one _tail
  # kernel each. A full kernel runs the frozen C012 reference table; every _tail kernel runs
  # the separately sealed tm=12 template (additional table file below), never a copy of the
  # reference rows. launch_rule vme_frame binds each entry to binding_manifest.vme.
  "K-MATMUL-KBLOCK": {
    "version": 1, "family": "matmul_kblock", "class": "vme",
    "mode_table": "reference", "launch_rule": "vme_frame",
  },
  "K-MATMUL-KBLOCK-TAIL": {
    "version": 1, "family": "matmul_kblock", "class": "vme",
    "mode_table": "c048_tm12", "launch_rule": "vme_frame",
  },
  "K-CONV-IM2COL": {
    "version": 1, "family": "conv_im2col", "class": "vme",
    "mode_table": "reference", "launch_rule": "vme_frame",
  },
  "K-CONV-IM2COL-TAIL": {
    "version": 1, "family": "conv_im2col", "class": "vme",
    "mode_table": "c048_tm12", "launch_rule": "vme_frame",
  },
  "K-QK-TRANSPOSE": {
    "version": 1, "family": "qk_transpose", "class": "vme",
    "mode_table": "reference", "launch_rule": "vme_frame",
  },
  "K-QK-TRANSPOSE-TAIL": {
    "version": 1, "family": "qk_transpose", "class": "vme",
    "mode_table": "c048_tm12", "launch_rule": "vme_frame",
  },
  "K-AV-PRODUCT": {
    "version": 1, "family": "av_product", "class": "vme",
    "mode_table": "reference", "launch_rule": "vme_frame",
  },
  "K-AV-PRODUCT-TAIL": {
    "version": 1, "family": "av_product", "class": "vme",
    "mode_table": "c048_tm12", "launch_rule": "vme_frame",
  },
  # Authorized C049 G1 reopen: the six RVV families, one full kernel and one _tail kernel each.
  # class rvv binds each entry to binding_manifest.rvv (launch_rule rvv_frame).
  "K-RVV-ADD": {
    "version": 1, "family": "add", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-ADD-TAIL": {
    "version": 1, "family": "add", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-RELU": {
    "version": 1, "family": "relu", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-RELU-TAIL": {
    "version": 1, "family": "relu", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-POW": {
    "version": 1, "family": "pow", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-POW-TAIL": {
    "version": 1, "family": "pow", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-REDUCE-SUM": {
    "version": 1, "family": "reduce_sum", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-REDUCE-SUM-TAIL": {
    "version": 1, "family": "reduce_sum", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-ROPE": {
    "version": 1, "family": "rope", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-ROPE-TAIL": {
    "version": 1, "family": "rope", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-PACKING": {
    "version": 1, "family": "packing", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-PACKING-TAIL": {
    "version": 1, "family": "packing", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  # Authorized C050 G1 reopen: softmax, softmax_online and norm families (full and _tail).
  "K-RVV-SOFTMAX": {
    "version": 1, "family": "softmax", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-SOFTMAX-TAIL": {
    "version": 1, "family": "softmax", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-SOFTMAX-ONLINE": {
    "version": 1, "family": "softmax_online", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-SOFTMAX-ONLINE-TAIL": {
    "version": 1, "family": "softmax_online", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-NORM": {
    "version": 1, "family": "norm", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-NORM-TAIL": {
    "version": 1, "family": "norm", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  # Authorized C051 G1 reopen: bounded recurrence and scan families (full and _tail).
  "K-RVV-RECURRENCE": {
    "version": 1, "family": "recurrence", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-RECURRENCE-TAIL": {
    "version": 1, "family": "recurrence", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-SCAN": {
    "version": 1, "family": "scan", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
  "K-RVV-SCAN-TAIL": {
    "version": 1, "family": "scan", "class": "rvv",
    "mode_table": "none", "launch_rule": "rvv_frame",
  },
}
REQUIRED_SCALAR = {
  "mode_table": "none",
  "initial_method": "none",
  "region": {"start": False, "end": False, "chains_empty": True},
  "view_dtypes": ["i32"],
  "helpers_exact": ["mfe_submit", "wait", "signal_phase", "task_ret"],
}
# The only registered launch rules (the C048 vme_frame rule binding_manifest.vme spells and the
# C049 rvv_frame rule binding_manifest.rvv spells). A registration that carries no launch_rule
# keeps its original rules, so the key on any other kernel — or any other value — is a
# deliberate-change error, never silent.
REQUIRED_LAUNCH_RULES = ("vme_frame", "rvv_frame")
REQUIRED_LAUNCH_RULE_KERNELS = frozenset(
  kid for kid, want in REQUIRED_KERNELS.items() if "launch_rule" in want
)
# binding_manifest.vme: the exact enum-ish pins of the landed block. The prose keys
# (frame_layout/view_rule) are pinned by needle; transfers and policy_pin are sub-blocks
# with their own exact shapes, pinned the same way the scalar rule block is.
REQUIRED_VME_LAUNCH = {
  "launch_rule": "vme_frame",
  "launch_descriptors": "forbidden",
  "linked_slot": "forbidden",
  "frame_base_register": "a0",
  "reject": (
    "VME_VIEWS_MISMATCH",
    "POLICY_PIN_MISMATCH",
    "SLOT_PIN_MISMATCH",
    "NATIVE_ENTRY_MISMATCH",
  ),
}
REQUIRED_VME_TEXT_NEEDLES = {
  "frame_layout": ("l1:<index>", "ins-then-outs"),
  "view_rule": ("handle", "role", "l1:<index>", "shape", "dtype", "permission", "identity"),
}
REQUIRED_VME_TRANSFERS: dict[str, Any] = {
  "keys": ("group_channel", "trusted_metadata", "native_mover", "native_mover_capability", "rule"),
  "native_mover": "tensor_launch_agent",
  "capability_keys": ("required_for", "approval", "runtime_check", "static_evidence", "rule"),
  "capability": {
    "required_for": "native_entry",
    "needles": {
      "approval": ("approved", "C048"),
      "runtime_check": ("fails closed",),
      "static_evidence": ("two fixed slots", "policy pin", "asm ranges", "never claims"),
      "rule": ("native_entry", "tensor_launch_agent", "not runtime proof"),
    },
  },
  "needles": {
    "group_channel": ("Frame",),
    "trusted_metadata": ("MFE",),
    "rule": ("fails closed", "HELPER_WRONG_CLASS", "tensor_launch_agent"),
  },
}
REQUIRED_VME_POLICY_PIN = {
  "required_for_launch_rule": "vme_frame",
  "written_by": "build",
  "required_fields": ("table_sha256", "policy_sha256"),
  "rule_needles": ("package_hash",),
}

REQUIRED_VME_SLOT_PIN = {
  "required_for_launch_rule": "vme_frame",
  "written_by": "build",
  "required_fields": ("slot", "program_id", "freeze_sha256"),
  "rule_needles": ("slot_freeze", "slot_program_id"),
}
REQUIRED_VME_CARRIER = {
  "ref": "protocol/w3_vme_decl_carrier_v2.json",
  "form": "csrrwi_x0_immediate",
  "written_by": "kernel_native_entry",
  "audited_by": "build_disassembly",
  "rule_needles": ("csrrwi", "5-bit", "DECL_ACCESS_FORM"),
}
REQUIRED_VME_NATIVE_ENTRY: dict[str, Any] = {
  "required_for_launch_rule": "vme_frame",
  "written_by": "build",
  "required_fields": ("asm_ranges",),
  "carrier_ref": "protocol/w3_vme_decl_carrier_v2.json",
  "range": {
    "unit": "bytes",
    "origin": "text",
    "half_open": True,
    "alignment": 4,
    "ordered": True,
    "overlap": "reject",
  },
  "symbols": {"begin_prefix": "__cn_asm_begin_", "end_prefix": "__cn_asm_end_"},
  "rule_needles": ("NATIVE_ENTRY_MISMATCH", "symtab", "vset*", "task_ret"),
}
# Separately sealed per-template tables named by binding_manifest.mode_table.additional_refs.
# The effective table set is the UNION of the primary ref and these, loaded by contract path.
REQUIRED_TABLE_ADDITIONAL_REFS = ("protocol/w5_c048_mode_tables_v1.json",)
REQUIRED_TABLE_SCHEMA = "cn_vme_mode_tables/v1"
REQUIRED_SCALAR_OPERAND: dict[str, dict[str, Any]] = {
  "mfe_submit": {"field": "index", "from": "launch_descriptors"},
  "wait": {"field": "index", "from": "wait_events"},
  "signal_phase": {"field": "phase", "values": [0, 1], "unique_per_entry": True},
  "task_ret": {"field": "code", "values": [0]},
}
REQUIRED_DESCRIPTOR = {
  "required_for_class": "scalar",
  "descriptor_format_ref": "protocol/scalar_helper_abi_v1.json",
  "required_fields": ["index", "direction", "handle", "bytes", "slot_offset", "frame_offset"],
  "directions": ["l2_to_frame", "frame_to_l2"],
  "dense_index": True,
  "min_per_direction": 1,
  "alignment": "element",
}
REQUIRED_LINKED_SLOT = {
  "required_for_class": "scalar",
  "required_fields": [
    "slot",
    "program_id",
    "entry",
    "text_base",
    "text_bytes",
    "data_base",
    "data_bytes",
    "image_sha256",
    "freeze_sha256",
  ],
  "slot_names": ["A", "B"],
  "slot_program_id": {"A": 1, "B": 2},
}
# binding_manifest.rvv (authorized C049 G1 reopen): the RVV class block. The canonical equation
# map is held HERE too, so a synchronized edit of the YAML strings and the consumer's expectation
# cannot pass silently; signatures bind N across views with these exact templates.
REQUIRED_RVV = {
  "launch_rule": "rvv_frame",
  "mode_table": "none",
  "initial_method": "none",
  "view_dtypes": ["bf16"],
  "handles": {"ins_one": ["x"], "ins_two": ["x", "b"], "outs": ["y"]},
  "shares_scalar_rules": [
    "launch_descriptors", "linked_slot", "helper_operand", "wait_events", "helpers_exact",
  ],
}
REQUIRED_RVV_EQUATIONS = {
  "add": "Y[i] = narrow_rne(X[i] + B[i])",
  "relu": "Y[i] = narrow_rne(maxNum(X[i], +0.0))",
  "pow": "Y[i] = narrow_rne(X[i] * X[i])",
  "reduce_sum": "Y[0] = narrow_rne(foldl(fadd_rne, +0.0, X[0:N]))",
  "rope": "Y[j,0:2] = narrow_rne((X[j,0]*B[j,0] - X[j,1]*B[j,1], X[j,0]*B[j,1] + X[j,1]*B[j,0]))",
  "packing": "Y[c,i] = narrow_rne(widen(X[i,c]))",
  "softmax": (
    "Y[i] = narrow_rne(exp_approx(X[i] - foldl(maxNum, -inf, X[0:N])) / "
    "foldl(fadd_rne, +0.0, exp_approx(X[0:N] - foldl(maxNum, -inf, X[0:N]))))"
  ),
  "softmax_online": "Y[i] = narrow_rne(exp_approx(X[i] - online_max(X[0:N])) / online_sum(X[0:N]))",
  "norm": (
    "Y[i] = narrow_rne(((X[i] - mean_rne(X[0:N])) / "
    "sqrt_heron12_rne(var_rne(X[0:N], mean_rne(X[0:N])) + eps_f32)) * B[0,i] + B[1,i])"
  ),
  "recurrence": "Y[t,i] = narrow_rne(recurrence_fma_rne(s_init_f32, B[0:t+1,i], X[0:t+1,i]))",
  "scan": "Y[t,i] = narrow_rne(scan_add_rne(s_init_f32, X[0:t+1,i]))",
}
REQUIRED_RVV_SIGNATURES = {
  "add": {"ins": [["N"], ["N"]], "outs": [["N"]]},
  "relu": {"ins": [["N"]], "outs": [["N"]]},
  "pow": {"ins": [["N"]], "outs": [["N"]]},
  "reduce_sum": {"ins": [["N"]], "outs": [[1]]},
  "rope": {"ins": [["N", 2], ["N", 2]], "outs": [["N", 2]]},
  "packing": {"ins": [["N", 2]], "outs": [[2, "N"]]},
  "softmax": {"ins": [["N"]], "outs": [["N"]]},
  "softmax_online": {"ins": [["N"]], "outs": [["N"]]},
  "norm": {"ins": [["N"], [2, "N"]], "outs": [["N"]]},
  "recurrence": {"ins": [["T", "N"], ["T", "N"]], "outs": [["T", "N"]]},
  "scan": {"ins": [["T", "N"]], "outs": [["T", "N"]]},
}
REQUIRED_RVV_TABLE_SOURCE = {
  "required_for_family": ["rope"],
  "required_fields": ["format", "origin", "bytes_hex", "sha256"],
  "format": "bf16_le_interleaved_cos_sin",
}
REQUIRED_RVV_APPROXIMATION: dict[str, Any] = {
  "required_for_family": ["softmax", "softmax_online"],
  "required_fields": [
    "algorithm",
    "z_floor_f32_hex",
    "scale_f32_hex",
    "squarings",
    "coefficients_f32_hex",
    "max_abs_error",
  ],
  "algorithm": "exp_taylor4_scale64_sq6_clamped_rne_v1",
  "z_floor_f32_hex": "c1a00000",
  "scale_f32_hex": "3c800000",
  "squarings": 6,
  "coefficients_f32_hex": ["3f800000", "3f800000", "3f000000", "3e2aaaab", "3d2aaaab"],
  "max_abs_error": {"numerator": 1, "denominator": 256},
}
REQUIRED_RVV_REDUCTION_BOUNDS: dict[str, Any] = {
  "required_for_family": ["softmax", "softmax_online", "norm"],
  "required_fields": ["max_sequence_len", "state_window", "initial_state", "domain"],
  "max_sequence_len": 16,
  "state_window": 8,
  "domain": {"x_min_bf16_hex": "c380", "x_max_bf16_hex": "4380"},
  "initial_state_by_family": {
    "softmax": {"max_f32_hex": "ff800000", "sum_f32_hex": "00000000"},
    "softmax_online": {"running_max_f32_hex": "ff800000", "running_sum_f32_hex": "00000000"},
    "norm": {
      "mean_acc_f32_hex": "00000000",
      "var_acc_f32_hex": "00000000",
      "eps_f32_hex": "37800000",
      "heron_seed_f32_hex": "3f800000",
      "heron_steps": 12,
    },
  },
}
REQUIRED_RVV_RECURRENCE_BOUNDS: dict[str, Any] = {
  "required_for_family": ["recurrence", "scan"],
  "required_fields": [
    "max_steps",
    "state_window",
    "initial_state",
    "domain",
    "fp_ops_per_step",
    "reassociation",
  ],
  "by_family": {
    "recurrence": {
      "max_steps": 8,
      "state_window": 8,
      "reassociation": "forbidden",
      "domain": {
        "x_min_bf16_hex": "c280",
        "x_max_bf16_hex": "4280",
        "alpha_min_bf16_hex": "bf80",
        "alpha_max_bf16_hex": "3f80",
      },
      "initial_state": {"state_f32_hex": "00000000"},
      "fp_ops_per_step": {"vfmacc.vv": 1, "vfncvtbf16.f.f.w": 1},
    },
    "scan": {
      "max_steps": 16,
      "state_window": 8,
      "reassociation": "forbidden",
      "domain": {"x_min_bf16_hex": "c380", "x_max_bf16_hex": "4380"},
      "initial_state": {"state_f32_hex": "00000000"},
      "fp_ops_per_step": {"vfadd.vv": 1, "vfncvtbf16.f.f.w": 1},
    },
  },
}
REQUIRED_RVV_COVERAGE = {
  "required_for_launch_rule": "rvv_frame",
  "written_by": "build",
  "required_fields": ["table_sha256", "instruction_count"],
  "table_path": "verification/oracle/oracle_capability.json",
}
REQUIRED_RVV_REJECT = (
  "RVV_VIEWS_MISMATCH",
  "RVV_LAUNCH_MISMATCH",
  "EQUATION_MISMATCH",
  "RVV_SIGNATURE_MISMATCH",
  "TABLE_SOURCE_DIGEST",
  "TABLE_SOURCE_SHAPE",
  "COVERAGE_TABLE_MISMATCH",
  "COVERAGE_COUNT_MISMATCH",
  "INSTRUCTION_NOT_COVERED",
  "HELPER_CARRIER_FORM",
  "APPROXIMATION_MISMATCH",
  "REDUCTION_BOUNDS_MISMATCH",
  "RECURRENCE_BOUNDS_MISMATCH",
  "RECURRENCE_FP_COUNT_MISMATCH",
  "UNCONTROLLED_CONTROL_FLOW",
  "HELPER_IN_BRANCH",
)
REQUIRED_RVV_TEXT_NEEDLES = {
  "rule": ("VERBATIM", "MUST NOT carry policy_pin"),
  "equation_rule": ("byte for byte", "EQUATION_MISMATCH"),
  "signature_rule": ("l1:<index>", "N binds"),
  "scratch_rule": ("Arena", "contiguous", "after every operand range"),
  "window_bytes.rule": ("logical extent", "LOGICAL", "never by a sealed window"),
}
SCALAR_HELPER_ABI = H / "protocol" / "scalar_helper_abi_v1.json"
REQUIRED_HELPERS = {
  "region_start": ("nexus.mregion.start", "REGION_START"),
  "region_end": ("nexus.mregion.end", "REGION_END"),
  "chain_first": ("nexus.mregion.first", "CHAIN_FIRST"),
  "chain_continue": ("nexus.mregion.continue", "CHAIN_CONTINUE"),
  "chain_final": ("nexus.mregion.final", "CHAIN_FINAL"),
  "mfe_submit": ("nexus.mfe.submit", "MFE_SUBMIT"),
  "wait": ("nexus.event.wait", "WAIT"),
  "signal_phase": ("nexus.phase.signal", "SIGNAL_PHASE"),
  "task_ret": ("nexus.task.ret", "TASK_RET"),
}
REQUIRED_HELPER_FIELDS = ("name", "csr", "observable", "barrier", "params", "resources")
REQUIRED_BARRIERS = ("volatile_asm_memory_clobber", "compiler_fence_seq_cst")
REQUIRED_PATCH_LAYERS = ("runtime", "uce", "mfe")
REQUIRED_BUILD_STATES = ("AUTHORED", "COMPILED", "MEASURED", "RECHECKED", "SEALED", "LOADED")
# Upstream defaults the contract cites; each is also read back from the pinned tree through its source.
REQUIRED_CAPACITIES = {"itcm_bytes": 8192, "dtcm_bytes": 32768, "stack_bytes": 128}
UNRESOLVED_REQUIRED = {"slot_count": "C018", "slot_capacity": "C018"}
TRUST_FALSE = ("loader_proves_machine_code",)
TRUST_REQUIRED_TRUE_KEYS = ("delete_required_step_with_recomputed_hash",)


# ---------------------------------------------------------------------------------------------------
def _read_line(file: str, line: int) -> str | None:
  for root in (REPO, UPSTREAM):
    path = root / file
    if path.is_file():
      lines = path.read_text().splitlines()
      return lines[line - 1] if 0 < line <= len(lines) else None
  return None


def iter_sources(node: Any, where: str = "") -> list[tuple[str, dict]]:
  found: list[tuple[str, dict]] = []
  if isinstance(node, dict):
    if isinstance(node.get("file"), str) and isinstance(node.get("line"), int):
      found.append((where, node))
    for key, value in node.items():
      found.extend(iter_sources(value, f"{where}.{key}"))
  elif isinstance(node, list):
    for index, value in enumerate(node):
      found.extend(iter_sources(value, f"{where}[{index}]"))
  return found


def check_sources(contract: dict[str, Any], errors: list[str]) -> int:
  count = 0
  for where, src in iter_sources(contract):
    count += 1
    if "needle" not in src:
      errors.append(f"contract{where}: MISSING_SOURCE (need file/line/needle)")
      continue
    text = _read_line(src["file"], src["line"])
    if text is None:
      errors.append(f"contract{where}: SOURCE_FILE_MISSING {src['file']}:{src['line']}")
    elif str(src["needle"]) not in text:
      errors.append(
        f"contract{where}: SOURCE_LINE_MISMATCH {src['file']}:{src['line']} lacks {src['needle']!r}"
      )
  return count


def _eq(errors: list[str], where: str, got: Any, want: Any) -> None:
  if got != want:
    errors.append(f"{where}: {got!r} != required {want!r}")

def check_mode_table_union(bm: dict[str, Any], errors: list[str]) -> set[str] | None:
  """The table ids of every file binding_manifest.mode_table names (ref + additional_refs),
  loaded by contract path only: the sealed tables form one union, never a second registry."""
  mt = bm.get("mode_table")
  if not isinstance(mt, dict):
    return None
  _eq(
    errors,
    "binding_manifest.mode_table.additional_refs",
    tuple(mt.get("additional_refs") or []),
    REQUIRED_TABLE_ADDITIONAL_REFS,
  )
  tables: set[str] = set()
  for rel in [mt.get("ref"), *(mt.get("additional_refs") or [])]:
    if not isinstance(rel, str):
      errors.append("binding_manifest.mode_table: ref/additional_refs must name files")
      return None
    path = H / rel
    if not path.is_file():
      errors.append(f"binding_manifest.mode_table: {rel} is missing")
      continue
    try:
      data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
      errors.append(f"binding_manifest.mode_table: {rel} is unreadable ({exc})")
      continue
    if data.get("schema") != REQUIRED_TABLE_SCHEMA:
      errors.append(f"binding_manifest.mode_table: {rel} is not {REQUIRED_TABLE_SCHEMA}")
      continue
    ids = {
      name
      for name, body in data.items()
      if isinstance(body, dict) and "modes" in body and "transitions" in body
    }
    for name in sorted(ids & tables):
      errors.append(f"binding_manifest.mode_table: {rel} redefines table {name!r}")
    tables |= ids
  return tables


def check_required(contract: dict[str, Any], errors: list[str]) -> None:
  dom = contract["version_domains"]
  for name in REQUIRED_DOMAINS:
    if name not in dom:
      errors.append(f"version_domains.{name}: required domain is missing")
      continue
    for key, want in REQUIRED_DOMAIN_VALUES[name].items():
      _eq(errors, f"version_domains.{name}.{key}", dom[name].get(key), want)
  if len(
    {
      json.dumps(dom[n].get("id", dom[n].get("schema_version", dom[n].get("package_abi_version"))))
      for n in dom
      if n != "rule"
    }
  ) != len(REQUIRED_DOMAINS):
    errors.append(
      "version_domains: two domains share a version number (a number is never reused across domains)"
    )
  if sorted(dom["package"].get("independent_of", [])) != sorted(
    ["control_plane", "hardware_yaml", "legacy_package"]
  ):
    errors.append(
      "version_domains.package.independent_of: must name control_plane, hardware_yaml, legacy_package"
    )
  pkg = contract["package"]
  _eq(errors, "package.required_fields", tuple(pkg["required_fields"]), REQUIRED_OUTER_FIELDS)
  for key in REQUIRED_STRICT:
    if pkg["strict"].get(key) != "reject":
      errors.append(f"package.strict.{key}: must be 'reject'")
  _eq(errors, "package.package_hash.covers", tuple(pkg["package_hash"]["covers"]), REQUIRED_HASH_COVERS)
  if pkg["package_hash"].get("excludes_itself") is not True:
    errors.append(
      "package.package_hash.excludes_itself: must be true (a hash that covers itself is a cycle)"
    )
  if pkg["package_hash"].get("algorithm") != "sha256":
    errors.append("package.package_hash.algorithm: must be sha256")
  if pkg["numeric_profile"].get("status_allowed") != ["experimental"]:
    errors.append("package.numeric_profile.status_allowed: only 'experimental' may be sealed here")
  if pkg["numeric_profile"].get("must_equal_id") != "w3_bf16_fp32_rod_v1":
    errors.append("package.numeric_profile.must_equal_id: must name the C011 profile id")

  img = contract["image"]
  _eq(errors, "image.required_fields", tuple(img["required_fields"]), REQUIRED_IMAGE_FIELDS)
  _eq(
    errors,
    "image.link_layout.required_fields",
    tuple(img["link_layout"]["required_fields"]),
    REQUIRED_LINK_FIELDS,
  )
  _eq(
    errors,
    "image.provenance.required_fields",
    tuple(img["provenance"]["required_fields"]),
    REQUIRED_PROVENANCE,
  )
  if (
    img["link_layout"].get("overlap") != "reject"
    or img["link_layout"].get("relocation_by_loader") != "forbidden"
  ):
    errors.append("image.link_layout: overlap must be rejected and loader relocation forbidden")
  if img["link_layout"].get("fixed_prelink") is not True:
    errors.append("image.link_layout.fixed_prelink: must be true")
  if "estimate_rejected" not in img["text_bytes"]:
    errors.append("image.text_bytes.estimate_rejected: an estimated text length must stay rejected")
  for name, want in REQUIRED_CAPACITIES.items():
    cap = img["capacities"].get(name)
    if cap is None:
      errors.append(f"image.capacities.{name}: required capacity is missing")
    else:
      _eq(errors, f"image.capacities.{name}.value", cap.get("value"), want)
      if "source" not in cap:
        errors.append(f"image.capacities.{name}: a hardware default needs its own source")
  for name, owner in UNRESOLVED_REQUIRED.items():
    item = img.get(name)
    if not isinstance(item, dict) or item.get("value") != "unresolved":
      errors.append(f"image.{name}: must stay 'unresolved' (a number here would be invented)")
      continue
    _eq(errors, f"image.{name}.owner", item.get("owner"), owner)
    if not str(item.get("reason") or "").strip():
      errors.append(f"image.{name}: an unresolved quantity needs a reason")
    extra = set(item) - {"value", "owner", "reason"}
    if extra:
      errors.append(
        f"image.{name}: carries {sorted(extra)}; an unsourced entry holds only value/owner/reason"
      )

  res = contract["residency"]
  if res["slots"].get("min_coexisting") != 2 or res["slots"].get("non_overlapping") is not True:
    errors.append("residency.slots: at least two non-overlapping images must coexist")
  if sorted(res["slots"].get("reuse_requires", [])) != ["invalidation_ack", "zero_references"]:
    errors.append("residency.slots.reuse_requires: must be zero_references and invalidation_ack")
  if (
    res["mutable_area"].get("isolated_from_text") is not True
    or res["mutable_area"].get("per_context_instance") is not True
  ):
    errors.append("residency.mutable_area: must be isolated from text and per Context")
  _eq(
    errors, "residency.identity", tuple(res["identity"]), ("program_id", "version", "package_hash", "epoch")
  )

  bm = contract["binding_manifest"]
  _eq(
    errors,
    "binding_manifest.entry_required_fields",
    tuple(bm["entry_required_fields"]),
    REQUIRED_ENTRY_FIELDS,
  )
  _eq(
    errors, "binding_manifest.view_required_fields", tuple(bm["view_required_fields"]), REQUIRED_VIEW_FIELDS
  )
  _eq(errors, "binding_manifest.view.dtypes", tuple(bm["view"]["dtypes"]), REQUIRED_DTYPES)
  _eq(errors, "binding_manifest.view.permissions", tuple(bm["view"]["permissions"]), REQUIRED_PERMISSIONS)
  _eq(errors, "binding_manifest.view.layouts", tuple(bm["view"]["layouts"]), ("contiguous",))
  _eq(errors, "binding_manifest.initial.methods", tuple(bm["initial"]["methods"]), REQUIRED_INITIAL)
  _eq(
    errors,
    "binding_manifest.required_kernel_families",
    tuple(bm["required_kernel_families"]),
    REQUIRED_FAMILIES,
  )
  rule = bm["tensor_dtype_rule"]
  if (rule.get("tensor_in"), rule.get("tensor_out"), rule.get("accumulator")) != ("bf16", "bf16", "f32"):
    errors.append("binding_manifest.tensor_dtype_rule: BF16 in, BF16 out, FP32 accumulator")
  if rule.get("int8_new_on_tensor_path") != "forbidden" or rule.get("external_f32_output") != "forbidden":
    errors.append("binding_manifest.tensor_dtype_rule: INT8 and external FP32 output must stay forbidden")
  if bm["scratch"].get("bound_source_values") != ["static_analysis"]:
    errors.append("binding_manifest.scratch.bound_source_values: only static_analysis is a bound")
  if (
    bm["events"].get("required") != ["completion"] or bm["events"].get("unique_within_context") is not True
  ):
    errors.append("binding_manifest.events: completion is required and names are unique within a Context")
  kernels = {k["id"]: k for k in bm["supported_kernels"]}
  for kid, want in REQUIRED_KERNELS.items():
    k = kernels.get(kid)
    if k is None:
      errors.append(f"binding_manifest.supported_kernels: required kernel {kid} is missing")
      continue
    for key, val in want.items():
      _eq(errors, f"binding_manifest.supported_kernels.{kid}.{key}", k.get(key), val)
  for kid in sorted(set(kernels) - set(REQUIRED_KERNELS)):
    errors.append(
      f"binding_manifest.supported_kernels.{kid}: not in the validator's required set; add it deliberately"
    )
  # launch rules and the table union (authorized C048 reopen)
  for kid, k in kernels.items():
    lr = k.get("launch_rule")
    if lr is not None and lr not in REQUIRED_LAUNCH_RULES:
      errors.append(
        f"binding_manifest.supported_kernels.{kid}.launch_rule: {lr!r} is not a registered launch rule"
      )
    if lr is not None and kid not in REQUIRED_LAUNCH_RULE_KERNELS:
      errors.append(
        f"binding_manifest.supported_kernels.{kid}.launch_rule: only the C048 vme_frame kernels carry one"
      )
  tables = check_mode_table_union(bm, errors)
  if tables is not None:
    for kid, k in kernels.items():
      table = k.get("mode_table")
      if isinstance(table, str) and table != "none" and table not in tables:
        errors.append(
          f"binding_manifest.supported_kernels.{kid}.mode_table: {table!r} is in no table file "
          "the contract names (ref + additional_refs)"
        )
  vme = bm.get("vme")
  if not isinstance(vme, dict):
    errors.append("binding_manifest.vme: the vme_frame launch-rule block is required")
  else:
    for key, want in REQUIRED_VME_LAUNCH.items():
      got = vme.get(key)
      if isinstance(want, tuple):
        got = tuple(got) if isinstance(got, list) else got
      _eq(errors, f"binding_manifest.vme.{key}", got, want)
    for key, needles in REQUIRED_VME_TEXT_NEEDLES.items():
      text = str(vme.get(key) or "")
      for needle in needles:
        if needle not in text:
          errors.append(
            f"binding_manifest.vme.{key}: the rule text must still name {needle!r}"
          )
    transfers = vme.get("transfers")
    if not isinstance(transfers, dict) or set(transfers) != set(REQUIRED_VME_TRANSFERS["keys"]):
      errors.append(
        f"binding_manifest.vme.transfers: must cover exactly {list(REQUIRED_VME_TRANSFERS['keys'])}"
      )
    else:
      _eq(
        errors,
        "binding_manifest.vme.transfers.native_mover",
        transfers.get("native_mover"),
        REQUIRED_VME_TRANSFERS["native_mover"],
      )
      for key, needles in REQUIRED_VME_TRANSFERS["needles"].items():
        text = str(transfers.get(key) or "")
        for needle in needles:
          if needle not in text:
            errors.append(
              f"binding_manifest.vme.transfers.{key}: the rule text must still name {needle!r}"
            )
      capability = transfers.get("native_mover_capability")
      if not isinstance(capability, dict) or set(capability) != set(
        REQUIRED_VME_TRANSFERS["capability_keys"]
      ):
        errors.append(
          "binding_manifest.vme.transfers.native_mover_capability: must cover exactly "
          f"{list(REQUIRED_VME_TRANSFERS['capability_keys'])}"
        )
      else:
        _eq(
          errors,
          "binding_manifest.vme.transfers.native_mover_capability.required_for",
          capability.get("required_for"),
          REQUIRED_VME_TRANSFERS["capability"]["required_for"],
        )
        for key, needles in REQUIRED_VME_TRANSFERS["capability"]["needles"].items():
          text = str(capability.get(key) or "")
          for needle in needles:
            if needle not in text:
              errors.append(
                "binding_manifest.vme.transfers.native_mover_capability."
                f"{key}: the text must still name {needle!r}"
              )
    pin = vme.get("policy_pin")
    if not isinstance(pin, dict):
      errors.append("binding_manifest.vme.policy_pin: the build-written pin block is required")
    else:
      _eq(
        errors,
        "binding_manifest.vme.policy_pin.required_for_launch_rule",
        pin.get("required_for_launch_rule"),
        REQUIRED_VME_POLICY_PIN["required_for_launch_rule"],
      )
      _eq(
        errors,
        "binding_manifest.vme.policy_pin.written_by",
        pin.get("written_by"),
        REQUIRED_VME_POLICY_PIN["written_by"],
      )
      _eq(
        errors,
        "binding_manifest.vme.policy_pin.required_fields",
        tuple(pin.get("required_fields") or []),
        REQUIRED_VME_POLICY_PIN["required_fields"],
      )
      for needle in REQUIRED_VME_POLICY_PIN["rule_needles"]:
        if needle not in str(pin.get("rule") or ""):
          errors.append(
            f"binding_manifest.vme.policy_pin.rule: the rule text must still name {needle!r}"
          )

    spin = vme.get("slot_pin")
    if not isinstance(spin, dict):
      errors.append("binding_manifest.vme.slot_pin: the build-written slot pin block is required")
    else:
      _eq(
        errors,
        "binding_manifest.vme.slot_pin.required_for_launch_rule",
        spin.get("required_for_launch_rule"),
        REQUIRED_VME_SLOT_PIN["required_for_launch_rule"],
      )
      _eq(
        errors,
        "binding_manifest.vme.slot_pin.written_by",
        spin.get("written_by"),
        REQUIRED_VME_SLOT_PIN["written_by"],
      )
      _eq(
        errors,
        "binding_manifest.vme.slot_pin.required_fields",
        tuple(spin.get("required_fields") or []),
        REQUIRED_VME_SLOT_PIN["required_fields"],
      )
      for needle in REQUIRED_VME_SLOT_PIN["rule_needles"]:
        if needle not in str(spin.get("rule") or ""):
          errors.append(
            f"binding_manifest.vme.slot_pin.rule: the rule text must still name {needle!r}"
          )
    carrier = vme.get("declaration_carrier")
    if not isinstance(carrier, dict):
      errors.append("binding_manifest.vme.declaration_carrier: the versioned carrier is required")
    else:
      for key, want in REQUIRED_VME_CARRIER.items():
        if key == "rule_needles":
          for needle in want:
            if needle not in str(carrier.get("rule") or ""):
              errors.append(
                f"binding_manifest.vme.declaration_carrier.rule: the rule text must still name {needle!r}"
              )
          continue
        _eq(errors, f"binding_manifest.vme.declaration_carrier.{key}", carrier.get(key), want)
    native = vme.get("native_entry")
    if not isinstance(native, dict):
      errors.append("binding_manifest.vme.native_entry: the build-written native entry is required")
    else:
      _eq(
        errors,
        "binding_manifest.vme.native_entry.required_for_launch_rule",
        native.get("required_for_launch_rule"),
        REQUIRED_VME_NATIVE_ENTRY["required_for_launch_rule"],
      )
      _eq(
        errors,
        "binding_manifest.vme.native_entry.written_by",
        native.get("written_by"),
        REQUIRED_VME_NATIVE_ENTRY["written_by"],
      )
      _eq(
        errors,
        "binding_manifest.vme.native_entry.required_fields",
        tuple(native.get("required_fields") or []),
        REQUIRED_VME_NATIVE_ENTRY["required_fields"],
      )
      _eq(
        errors,
        "binding_manifest.vme.native_entry.carrier_ref",
        native.get("carrier_ref"),
        REQUIRED_VME_NATIVE_ENTRY["carrier_ref"],
      )
      _eq(
        errors,
        "binding_manifest.vme.native_entry.range",
        native.get("range"),
        REQUIRED_VME_NATIVE_ENTRY["range"],
      )
      symbols = native.get("symbols")
      if not isinstance(symbols, dict):
        errors.append("binding_manifest.vme.native_entry.symbols: required")
      else:
        for key, want in REQUIRED_VME_NATIVE_ENTRY["symbols"].items():
          _eq(errors, f"binding_manifest.vme.native_entry.symbols.{key}", symbols.get(key), want)
      for needle in REQUIRED_VME_NATIVE_ENTRY["rule_needles"]:
        if needle not in str(native.get("rule") or ""):
          errors.append(
            f"binding_manifest.vme.native_entry.rule: the rule text must still name {needle!r}"
          )
  scalar = bm.get("scalar")
  if not isinstance(scalar, dict):
    errors.append("binding_manifest.scalar: the scalar-class rule block is required")
  else:
    for key, want in REQUIRED_SCALAR.items():
      _eq(errors, f"binding_manifest.scalar.{key}", scalar.get(key), want)
    if scalar.get("helper_abi", {}).get("ref") != "protocol/scalar_helper_abi_v1.json":
      errors.append("binding_manifest.scalar.helper_abi.ref: must point at the sealed scalar helper ABI")
    operand = scalar.get("helper_operand")
    if not isinstance(operand, dict) or set(operand) != set(REQUIRED_SCALAR_OPERAND):
      errors.append(
        f"binding_manifest.scalar.helper_operand: must cover exactly {sorted(REQUIRED_SCALAR_OPERAND)}"
      )
    else:
      for name, want in REQUIRED_SCALAR_OPERAND.items():
        for key, val in want.items():
          _eq(errors, f"binding_manifest.scalar.helper_operand.{name}.{key}", operand[name].get(key), val)
    wait_events = scalar.get("wait_events")
    if not isinstance(wait_events, dict) or not str(wait_events.get("rule") or "").strip():
      errors.append("binding_manifest.scalar.wait_events: the descriptor/event index alias must be stated")
    desc = scalar.get("launch_descriptors")
    if not isinstance(desc, dict):
      errors.append("binding_manifest.scalar.launch_descriptors: required")
    else:
      for key, want in REQUIRED_DESCRIPTOR.items():
        _eq(errors, f"binding_manifest.scalar.launch_descriptors.{key}", desc.get(key), want)
    link = scalar.get("linked_slot")
    if not isinstance(link, dict):
      errors.append("binding_manifest.scalar.linked_slot: required")
    else:
      for key, want in REQUIRED_LINKED_SLOT.items():
        _eq(errors, f"binding_manifest.scalar.linked_slot.{key}", link.get(key), want)
    if (
      "launch_descriptors" not in str(scalar.get("rule", ""))
      or "linked_slot" not in str(scalar.get("rule", ""))
      or "MUST NOT" not in str(scalar.get("rule", ""))
    ):
      errors.append(
        "binding_manifest.scalar.rule: must require both sealed fields for scalar "
        "and forbid them otherwise"
      )
    check_scalar_helper_abi(errors)

  rvv = bm.get("rvv")
  if not isinstance(rvv, dict):
    errors.append("binding_manifest.rvv: the rvv_frame launch-rule block is required")
  else:
    for key, want in REQUIRED_RVV.items():
      _eq(errors, f"binding_manifest.rvv.{key}", rvv.get(key), want)
    _eq(errors, "binding_manifest.rvv.equations", rvv.get("equations"), REQUIRED_RVV_EQUATIONS)
    _eq(errors, "binding_manifest.rvv.signatures", rvv.get("signatures"), REQUIRED_RVV_SIGNATURES)
    for key in (
      "narrow_rne",
      "maxNum",
      "foldl",
      "widen",
      "exp_approx",
      "online_max",
      "online_sum",
      "mean_rne",
      "var_rne",
      "sqrt_heron12_rne",
      "eps_f32",
      "recurrence_fma_rne",
      "scan_add_rne",
      "s_init_f32",
    ):
      if key not in (rvv.get("equation_tokens") or {}):
        errors.append(f"binding_manifest.rvv.equation_tokens.{key}: the token semantics are required")
    ts = rvv.get("table_source")
    if not isinstance(ts, dict):
      errors.append("binding_manifest.rvv.table_source: required")
    else:
      for key, want in REQUIRED_RVV_TABLE_SOURCE.items():
        _eq(errors, f"binding_manifest.rvv.table_source.{key}", ts.get(key), want)
    approx = rvv.get("approximation")
    if not isinstance(approx, dict):
      errors.append("binding_manifest.rvv.approximation: required")
    else:
      for key, want in REQUIRED_RVV_APPROXIMATION.items():
        _eq(errors, f"binding_manifest.rvv.approximation.{key}", approx.get(key), want)
      if "APPROXIMATION_MISMATCH" not in str(approx.get("rule") or ""):
        errors.append("binding_manifest.rvv.approximation.rule: must name APPROXIMATION_MISMATCH")
    rb = rvv.get("reduction_bounds")
    if not isinstance(rb, dict):
      errors.append("binding_manifest.rvv.reduction_bounds: required")
    else:
      for key, want in REQUIRED_RVV_REDUCTION_BOUNDS.items():
        _eq(errors, f"binding_manifest.rvv.reduction_bounds.{key}", rb.get(key), want)
      if "REDUCTION_BOUNDS_MISMATCH" not in str(rb.get("rule") or ""):
        errors.append("binding_manifest.rvv.reduction_bounds.rule: must name REDUCTION_BOUNDS_MISMATCH")
    recb = rvv.get("recurrence_bounds")
    if not isinstance(recb, dict):
      errors.append("binding_manifest.rvv.recurrence_bounds: required")
    else:
      for key, want in REQUIRED_RVV_RECURRENCE_BOUNDS.items():
        _eq(errors, f"binding_manifest.rvv.recurrence_bounds.{key}", recb.get(key), want)
      for needle in ("RECURRENCE_BOUNDS_MISMATCH", "RECURRENCE_FP_COUNT_MISMATCH"):
        if needle not in str(recb.get("rule") or ""):
          errors.append(f"binding_manifest.rvv.recurrence_bounds.rule: must name {needle}")
    cov = rvv.get("instruction_coverage")
    if not isinstance(cov, dict):
      errors.append("binding_manifest.rvv.instruction_coverage: required")
    else:
      for key, want in REQUIRED_RVV_COVERAGE.items():
        _eq(errors, f"binding_manifest.rvv.instruction_coverage.{key}", cov.get(key), want)
    _eq(errors, "binding_manifest.rvv.reject", tuple(rvv.get("reject") or []), REQUIRED_RVV_REJECT)
    for key, needles in REQUIRED_RVV_TEXT_NEEDLES.items():
      node: object = rvv
      for part in key.split("."):
        node = (node or {}).get(part) if isinstance(node, dict) else None
      text = str(node or "")
      for needle in needles:
        if needle not in text:
          errors.append(f"binding_manifest.rvv.{key}: the rule text must still name {needle!r}")


  hp = contract["helpers"]
  _eq(errors, "helpers.entry_required_fields", tuple(hp["entry_required_fields"]), REQUIRED_HELPER_FIELDS)
  _eq(errors, "helpers.barrier_kinds", tuple(hp["barrier_kinds"]), REQUIRED_BARRIERS)
  if hp.get("hand_written_numeric_address") != "forbidden":
    errors.append("helpers.hand_written_numeric_address: must stay forbidden")
  got = {h["name"]: (h["csr"], h["kind"]) for h in hp["registered"]}
  if got != REQUIRED_HELPERS:
    errors.append(f"helpers.registered: must be exactly {REQUIRED_HELPERS} (got {got})")

  pm = contract["patch_mask"]
  _eq(errors, "patch_mask.layers", tuple(pm["layers"]), REQUIRED_PATCH_LAYERS)
  if pm.get("undeclared_field_patch") != "reject":
    errors.append("patch_mask.undeclared_field_patch: must be 'reject'")

  b = contract["build"]
  _eq(errors, "build.states", tuple(b["states"]), REQUIRED_BUILD_STATES)
  if (
    b.get("failure_returns_to") != "AUTHORED"
    or b.get("loader_patches") != "forbidden"
    or b.get("immutable_after") != "SEALED"
  ):
    errors.append(
      "build: failure must return to AUTHORED, the Loader must not patch, and SEALED is immutable"
    )
  if (
    b["bounds"].get("measured_is_evidence_only") is not True
    or b["bounds"].get("bound_requires") != "static_analysis"
  ):
    errors.append("build.bounds: a measured value is evidence only; a bound needs static analysis")

  tb = contract["trust_boundary"]
  for key in TRUST_FALSE:
    if tb.get(key) is not False:
      errors.append(f"trust_boundary.{key}: must be false (the Loader does not prove machine code)")
  if tb.get("delete_required_step_with_recomputed_hash") != "reject":
    errors.append("trust_boundary.delete_required_step_with_recomputed_hash: must be 'reject'")
  if sorted(tb.get("machine_code_trusted_via", [])) != sorted(
    ["controlled_kernel", "trusted_build_chain", "numeric_and_protocol_verification"]
  ):
    errors.append("trust_boundary.machine_code_trusted_via: the trust sources must be listed explicitly")
  if contract.get("status") != "draft":
    errors.append("status: must stay draft (C020 seals, not this card)")

VME_DECL_CARRIER = H / "protocol" / "w3_vme_decl_carrier_v2.json"
REQUIRED_CARRIER_KINDS = {
  "REGION_START": ("nexus.mregion.start", 0),
  "REGION_END": ("nexus.mregion.end", 0),
  "CHAIN_FIRST": ("nexus.mregion.first", "chain_id"),
  "CHAIN_CONTINUE": ("nexus.mregion.continue", "chain_id"),
  "CHAIN_FINAL": ("nexus.mregion.final", "chain_id"),
}


def check_vme_carrier(errors: list[str], path: Path = VME_DECL_CARRIER) -> None:
  """The versioned declaration carrier: only csrrwi x0, uimm; START/END 0; chain id in 0..31."""
  try:
    doc = json.loads(path.read_text())
  except (OSError, json.JSONDecodeError) as exc:
    errors.append(f"vme declaration carrier: {path.name} unreadable ({exc})")
    return
  if doc.get("schema") != "cn_vme_decl_carrier/v2":
    errors.append("vme declaration carrier.schema: must be cn_vme_decl_carrier/v2")
    return
  carrier = doc.get("carrier")
  if not isinstance(carrier, dict):
    errors.append("vme declaration carrier.carrier: required")
    return
  _eq(errors, "vme declaration carrier.carrier.kind", carrier.get("kind"), "csrrwi_x0_immediate")
  _eq(errors, "vme declaration carrier.carrier.only_form", carrier.get("only_form"), True)
  _eq(errors, "vme declaration carrier.carrier.reject_code", carrier.get("reject_code"), "DECL_ACCESS_FORM")
  encoding = carrier.get("encoding")
  if not isinstance(encoding, dict):
    errors.append("vme declaration carrier.carrier.encoding: required")
  else:
    for key, want in (("opcode", "0x73"), ("funct3", "0b101"), ("rd", "x0")):
      _eq(errors, f"vme declaration carrier.carrier.encoding.{key}", encoding.get(key), want)
  operands = carrier.get("operands")
  if not isinstance(operands, dict) or set(operands) != set(REQUIRED_CARRIER_KINDS):
    errors.append(
      f"vme declaration carrier.carrier.operands: must cover exactly {sorted(REQUIRED_CARRIER_KINDS)}"
    )
  else:
    for kind, (csr, uimm) in REQUIRED_CARRIER_KINDS.items():
      _eq(errors, f"vme declaration carrier.carrier.operands.{kind}.csr", operands[kind].get("csr"), csr)
      _eq(errors, f"vme declaration carrier.carrier.operands.{kind}.uimm", operands[kind].get("uimm"), uimm)
  chain = carrier.get("chain_id")
  if not isinstance(chain, dict):
    errors.append("vme declaration carrier.carrier.chain_id: required")
  else:
    _eq(errors, "vme declaration carrier.carrier.chain_id.encoding_bits", chain.get("encoding_bits"), 5)
    _eq(errors, "vme declaration carrier.carrier.chain_id.domain", chain.get("domain"), [0, 31])
    _eq(
      errors,
      "vme declaration carrier.carrier.chain_id.reject_code",
      chain.get("reject_code"),
      "DECL_OPERAND_OUT_OF_DOMAIN",
    )
  if carrier.get("no_bitfield") is not True or carrier.get("no_reserved_bits") is not True:
    errors.append("vme declaration carrier.carrier: no bitfield and no reserved bits may be decoded")


def check_scalar_helper_abi(errors: list[str]) -> None:
  """The sealed scalar-helper ABI must name the same helpers on the same CSRs and format the same
  descriptor record; the contract is the authority for the instance tables, the ABI for the carrier."""
  try:
    abi = json.loads(SCALAR_HELPER_ABI.read_text())
  except (OSError, json.JSONDecodeError) as exc:
    errors.append(f"scalar helper abi: {SCALAR_HELPER_ABI.name} unreadable ({exc})")
    return
  helpers = abi.get("helpers")
  declared = {
    h.get("name"): h.get("csr") for h in helpers if isinstance(h, dict)
  } if isinstance(helpers, list) else {}
  want = {name: csr for name, (csr, _kind) in REQUIRED_HELPERS.items() if name in REQUIRED_SCALAR_OPERAND}
  for name, csr in want.items():
    if declared.get(name) != csr:
      errors.append(
        f"scalar helper abi.helpers.{name}: csr {declared.get(name)!r} != contract helper {csr!r}"
      )
  record = abi.get("descriptor_record")
  if isinstance(record, dict):
    _eq(
      errors,
      "scalar helper abi.descriptor_record.required_fields",
      record.get("required_fields"),
      REQUIRED_DESCRIPTOR["required_fields"],
    )
  else:
    errors.append("scalar helper abi.descriptor_record: required")


# ---------------------------------------------------------------------------------------------------
SCHEMA_COMMENT = (
  "Derived from the CS1 W5 package contract and the additive W5 CU package contract. "
  "Structural validation does not verify the compiled control plane, ELF or slot sidecar."
)


def _cu_schema(legacy: dict[str, Any]) -> dict[str, Any]:
  """W5 CU companion; the CS1 contract and its entry schema are not widened."""
  protocol = H / "protocol"
  cu = yaml.safe_load((protocol / "w5_cu_package.contract.yaml").read_bytes())
  policy = yaml.safe_load((protocol / cu["policy_contract"]).read_bytes())
  budget = yaml.safe_load((protocol / cu["target_contract"]).read_bytes())["budget"]
  small = {"type": "integer", "minimum": 0, "maximum": (1 << 32) - 1}
  positive = {**small, "minimum": 1}
  name = {"type": "string", "minLength": 1}
  digest = {"type": "string", "pattern": "^[0-9a-f]{64}$"}

  def record(fields: list[str], **properties: Any) -> dict[str, Any]:
    if set(fields) != set(properties):
      raise ValueError(
        f"CU schema fields disagree with the declared contract: {set(fields) ^ set(properties)}"
      )
    return {"type": "object", "additionalProperties": False, "required": fields, "properties": properties}

  def array(item: dict, **limits: Any) -> dict:
    return {"type": "array", "items": item, **limits}

  s = policy["sections"]
  actions = s["actions"]
  move = record(
    actions["move"],
    kind={"const": "move"},
    carrier={"enum": actions["carriers"]},
    binding=small,
    direction={"enum": actions["directions"]},
    l2_offset=small,
    frame_offset=small,
    byte_length=positive,
    event=small,
  )
  phase = record(actions["phase"], kind={"const": "phase"}, instances=positive, event=small)
  chain = record(actions["chain"], kind={"const": "chain"}, logical_slot=small, bank=small, event=small)
  policy_obj = record(
    policy["header_fields"],
    schema={"const": policy["schema"]},
    target_sha256=digest,
    frame_bytes=positive,
    bindings=array(
      record(
        s["bindings"]["fields"],
        name=name,
        access={"enum": ["r", "w", "rw"]},
        byte_length={**positive, "maximum": 1 << 32},
      )
    ),
    actions=array({"oneOf": [move, phase, chain]}, maxItems=budget["action_table_entries"]),
    task_pairs=small,
    events=array(
      record(s["events"]["fields"], after=array(small, uniqueItems=True)),
      maxItems=budget["event_table_entries"],
    ),
  )
  frame = cu["frame_envelope"]
  region = record(
    frame["region_fields"], name=name, kind={"enum": frame["kinds"]}, offset=small, size_bytes=positive
  )
  legacy_view = legacy["properties"]["ins"]["items"]
  view = {
    **legacy_view,
    "properties": {k: v for k, v in legacy_view["properties"].items() if k != "window_bytes"},
  }
  views = array(view, minItems=1)
  return record(
    cu["entry_fields"],
    entry_class={"const": cu["entry_class"]},
    kernel_id=name,
    kernel_version=positive,
    source_node=name,
    ins=views,
    outs=views,
    linked_slot={"$ref": "#/$defs/cs1Entry/properties/linked_slot"},
    setup_policy=policy_obj,
    frame_envelope=record(frame["fields"], reserved_bytes=positive, regions=array(region, minItems=1)),
    cu_progress=record(cu["progress"]["fields"], version=name, sha256=digest),
  )


def derive_schema(contract: dict[str, Any]) -> dict[str, Any]:
  """Recompute schema.json from the contract (the same derivation that wrote the committed file)."""
  b = contract["binding_manifest"]
  v = b["view"]
  view = {
    "type": "object",
    "additionalProperties": False,
    "required": b["view_required_fields"],
    "properties": {
      "handle": {"type": "string", "minLength": 1},
      "shape": {"type": "array", "minItems": 1, "items": {"type": "integer", "minimum": 1}},
      "dtype": {"enum": v["dtypes"]},
      "layout": {"enum": v["layouts"]},
      "permission": {"enum": v["permissions"]},
      "alias": {"type": ["string", "null"]},
      "actual_view": {"type": "string", "minLength": 1},
      "window_bytes": {"type": "integer", "minimum": 1},
    },
  }
  entry = {
    "type": "object",
    "additionalProperties": False,
    "required": b["entry_required_fields"],
    "properties": {
      "kernel_id": {"type": "string"},
      "kernel_version": {"type": "integer"},
      "source_node": {"type": "string"},
      "ins": {"type": "array", "minItems": 1, "items": view},
      "outs": {"type": "array", "minItems": 1, "items": view},
      "initial": {
        "type": "object",
        "required": ["method"],
        "additionalProperties": False,
        "properties": {
          "method": {"enum": b["initial"]["methods"] + [b["scalar"]["initial_method"]]},
          "note": {"type": "string"},
        },
      },
      "scratch": {
        "type": "array",
        "items": {
          "type": "object",
          "additionalProperties": False,
          "required": b["scratch"]["required_fields"],
          "properties": {
            "name": {"type": "string"},
            "bytes": {"type": "integer", "minimum": 1},
            "bound_source": {"enum": b["scratch"]["bound_source_values"]},
          },
        },
      },
      "clobber": {"type": "array", "items": {"type": "string", "minLength": 1}},
      "events": {
        "type": "object",
        "required": b["events"]["required"],
        "additionalProperties": False,
        "properties": {
          k: {"type": "string", "minLength": 1} for k in b["events"]["required"] + b["events"]["optional"]
        },
      },
      "numeric_profile": {"const": contract["package"]["numeric_profile"]["must_equal_id"]},
      "mode_table": {"type": "string"},
      "equation": {"type": "string", "minLength": 1},
      "table_source": {
        "type": "object",
        "additionalProperties": False,
        "required": b["rvv"]["table_source"]["required_fields"],
        "properties": {
          "format": {"const": b["rvv"]["table_source"]["format"]},
          "origin": {"type": "string", "minLength": 1},
          "bytes_hex": {"type": "string", "minLength": 2, "pattern": "^[0-9a-f]+$"},
          "sha256": {"type": "string", "minLength": 64, "maxLength": 64},
        },
      },
      "approximation": {
        "type": "object",
        "additionalProperties": False,
        "required": b["rvv"]["approximation"]["required_fields"],
        "properties": {
          "algorithm": {"const": b["rvv"]["approximation"]["algorithm"]},
          "z_floor_f32_hex": {"type": "string", "minLength": 8, "maxLength": 8, "pattern": "^[0-9a-f]+$"},
          "scale_f32_hex": {"type": "string", "minLength": 8, "maxLength": 8, "pattern": "^[0-9a-f]+$"},
          "squarings": {"type": "integer", "minimum": 1},
          "coefficients_f32_hex": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string", "minLength": 8, "maxLength": 8, "pattern": "^[0-9a-f]+$"},
          },
          "max_abs_error": {
            "type": "object",
            "additionalProperties": False,
            "required": ["numerator", "denominator"],
            "properties": {
              "numerator": {"type": "integer", "minimum": 1},
              "denominator": {"type": "integer", "minimum": 1},
            },
          },
        },
      },
      "reduction_bounds": {
        "type": "object",
        "additionalProperties": False,
        "required": b["rvv"]["reduction_bounds"]["required_fields"],
        "properties": {
          "max_sequence_len": {"type": "integer", "minimum": 1},
          "state_window": {"type": "integer", "minimum": 1},
          "domain": {
            "type": "object",
            "additionalProperties": False,
            "required": ["x_min_bf16_hex", "x_max_bf16_hex"],
            "properties": {
              "x_min_bf16_hex": {
                "type": "string",
                "minLength": 4,
                "maxLength": 4,
                "pattern": "^[0-9a-f]+$",
              },
              "x_max_bf16_hex": {
                "type": "string",
                "minLength": 4,
                "maxLength": 4,
                "pattern": "^[0-9a-f]+$",
              },
            },
          },
          "initial_state": {"type": "object"},
        },
      },
      "recurrence_bounds": {
        "type": "object",
        "additionalProperties": False,
        "required": b["rvv"]["recurrence_bounds"]["required_fields"],
        "properties": {
          "max_steps": {"type": "integer", "minimum": 1},
          "state_window": {"type": "integer", "minimum": 1},
          "reassociation": {"const": "forbidden"},
          "domain": {"type": "object"},
          "initial_state": {"type": "object"},
          "fp_ops_per_step": {
            "type": "object",
            "additionalProperties": {"type": "integer", "minimum": 1},
          },
        },
      },
      "instruction_coverage": {
        "type": "object",
        "additionalProperties": False,
        "required": b["rvv"]["instruction_coverage"]["required_fields"],
        "properties": {
          "table_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
          "instruction_count": {"type": "integer", "minimum": 1},
        },
      },
      "region": {
        "type": "object",
        "required": ["start", "end", "chains"],
        "additionalProperties": False,
        "properties": {
          "start": {"type": "boolean"},
          "end": {"type": "boolean"},
          "chains": {"type": "array"},
        },
      },
      "launch_descriptors": {
        "type": "array",
        "minItems": 1,
        "items": {
          "type": "object",
          "additionalProperties": False,
          "required": b["scalar"]["launch_descriptors"]["required_fields"],
          "properties": {
            "index": {"type": "integer", "minimum": 0},
            "direction": {"enum": b["scalar"]["launch_descriptors"]["directions"]},
            "handle": {"type": "string", "minLength": 1},
            "bytes": {"type": "integer", "minimum": 1},
            "slot_offset": {"type": "integer", "minimum": 0},
            "frame_offset": {"type": "integer", "minimum": 0},
          },
        },
      },
      "linked_slot": {
        "type": "object",
        "additionalProperties": False,
        "required": b["scalar"]["linked_slot"]["required_fields"],
        "properties": {
          "slot": {"enum": b["scalar"]["linked_slot"]["slot_names"]},
          "program_id": {"type": "integer", "minimum": 1},
          "entry": {"type": "integer", "minimum": 0},
          "text_base": {"type": "integer", "minimum": 0},
          "text_bytes": {"type": "integer", "minimum": 0},
          "data_base": {"type": "integer", "minimum": 0},
          "data_bytes": {"type": "integer", "minimum": 0},
          "image_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
          "freeze_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
        },
      },
      "policy_pin": {
        "type": "object",
        "additionalProperties": False,
        "required": ["table_sha256", "policy_sha256"],
        "properties": {
          "table_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
          "policy_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
        },
      },
      "slot_pin": {
        "type": "object",
        "additionalProperties": False,
        "required": ["slot", "program_id", "freeze_sha256"],
        "properties": {
          "slot": {"enum": list(b["scalar"]["linked_slot"]["slot_names"])},
          "program_id": {"type": "integer", "minimum": 1},
          "freeze_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
        },
      },
      "native_entry": {
        "type": "object",
        "additionalProperties": False,
        "required": b["vme"]["native_entry"]["required_fields"],
        "properties": {
          "asm_ranges": {
            "type": "array",
            "minItems": 1,
            "items": {
              "type": "array",
              "minItems": 2,
              "maxItems": 2,
              "prefixItems": [{"type": "integer", "minimum": 0}, {"type": "integer", "minimum": 1}],
              "items": False,
            },
          }
        },
      },
      "patch_mask": {"type": "array"},
      "helpers": {"type": "array"},
    },
  }
  return {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "cn_package/v1 binding manifest",
    "$comment": SCHEMA_COMMENT,
    "$defs": {"cs1Entry": entry, "cuEntry": _cu_schema(entry)},
    "type": "object",
    "additionalProperties": False,
    "required": ["kernels"],
    "properties": {
      "kernels": {
        "type": "array", "minItems": 1,
        "items": {"oneOf": [{"$ref": "#/$defs/cs1Entry"}, {"$ref": "#/$defs/cuEntry"}]},
        "if": {"contains": {"required": ["entry_class"]}}, "then": {"maxItems": 1},
      }
    },
  }


def check_schema_matches(contract: dict[str, Any], errors: list[str], path: Path = SCHEMA) -> None:
  if not path.is_file():
    errors.append(f"schema: {path} is missing")
    return
  committed = json.loads(path.read_text())
  if committed != derive_schema(contract):
    errors.append(
      "schema: kernels/bindings/schema.json differs from what the contract derives; regenerate it"
    )

def check_examples(contract: dict[str, Any], errors: list[str]) -> None:
  """Every committed example loads under the strict consumer and re-seals to the same hash."""
  expected = {EXAMPLE, EXAMPLE_SCALAR}
  for path in sorted(expected):
    if not path.is_file():
      errors.append(f"example: {path} is missing")
  for path in sorted(EXAMPLES.glob("*.package.json")):
    try:
      package = pc.load(path.read_text(), contract)
    except pc.PackageError as exc:
      errors.append(f"example {path.name}: the committed legal example is rejected: {exc}")
      continue
    sealed = pc.seal({k: v for k, v in package.items() if k != "package_hash"}, contract)
    if sealed["package_hash"] != package["package_hash"]:
      errors.append(f"example {path.name}: re-sealing gives a different package_hash")

def check_example(contract: dict[str, Any], errors: list[str], path: Path = EXAMPLE) -> None:
  """Single-path check kept for tests that point the checker at a broken or absent file."""
  if not path.is_file():
    errors.append(f"example: {path} is missing")
    return
  try:
    package = pc.load(path.read_text(), contract)
  except pc.PackageError as exc:
    errors.append(f"example: the committed legal example is rejected: {exc}")
    return
  sealed = pc.seal({k: v for k, v in package.items() if k != "package_hash"}, contract)
  if sealed["package_hash"] != package["package_hash"]:
    errors.append("example: re-sealing the committed example gives a different package_hash")


def check_field_request(request: dict[str, Any], contract: dict[str, Any], errors: list[str]) -> None:
  if request.get("schema") != "cn_field_request/v1" or request.get("package") != "W5":
    errors.append("field_request: schema/package must be cn_field_request/v1 + W5")
  catalog = {m["name"] for m in yaml.safe_load(CATALOG.read_text())["messages"]}
  names = {d["name"] for d in yaml.safe_load(pc.CSR_NAMES.read_text())["declared"]}
  for item in request.get("messages") or []:
    known = item.get("message") in catalog
    if known and item.get("new") is True:
      errors.append(f"field_request.messages.{item.get('message')}: already in the C009 catalog, not new")
    if not known and item.get("new") is not True:
      errors.append(
        f"field_request.messages.{item.get('message')}: not in the C009 catalog; mark new: true"
      )
  for item in request.get("helpers") or []:
    if item.get("csr") not in names:
      errors.append(
        f"field_request.helpers.{item.get('name')}: csr {item.get('csr')!r} is not in csr_name_map.yaml"
      )
    for banned in ("address", "bits", "opcode", "width_bits", "encoding"):
      if banned in item:
        errors.append(f"field_request.helpers.{item.get('name')}.{banned}: invented value (INVENTED_VALUE)")
  asked = {h.get("name") for h in request.get("helpers") or []}
  if asked != set(REQUIRED_HELPERS):
    errors.append(f"field_request.helpers: must be exactly {sorted(REQUIRED_HELPERS)}")
  fields = request.get("package_fields") or []
  if tuple(f.get("name") for f in fields) != REQUIRED_OUTER_FIELDS:
    errors.append(f"field_request.package_fields: must list exactly {list(REQUIRED_OUTER_FIELDS)}")
  contract_fields = set(contract["package"]["required_fields"])
  for f in fields:
    if f.get("name") not in contract_fields:
      errors.append(f"field_request.package_fields.{f.get('name')}: not a field of the contract")


# ---------------------------------------------------------------------------------------------------
def validate(contract_path: Path = pc.CONTRACT) -> dict[str, Any]:
  contract = pc.load_contract(contract_path)
  request = yaml.safe_load(REQUEST.read_text())
  return validate_docs(contract, request)


def validate_docs(contract: Any, request: Any) -> dict[str, Any]:
  errors: list[str] = []
  for name, doc in (("contract", contract), ("field request", request)):
    if not isinstance(doc, dict):
      errors.append(f"{name}: root must be a mapping, got {type(doc).__name__}")
  if errors:
    return {
      "schema": "cn_package_contract_report/v1",
      "valid": False,
      "errors": errors,
      "anchors_read_back": 0,
    }
  anchors = 0

  def guarded(label: str, fn: Any, *args: Any) -> Any:
    try:
      return fn(*args)
    except (KeyError, TypeError, AttributeError, IndexError, ValueError, pc.PackageError) as exc:
      errors.append(f"{label}: document is malformed ({type(exc).__name__}: {exc})")
      return None

  def sources() -> int:
    local: list[str] = []
    n = check_sources(contract, local)
    errors.extend(local)
    return n

  anchors = guarded("sources", sources) or 0
  guarded("required", check_required, contract, errors)
  guarded("carrier", check_vme_carrier, errors)
  guarded("schema", check_schema_matches, contract, errors)
  guarded("example", check_examples, contract, errors)
  guarded("field request", check_field_request, request, contract, errors)
  return {
    "schema": "cn_package_contract_report/v1",
    "valid": not errors,
    "errors": errors,
    "anchors_read_back": anchors,
    "open": [
      "slot_count",
      "slot_capacity",
      "unregistered plan kernel families",
      "package runtime (C037)",
    ],
  }


def main() -> None:
  import argparse

  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--out", required=True)
  args = parser.parse_args()
  report = validate()
  out = Path(args.out)
  out.mkdir(parents=True, exist_ok=True)
  (out / "package_contract_report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
  print(json.dumps(report, indent=2, sort_keys=True))
  if not report["valid"]:
    raise SystemExit(1)


if __name__ == "__main__":
  main()

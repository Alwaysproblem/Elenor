# Known Oracle Deviations (C021 + C047 / W7-02)

This file records verified semantic differences between pinned upstream ISA simulators
(`riscv-isa-sim@93a10ae6` + CoralNPU patches, `mpact-riscv@e4f1e9c1`) and the sealed
Coral Nexus contracts (`protocol/PROTOCOL_FREEZE.json`).

Invariants enforced by `oracle_main.py` and `checkers/c4_numeric.py`:

- Known deviations NEVER relax comparison tolerances (no ULP window, no `float` cast, no DUT
  output copying, and no manifest flag that relaxes normative grading).
- Where raw Spike/MPACT disagrees with a sealed Coral Nexus contract, the normative source is
  the sealed contract (`w3_numeric_profile_v1.yaml` / `w3_vme_decl_abi_v1.json`). Raw reference
  disagreements are recorded ONLY in a separate diagnostic column (`kd01_raw_ref_bits`) and
  never alter DUT PASS/FAIL verdicts.

| ID      | Surface                                                                         | Upstream Spike / MPACT Behavior                                                                 | Sealed Coral Nexus Normative Rule                                                                                                             | C021 / C047 Handling & Owner                                                                                                                                   |
| ------- | ------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `KD-01` | VME BF16 accumulate-stage ROD overflow (`vtfmm.alt.tvv`, `OVF-ACC-01`)          | Raw Spike `f32_add_odd` and patched MPACT `F32AddOdd` increment `FLT_MAX` to `±Inf` on overflow | Pinned Coral RTL and sealed `w3_numeric_profile_v1.yaml` saturate accumulate-stage ROD overflow to `max-normal` (`0x7f7fffff` / `0xff7fffff`) | **Closed in C047 (`BIT_ORACLE` normative)**: `bitwise_vme_matmul.py` enforces `max-normal` as normative; raw Spike `±Inf` is emitted in diagnostic column only |
| `KD-02` | VME lane mask before special-value classification (`MSK-01`)                    | Raw Spike `vtfmm` has no lane-mask input                                                        | Sealed `w3_numeric_profile_v1.yaml` `MSK-01` masks inactive lanes to `0 x 0` before NaN/Inf classification                                    | **Closed in C047 (`BIT_ORACLE` normative)**: `bitwise_vme_matmul.py` enforces mask-before-classification with >= 3 directed vectors                            |
| `KD-03` | Per-instruction `fflags` / `vxsat` retire delta (`ctx_ctrl.yaml` `flags_delta`) | Spike `STATE.fflags` / `STATE.vxsat` are sticky architectural CSRs accumulated immediately      | Coral Nexus `retire_record.yaml` carries 6-bit per-instruction `flags_delta` (`fflags[4:0] \| (vxsat<<5)`) merged in program order at retire  | `spike_ref_driver.py` isolates per-step sticky deltas and `bitwise_scalar.py` / `bitwise_rvv_fp32.py` independently compute exact bit-level `fflags_delta`     |
| `KD-04` | Nexus-private CSRs `0x7c8..0x7cf` (`csr_name_map.yaml`, `cn_layout.json`)       | Unallocated in upstream Spike -> raises illegal-instruction trap (`mcause = 2`)                 | Sealed `cn_layout.json` allocates `nexus.mctx.*`, `nexus.msnap.*`, `nexus.mregion.*`, `nexus.missue.*` in `0x7c8..0x7cf`                      | Raw Spike probe records `upstream_oracle_kind: NONE`; `nexus_extend.py` + `region_state.py` independently enforce C012/C014/C038 semantics                     |

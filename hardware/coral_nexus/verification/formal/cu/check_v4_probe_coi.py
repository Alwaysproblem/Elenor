"""V4-08b: Elaborated-netlist COI non-interference proof via Verilator 5.052 --json-only.

Verifies on the post-macro, post-generate elaborated Verilator AST of `coral_tile_scalar_top`
(for both `v4_n1` and `v4_n4`) that ZERO probe net (`cncu_*`, `cnpr_*`, probe-block locals, or
`cu_v4_probe_pack` outputs) lies in the transitive fanin of ANY:
  1. functional primary output/inout port of `coral_tile_scalar_top`,
  2. input pin of ANY non-probe submodule instance, or
  3. non-probe net or sequential register inside `coral_tile_scalar_top`.

Also supports `--mutate-fanout` to inject a compilable RTL fanout from a `cncu_v4_*` wire into a
functional output in a temporary copy and prove Verilator elaborates it (exit 0) and COI KILLS it.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

PROBE_NAME_PREFIXES = ("cncu_", "cnpr_")
PROBE_GEN_PREFIXES = (
  "g_v4_probe_",
  "g_cu_probe_",
  "g_v4_w4_",
  "g_v4_prog_",
  "g_v4_w1_",
  "g_v4_w6_",
  "g_v4_mfe_",
  "g_v4_rvv_",
  "g_v4_n1_",
  "g_v4_sb",
  "g_v4_inst_",
  "g_fill_word",
  "g_operand_group",
  "g_pop",
  "g_mac_word",
  "g_drain_word",
  "g_block",
  "g_pe_a",
  "g_pe_b",
  "g_pu_c1",
  "g_pu_cn",
  "g_rvv_probe",
  "g_rvv_rob",
  "g_supply_",
)
PROBE_LEAF_MODULES = frozenset({"cu_v4_probe_pack"})


def _is_probe_var_name(name: str) -> bool:
  base = name.split(".")[-1]
  if base.startswith(PROBE_NAME_PREFIXES):
    return True
  parts = name.replace("__DOT__", ".").split(".")
  for p in parts:
    clean = re.sub(r"__BRA__.*", "", p)
    if clean.startswith(PROBE_NAME_PREFIXES) or clean.startswith(PROBE_GEN_PREFIXES):
      return True
  return False


def _collect_varrefs(node: Any, *, accesses: set[str]) -> set[str]:
  found: set[str] = set()
  stack = [node]
  while stack:
    cur = stack.pop()
    if isinstance(cur, list):
      stack.extend(cur)
    elif isinstance(cur, dict):
      ntype = cur.get("type")
      if ntype == "VARREF":
        if cur.get("access") in accesses and isinstance(cur.get("varp"), str):
          found.add(cur["varp"])
      for k, v in cur.items():
        if k not in ("type", "name", "addr", "loc", "dtypep", "varp", "access"):
          if isinstance(v, (dict, list)):
            stack.append(v)
  return found


PROBE_INCLUDE_FILES: tuple[str, ...] = (
  "c041_probe_inc.svh",
  "rvv_service_probe_inc.svh",
  "cu_probe_inc.svh",
)


def _load_probe_file_ids(meta_path: Path | None) -> set[str]:
  """Stream only the top `"files": { ... }` block of Verilator's `*.tree.meta.json`."""
  if meta_path is None or not meta_path.is_file():
    return set()
  ids: set[str] = set()
  in_files = False
  entry_re = re.compile(r'^\s*"([^"]+)"\s*:\s*\{"filename"\s*:\s*"([^"]+)"')
  with meta_path.open("r", encoding="utf-8") as fp:
    for line in fp:
      if not in_files:
        if '"files"' in line and "{" in line:
          in_files = True
        continue
      stripped = line.strip()
      if stripped.startswith("}"):
        break
      m = entry_re.match(line)
      if m and any(m.group(2).endswith(suf) for suf in PROBE_INCLUDE_FILES):
        ids.add(m.group(1))
  return ids


def analyze_ast_coi(
  ast_path: Path, *, top_module: str = "coral_tile_scalar_top", meta_path: Path | None = None
) -> dict[str, Any]:
  """Analyze a Verilator 5.052 --json-only AST and check zero transitive fanout from all probes."""
  # Verilator JSON ASTs of firtool-emitted Chisel mux chains can exceed Python's default 1000 limit.
  if sys.getrecursionlimit() < 50000:
    sys.setrecursionlimit(50000)
  probe_file_ids = _load_probe_file_ids(meta_path)
  data = json.loads(ast_path.read_bytes().decode("utf-8"))
  modules = data.get("modulesp", [])
  top: dict[str, Any] | None = None
  for mod in modules:
    if mod.get("name") == top_module or mod.get("origName") == top_module:
      top = mod
      break
  if top is None:
    raise RuntimeError(f"top module {top_module!r} not found in {ast_path}")

  vars_by_addr: dict[str, dict[str, Any]] = {}
  primary_outputs: dict[str, str] = {}
  probe_seeds: set[str] = set()
  probe_vars: set[str] = set()
  probe_pack_cells: list[str] = []
  non_probe_cells: list[dict[str, Any]] = []
  edges: dict[str, set[tuple[str, str]]] = defaultdict(set)

  # Pass 1: collect all VAR nodes & CELL nodes inside top module (including nested BEGIN/GEN blocks).
  def walk_defs(node: Any, scope_stack: tuple[str, ...]) -> None:
    if isinstance(node, list):
      for item in node:
        walk_defs(item, scope_stack)
      return
    if not isinstance(node, dict):
      return
    ntype = node.get("type")
    if ntype == "VAR":
      addr = node.get("addr")
      name = str(node.get("name", ""))
      if isinstance(addr, str):
        full_name = ".".join((*scope_stack, name)) if scope_stack else name
        in_probe_scope = any(
          re.sub(r"__BRA__.*", "", s).startswith(PROBE_GEN_PREFIXES) for s in scope_stack
        )
        loc_file_id = str(node.get("loc", "")).split(",", 1)[0]
        in_probe_file = bool(probe_file_ids) and loc_file_id in probe_file_ids
        is_primary_io = bool(node.get("isPrimaryIO"))
        is_probe = (not is_primary_io) and (
          in_probe_file or in_probe_scope or _is_probe_var_name(full_name)
        )
        vars_by_addr[addr] = {
          "addr": addr,
          "name": full_name,
          "short_name": name,
          "is_primary_io": is_primary_io,
          "direction": str(node.get("direction", "")),
          "is_probe": is_probe,
        }
        if node.get("isPrimaryIO") and node.get("direction") in ("OUTPUT", "INOUT"):
          primary_outputs[addr] = full_name
        if is_probe:
          probe_vars.add(addr)
          probe_seeds.add(addr)
      return
    if ntype == "CELL":
      cname = str(node.get("name", ""))
      mname = str(node.get("modName", ""))
      full_cell = ".".join((*scope_stack, cname)) if scope_stack else cname
      if mname in PROBE_LEAF_MODULES:
        probe_pack_cells.append(full_cell)
        for pin in node.get("pinsp", []):
          # Output pins of cu_v4_probe_pack write probe nets (WR/RW).
          for dst in _collect_varrefs(pin.get("exprp", []), accesses={"WR", "RW"}):
            probe_seeds.add(dst)
            probe_vars.add(dst)
      else:
        non_probe_cells.append({"cell": full_cell, "module": mname, "pinsp": node.get("pinsp", [])})
      return
    next_scope = scope_stack
    if ntype in ("BEGIN", "GENFOR", "GENIF") and node.get("name"):
      next_scope = (*scope_stack, str(node["name"]))
    for k, v in node.items():
      if k not in ("type", "name", "addr", "loc", "dtypep", "varp"):
        if isinstance(v, (dict, list)):
          walk_defs(v, next_scope)

  walk_defs(top.get("stmtsp", []), ())

  # Pass 2: build signal dependency graph (assigns + control conditions inside ALWAYS/IF/CASE).
  def walk_flow(node: Any, cond_reads: frozenset[str], ctx_label: str) -> None:
    if isinstance(node, list):
      for item in node:
        walk_flow(item, cond_reads, ctx_label)
      return
    if not isinstance(node, dict):
      return
    ntype = node.get("type")
    if ntype in ("ASSIGNW", "ASSIGN", "ASSIGNDLY", "ASSIGNPRE", "ASSIGNPOST"):
      lhs_w = _collect_varrefs(node.get("lhsp", []), accesses={"WR", "RW"})
      lhs_r = _collect_varrefs(node.get("lhsp", []), accesses={"RD", "RW"})
      rhs_r = _collect_varrefs(node.get("rhsp", []), accesses={"RD", "RW"}) | lhs_r | cond_reads
      loc = str(node.get("loc", ctx_label))
      for src in rhs_r:
        for dst in lhs_w:
          if src != dst:
            edges[src].add((dst, f"{ntype}@{loc}"))
      return
    if ntype == "VAR":
      if node.get("initp") and node.get("addr"):
        dst = str(node["addr"])
        init_r = _collect_varrefs(node["initp"], accesses={"RD", "RW"}) | cond_reads
        loc = str(node.get("loc", ctx_label))
        for src in init_r:
          if src != dst:
            edges[src].add((dst, f"VAR_INIT@{loc}"))
      return
    if ntype in ("CELL", "VARREF", "CONST") or (isinstance(ntype, str) and ntype.startswith("DTYPE")):
      return
    if ntype in ("IF", "GENIF"):
      extra = _collect_varrefs(node.get("condp", []), accesses={"RD", "RW"})
      new_cond = cond_reads | extra
      walk_flow(node.get("thensp", []), new_cond, ctx_label)
      walk_flow(node.get("elsesp", []), new_cond, ctx_label)
      return
    if ntype == "CASE":
      extra = _collect_varrefs(node.get("exprp", []), accesses={"RD", "RW"})
      new_cond = cond_reads | extra
      walk_flow(node.get("itemsp", []), new_cond, ctx_label)
      return
    if ntype == "CASEITEM":
      extra = _collect_varrefs(node.get("condsp", []), accesses={"RD", "RW"})
      walk_flow(node.get("stmtsp", []), cond_reads | extra, ctx_label)
      return
    if ntype == "ALWAYS":
      kw = str(node.get("keyword", "always"))
      walk_flow(node.get("stmtsp", []), cond_reads, kw)
      return
    extra = _collect_varrefs(node.get("condp", []), accesses={"RD", "RW"}) | _collect_varrefs(
      node.get("exprp", []), accesses={"RD", "RW"}
    )
    next_cond = cond_reads | extra
    for k, v in node.items():
      if k not in ("type", "name", "addr", "loc", "dtypep", "varp", "condp", "exprp"):
        if isinstance(v, (dict, list)):
          walk_flow(v, next_cond, ctx_label)

  walk_flow(top.get("stmtsp", []), frozenset(), "top")

  # Pass 3: BFS from all probe seeds to find EVERY reachable variable & shortest path.
  visited: dict[str, tuple[str | None, str]] = {}
  q: deque[str] = deque()
  for seed in sorted(probe_seeds):
    if seed in vars_by_addr:
      visited[seed] = (None, "PROBE_SEED")
      q.append(seed)

  while q:
    u = q.popleft()
    for v, why in edges.get(u, ()):
      if v not in visited:
        visited[v] = (u, why)
        q.append(v)

  def reconstruct_path(target: str) -> list[str]:
    chain: list[str] = []
    cur: str | None = target
    while cur is not None:
      vinfo = vars_by_addr.get(cur, {"name": cur})
      prev, why = visited[cur]
      chain.append(f"{vinfo['name']} ({why})")
      cur = prev
    chain.reverse()
    return chain

  violations: list[dict[str, Any]] = []

  # Check 1: Primary output/inout leak.
  for out_addr, out_name in sorted(primary_outputs.items(), key=lambda kv: kv[1]):
    if out_addr in visited:
      violations.append(
        {"kind": "PRIMARY_OUTPUT_LEAK", "target": out_name, "path": reconstruct_path(out_addr)}
      )

  # Check 2: Non-probe submodule input pin leak.
  for cell in non_probe_cells:
    for pin in cell["pinsp"]:
      pname = str(pin.get("name", ""))
      rd_vars = _collect_varrefs(pin.get("exprp", []), accesses={"RD", "RW"})
      for src in sorted(rd_vars):
        if src in visited:
          violations.append(
            {
              "kind": "SUBMODULE_INPUT_LEAK",
              "target": f"{cell['cell']}.{pname} ({cell['module']})",
              "path": reconstruct_path(src),
            }
          )

  # Check 3: Non-probe internal net/register leak.
  for addr, info in sorted(vars_by_addr.items(), key=lambda kv: kv[1]["name"]):
    if addr in visited and not info["is_probe"] and addr not in primary_outputs:
      violations.append(
        {"kind": "FUNCTIONAL_NET_LEAK", "target": info["name"], "path": reconstruct_path(addr)}
      )

  v4_probe_seeds = [
    vars_by_addr[a]["name"]
    for a in probe_seeds
    if a in vars_by_addr and "cncu_v4_" in vars_by_addr[a]["name"]
  ]
  passed = (len(violations) == 0) and (len(probe_pack_cells) > 0) and (len(v4_probe_seeds) > 0)
  return {
    "classification": "VERIFIED_ELABORATED_COI" if passed else "COI_VIOLATION",
    "pass": passed,
    "top_module": top_module,
    "ast_sha256": hashlib.sha256(ast_path.read_bytes()).hexdigest(),
    "total_vars": len(vars_by_addr),
    "primary_output_count": len(primary_outputs),
    "non_probe_submodule_count": len(non_probe_cells),
    "probe_seed_count": len(visited),
    "v4_probe_wire_count": len(v4_probe_seeds),
    "probe_pack_instance_count": len(probe_pack_cells),
    "violation_count": len(violations),
    "violations": violations[:20],
  }


def _parse_bazel_sv_closure(build_bazel: Path, *, instances: int) -> list[str]:
  """Parse the exact SystemVerilog file closure from materialized nexus/BUILD.bazel."""
  tree = ast.parse(build_bazel.read_text(encoding="utf-8"))
  lists: dict[str, list[str]] = {}
  rule_srcs: dict[str, list[str]] = {}
  for node in tree.body:
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
      name = node.targets[0].id
      if isinstance(node.value, ast.List):
        vals = [
          e.value for e in node.value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)
        ]
        lists[name] = vals
    elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
      call = node.value
      if isinstance(call.func, ast.Name) and call.func.id == "verilog_library":
        rname = ""
        rsrcs: list[str] = []
        for kw in call.keywords:
          if kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            rname = kw.value.value
          elif kw.arg == "srcs" and isinstance(kw.value, ast.List):
            rsrcs = [
              e.value
              for e in kw.value.elts
              if isinstance(e, ast.Constant) and isinstance(e.value, str) and not e.value.startswith(":")
            ]
        if rname:
          rule_srcs[rname] = rsrcs

  ordered: list[str] = []
  for key in (
    "_NEXUS_RTL_PKGS",
    "_NEXUS_RTL_MODULES",
    "_NEXUS_VME_RTL_MODULES",
    "_NEXUS_CU_EXEC_RTL_MODULES",
  ):
    if key not in lists:
      raise RuntimeError(f"missing {key} in {build_bazel}")
    ordered.extend(f"nexus/{p}" for p in lists[key])
  for rkey in ("nexus_cu_v4_exec_rtl", "nexus_cu_am_rtl"):
    if rkey not in rule_srcs:
      raise RuntimeError(f"missing {rkey} in {build_bazel}")
    ordered.extend(f"nexus/{p}" for p in rule_srcs[rkey])
  if instances > 1:
    if "nexus_cu_multi_routes" not in rule_srcs:
      raise RuntimeError(f"missing nexus_cu_multi_routes in {build_bazel}")
    ordered.extend(f"nexus/{p}" for p in rule_srcs["nexus_cu_multi_routes"])
  return ordered


def _find_verilator_and_filelist(work_dir: Path, instances: int) -> tuple[Path, list[str], list[str]]:
  """Discover pinned Verilator 5.052 binary and exact v4_n{1,4} source/flag closure in work_dir."""
  vbins = sorted(
    work_dir.glob("bazel-root/*/execroot/_main/bazel-out/*/bin/external/*verilator*/verilator_bin")
  )
  if not vbins:
    raise FileNotFoundError(f"verilator_bin not found under {work_dir}/bazel-root")
  vbin = vbins[0]
  execroot = vbin.parents[5]

  bin_cands = sorted((execroot / "bazel-out").glob("k8-*/bin"))
  if not bin_cands:
    raise FileNotFoundError(f"no bazel-out/k8-*/bin found under {execroot}")
  bazel_bin = bin_cands[0]
  bin_rel = bazel_bin.relative_to(execroot).as_posix()

  flags = [
    "--no-std",
    "--no-std-waiver",
    "--assert",
    "-Wno-fatal",
    "-Inexus/protocol",
    "-Inexus/top",
    "-Inexus/scalar",
    "-Ihdl/verilog/rvv/inc",
    "+define+NEXUS_CORE_C2",
    "+define+CN_VME_NATIVE",
    "+define+CN_CU_EXEC_N1",
    "+define+CN_CU_R5_EXEC",
    "+define+CN_CU_V4_EXEC",
    "+define+VLEN_128",
    "+define+TB_SUPPORT",
    "+define+ZVE32F_ON",
    "+define+ZVFBFWMA_ON",
    "+define+ZVT_ON",
    "+define+ZVTBF16FMM_ON",
    "+define+DISPATCH3",
    "+define+CN_CONTEXT_COUNT=2",
    "-GCONTEXT_COUNT=2",
    "--top-module",
    "coral_tile_scalar_top",
  ]
  if instances > 1:
    flags.extend(["+define+CN_CU_MULTI", f"+define+CN_CU_INSTANCES={instances}"])

  sv_files = _parse_bazel_sv_closure(work_dir / "coralnpu/nexus/BUILD.bazel", instances=instances)
  if instances == 1:
    sv_files.append(f"{bin_rel}/nexus/core_store_tap_cu_exec_n1/NexusScalarCoreC2.sv")
    sv_files.append(f"{bin_rel}/nexus/generated/nexus_core_wrap_cu_exec_n1.sv")
  else:
    sv_files.append(f"{bin_rel}/nexus/core_store_tap_cu_exec_multi/NexusScalarCoreC2.sv")
    sv_files.append(f"{bin_rel}/nexus/generated/multi/nexus_core_wrap_cu_exec_n1.sv")
  sv_files.append("nexus/top/coral_tile_scalar_top.sv")
  return vbin, flags, sv_files


def run_container_coi(
  work_dir: Path,
  *,
  instances: int,
  out_dir: Path,
  mutate_fanout: bool = False,
  image: str = "coral-nexus-builder:c002",
) -> dict[str, Any]:
  work_dir = work_dir.resolve()
  out_dir = out_dir.resolve()
  out_dir.mkdir(parents=True, exist_ok=True)
  vbin, flags, sv_files = _find_verilator_and_filelist(work_dir, instances)
  execroot = vbin.parents[5]

  ast_host = out_dir / f"v4_n{instances}{'_mutant' if mutate_fanout else ''}_ast.json"
  ast_cont = f"/out/{ast_host.name}"
  vbin_rel = vbin.relative_to(work_dir)
  execroot_rel = execroot.relative_to(work_dir)

  extra_mount: list[str] = []
  sv_args = list(sv_files)
  tmp_mut_dir: Path | None = None
  try:
    if mutate_fanout:
      tmp_mut_dir = Path(tempfile.mkdtemp(prefix="v4_coi_mut_", dir=out_dir))
      orig_top = work_dir / "coralnpu/nexus/top/coral_tile_scalar_top.sv"
      mut_top = tmp_mut_dir / "coral_tile_scalar_top.sv"
      txt = orig_top.read_text(encoding="utf-8")
      # Inject a compilable fanout from cncu_v4_sreq_fire[0] into primary output `fatal_code`
      # without creating any new implicit/dangling wires (total_vars stays unchanged).
      anchor = "  assign fatal_code = fatal_q;"
      if anchor not in txt:
        raise RuntimeError(f"COI mutant anchor {anchor!r} not found in {orig_top}")
      txt = txt.replace(anchor, "  assign fatal_code = fatal_q ^ {31'd0, cncu_v4_sreq_fire[0]};", 1)
      mut_top.write_text(txt, encoding="utf-8")
      extra_mount = ["-v", f"{tmp_mut_dir}:/mut:ro"]
      sv_args = [
        "/mut/coral_tile_scalar_top.sv" if f.endswith("coral_tile_scalar_top.sv") else f for f in sv_args
      ]

    cmd = [
      "docker",
      "run",
      "--rm",
      "--network=none",
      "-v",
      f"{work_dir}:/work:ro",
      "-v",
      f"{out_dir}:/out",
      *extra_mount,
      "-w",
      f"/work/{execroot_rel}",
      image,
      f"/work/{vbin_rel}",
      "--Mdir",
      f"/out/obj_n{instances}{'_mut' if mutate_fanout else ''}",
      "--json-only",
      "--json-only-output",
      ast_cont,
      *flags,
      *sv_args,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
      raise RuntimeError(
        f"Verilator --json-only failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}"
      )
    mdir_host = out_dir / f"obj_n{instances}{'_mut' if mutate_fanout else ''}"
    meta_host = mdir_host / "Vcoral_tile_scalar_top.tree.meta.json"
    report = analyze_ast_coi(ast_host, meta_path=meta_host)
    report["instances"] = instances
    report["mutate_fanout"] = mutate_fanout
    report["verilator_elaborated"] = True
    src_bind: dict[str, Any] = {}
    mat_p = work_dir / "materialize_manifest.json"
    if mat_p.is_file():
      mat_bytes = mat_p.read_bytes()
      src_bind["materialize_manifest_sha256"] = hashlib.sha256(mat_bytes).hexdigest()
      try:
        mat_obj = json.loads(mat_bytes.decode("utf-8"))
        if isinstance(mat_obj, dict) and isinstance(mat_obj.get("work_tree_digest"), str):
          src_bind["work_tree_digest"] = mat_obj["work_tree_digest"]
      except ValueError:
        pass
    for key_name, rel_p in (
      ("cu_probe_inc_sha256", "coralnpu/nexus/top/cu_probe_inc.svh"),
      ("coral_tile_scalar_top_sha256", "coralnpu/nexus/top/coral_tile_scalar_top.sv"),
    ):
      fp = work_dir / rel_p
      if fp.is_file():
        src_bind[key_name] = hashlib.sha256(fp.read_bytes()).hexdigest()
    if src_bind:
      report["source_binding"] = src_bind
    (out_dir / f"v4_n{instances}{'_mutant' if mutate_fanout else ''}_coi_report.json").write_text(
      json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return report
  finally:
    if tmp_mut_dir is not None and tmp_mut_dir.exists():
      shutil.rmtree(tmp_mut_dir, ignore_errors=True)


def main() -> int:
  p = argparse.ArgumentParser(description=__doc__)
  p.add_argument("--work-dir", type=Path, help="Materialized cn build work/ directory")
  p.add_argument("--instances", type=int, choices=(1, 2, 3, 4), default=4)
  p.add_argument("--out", type=Path, required=True)
  p.add_argument("--ast-json", type=Path, help="Analyze an already-dumped Verilator AST JSON")
  p.add_argument("--meta-json", type=Path, help="Optional Verilator *.tree.meta.json for probe file IDs")
  p.add_argument(
    "--mutate-fanout", action="store_true", help="Inject compilable probe->functional fanout mutant"
  )
  args = p.parse_args()

  if args.ast_json is not None:
    rep = analyze_ast_coi(args.ast_json, meta_path=args.meta_json)
  else:
    if args.work_dir is None:
      raise SystemExit("--work-dir or --ast-json is required")
    rep = run_container_coi(
      args.work_dir, instances=args.instances, out_dir=args.out, mutate_fanout=args.mutate_fanout
    )
  print(json.dumps(rep, indent=2, sort_keys=True))
  return 0 if rep["pass"] else 1


if __name__ == "__main__":
  sys.exit(main())

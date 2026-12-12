#!/usr/bin/env python3
"""gen_core_wrap.py - C040e emitted-Core uniform wrapper generator.

Flavors: `scalar` (legacy buses tied off), `vme` (vector/tile DBus on the
boundary) and `cu_exec_n1` (c2 only: the `vme` boundary plus the CU early
in-flight obligation groups, renamed to the agreed cu_early_<field>_flat
buses; wrapper module `nexus_core_wrap_cu_exec_n1`).

Parses the post-store-tap Verilog module header of NexusScalarCoreC1/C2
(Chisel flattening already turned every vector element into a literal
port name) and writes a wrapper module that:

  * instantiates the emitted Core,
  * re-groups the per-Context literal element ports into packed flat
    buses (`<group>_flat`), element `i` occupying bits
    `[i*width +: width]`, element 0 at the low end,
  * keeps scalar ports under their emitted names,
  * ties off the ports the C040e Tile never uses upstream (DM debug,
    legacy CSR scan, rf debug observability) while still exporting the
    W2 patch's launchA0/fetchKey/retire{Owner,Debug,Delta} streams.

Use the production output of //nexus:nexus_scalar_core_{c1,c2}_store_tap.
The raw Chisel emission does not have the io_sc_* ports that gen_core_store_tap.py
adds before Verilation; giving it to --core-sv silently omits those wrapper ports.

From hardware/coral_nexus, set C1_BIN and C2_BIN to the absolute bazel-bin
directories of the respective non-mutant builds. Regenerate both wrappers in
a temporary directory and compare them byte-for-byte without overwriting either:

  (
    set -eu
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    check_wrap() {
      python3 rtl/top/gen_core_wrap.py --variant "$1" --core-sv "$2" --out "$tmp/$1.sv"
      cmp "$tmp/$1.sv" "rtl/top/generated/nexus_core_wrap_$1.sv"
    }
    check_wrap c1 "$C1_BIN/nexus/core_store_tap_c1/NexusScalarCoreC1.sv"
    check_wrap c2 "$C2_BIN/nexus/core_store_tap_c2/NexusScalarCoreC2.sv"
  )

The generated wrapper is a pure structural pass-through: no logic, no
state, no behaviour of its own.
"""
import argparse
import re
import sys
from collections import OrderedDict

# Port groups the wrapper ties off internally (never used upstream):
# they do not appear on the wrapper boundary at all.
TIE_OFF_INPUTS = {
    # legacy scan/CsrInOut values - unused by the Tile integration
    *(f"io_csr_in_value_{i}" for i in range(32)),
    "io_csr_in_valid",
    # DM debug request channel - no debug module upstream
    "io_dm_csr_bits_addr", "io_dm_csr_bits_index", "io_dm_csr_bits_op",
    "io_dm_csr_bits_rs1", "io_dm_csr_valid", "io_dm_csr_rs1",
    "io_dm_float_rs_addr", "io_dm_float_rs_data_exponent",
    "io_dm_float_rs_data_mantissa", "io_dm_float_rs_data_sign",
    "io_dm_float_rs_valid",
    "io_dm_scalar_rd_bits_addr", "io_dm_scalar_rd_bits_data",
    "io_dm_scalar_rd_valid", "io_dm_scalar_rs_idx",
    "io_dm_scalar_rs_valid",
    "io_debug_req", "io_dm_debug_req", "io_dm_resume_req",
    "io_dm_float_rd_valid", "io_dm_float_rd_addr",
    "io_dm_float_rd_data_exponent", "io_dm_float_rd_data_mantissa",
    "io_dm_float_rd_data_sign",
    # interrupt lines: the Tile has no interrupt controller upstream
    "io_irq", "io_timer_irq", "io_software_irq",
    # inert legacy buses in the external-LSU variant (LSU ties its own
    # side off; only the input halves need values)
    "io_dbus_ready", "io_ebus_dbus_ready", "io_ebus_fault_valid",
    "io_ebus_fault_bits_write", "io_ebus_fault_bits_addr",
    "io_ebus_fault_bits_epc",
    *(f"io_dbus_rdata_{i}" for i in range(8)),
    "io_dbus_rdata",
    *(f"io_ebus_dbus_rdata_{i}" for i in range(8)),
    "io_ebus_dbus_rdata",
    # rf debug observability - unused at the Tile boundary
    "io_ctx_rfDebugAddr_0", "io_ctx_rfDebugAddr_1", "io_ctx_rfObserve",
}
DROP_OUTPUTS = {
    *(f"io_csr_out_value_{i}" for i in range(32)),
    "io_csr_in_ready",
    "io_dm_csr_rdata", "io_dm_csr_rd_valid", "io_dm_csr_rd_bits",
    "io_dm_scalar_rs_data", "io_dm_scalar_rd_ready", "io_dm_float_rd_ready",
    "io_dm_float_rs_data_mantissa", "io_dm_float_rs_data_exponent",
    "io_dm_float_rs_data_sign", "io_dm_debug_mode",
    # inert legacy buses in the external-LSU variant
    "io_dbus_valid", "io_dbus_write", "io_dbus_pc", "io_dbus_addr",
    "io_dbus_adrx", "io_dbus_size", "io_dbus_wmask",
    *(f"io_dbus_wdata_{i}" for i in range(8)),
    "io_dbus_wdata",
    "io_ebus_dbus_valid", "io_ebus_dbus_write", "io_ebus_dbus_pc",
    "io_ebus_dbus_addr", "io_ebus_dbus_adrx", "io_ebus_dbus_size",
    "io_ebus_dbus_wmask", "io_ebus_internal",
    *(f"io_ebus_dbus_wdata_{i}" for i in range(8)),
    "io_ebus_dbus_wdata",
    # rf debug observability outputs
    *(f"io_ctx_perCtxRfData_{i}" for i in range(4)),
}
DROP_OUTPUT_PREFIXES = ("io_debug_",)

# Array-element port pattern emitted by Chisel: trailing _<int> or
# _<int>_<int> after a shared group prefix.  Nested retire exports use
# two levels (context x lane / context x inst).
# Chisel flattens Vecs by inserting the decimal indices into the name right
# after the bundle prefix, e.g. io_ctx_entryStart_0_valid,
# io_scalarMemory_req_0_bits_owner_ctx_slot, io_retireOwner_1_7_bits_subop_id.
# The group key is (bundle prefix + leaf) so distinct leaf fields of the same
# element form independent flat buses.
ELEM_RE = re.compile(r"^(?P<group>.+?)_(?P<idx>\d+(?:_\d+)?)(?P<leaf>_.+)?$")
INDEXISH_RE = re.compile(r"^\d+(?:_\d+)?$")


def parse_ports(sv_text, module_name):
    i = sv_text.index("module " + module_name)
    j = sv_text.index(");", i)
    hdr = sv_text[i:j]
    ports = OrderedDict()  # name -> (dir, width or None)
    direction = None
    width = None
    for raw in hdr.splitlines():
        line = raw.strip().rstrip(",")
        if not line or line.startswith("//") or line.startswith("module"):
            m = re.match(r"module\s+\w+\s*\($", line)
            continue
        m = re.match(
            r"^(input|output)\s+(?:wire\s+|reg\s+|logic\s+)?(\[[^\]]+\])?\s*([A-Za-z0-9_]+)$", line
        )
        if m:
            direction, width = m.group(1), m.group(2)
            ports[m.group(3)] = (direction, width)
            continue
        # continuation line: bare signal of the most recent direction,
        # either scalar or with its own width annotation.
        m = re.match(r"^(\[[^\]]+\])?\s*([A-Za-z0-9_]+)$", line)
        if m and direction:
            w = m.group(1) or width
            ports[m.group(2)] = (direction, w)
            continue
    return ports


def width_of(w):
    """width annotation string '[msb:0]' -> int bit width, None -> 1."""
    if w is None:
        return 1
    m = re.match(r"\[(\d+)\s*:\s*0\]", w.replace(" ", ""))
    if not m:
        raise ValueError(f"unsupported width annotation {w!r}")
    return int(m.group(1)) + 1


def collect_groups(ports):
    """Split ports into scalars and element groups.

    An element port has at least one decimal index segment immediately after
    the bundle prefix.  The group key is the (prefix, leaf) pair; within a
    group the index tuples identify (context[, inner]) elements.
    Returns (scalars, groups) where groups maps (prefix, leaf) ->
    OrderedDict idx-tuple -> (name, dir, widthint).
    """
    scalars = OrderedDict()
    groups = OrderedDict()
    for name, (d, w) in ports.items():
        m = ELEM_RE.match(name)
        if m and m.group("idx") is not None and INDEXISH_RE.match(m.group("idx")):
            # require the character after the indices to be either end or '_',
            # and confirm at least one sibling shares the same prefix+leaf
            leaf = m.group("leaf") or ""
            key = (m.group("group"), leaf)
            idx = tuple(int(x) for x in m.group("idx").split("_"))
            g = groups.setdefault(key, OrderedDict())
            g[idx] = (name, d, width_of(w))
        else:
            scalars[name] = (d, width_of(w))
    # a (prefix, leaf) group with a single element numbered only 0 may actually
    # be a scalar-ish name in some variants; keep it grouped anyway so the
    # wrapper boundary is positional and uniform.
    return scalars, groups


def emit_wrapper(module_name, core_name, ports, out, flavor="scalar"):
    scalars, groups = collect_groups(ports)

    # The native VME and CU exec N1 flavors carry the vector/tile DBus to the bridge;
    # the scalar flavor keeps the legacy buses tied off exactly as before.
    _DBUS_TIE_INPUTS = {"io_dbus_ready", "io_dbus_rdata", "io_ebus_dbus_ready", "io_ebus_dbus_rdata"}
    _DBUS_DROP_OUTPUTS = {
        "io_dbus_valid", "io_dbus_write", "io_dbus_pc", "io_dbus_addr", "io_dbus_adrx",
        "io_dbus_size", "io_dbus_wdata", "io_dbus_wmask",
        "io_ebus_dbus_valid", "io_ebus_dbus_write", "io_ebus_dbus_pc",
        "io_ebus_dbus_addr", "io_ebus_dbus_adrx", "io_ebus_dbus_size",
        "io_ebus_dbus_wdata", "io_ebus_dbus_wmask", "io_ebus_internal",
    }
    keep_dbus = flavor in ("vme", "cu_exec_n1")
    tie_inputs = TIE_OFF_INPUTS - (_DBUS_TIE_INPUTS if keep_dbus else set())
    drop_outputs = DROP_OUTPUTS - (_DBUS_DROP_OUTPUTS if keep_dbus else set())

    def dropped(name, d):
        if d == "input":
            return name in tie_inputs
        return name in drop_outputs or name.startswith(DROP_OUTPUT_PREFIXES)

    # Boundary: scalars (minus tie/drop) + per-field flat buses.
    boundary = []
    for name, (d, bits) in scalars.items():
        if dropped(name, d):
            continue
        boundary.append((d, bits, name, name))

    flat_groups = OrderedDict()
    for (prefix, leaf), elems in groups.items():
        dirs = {v[1] for v in elems.values()}
        bits = {v[2] for v in elems.values()}
        assert len(dirs) == 1, f"group {prefix}{leaf} mixes directions"
        assert len(bits) == 1, f"group {prefix}{leaf} mixes widths {bits}"
        d = dirs.pop()
        width = bits.pop()
        names = [v[0] for v in elems.values()]
        if all(dropped(n, d) for n in names):
            continue
        nctx = max(k[0] for k in elems) + 1
        ninner = max((k[1] for k in elems if len(k) > 1), default=-1) + 1
        bus = (prefix + leaf + "_flat").replace("__", "_")
        # CU exec N1 boundary naming agreed with the tile top: the early in-flight
        # obligation groups appear as cu_early_<field>_flat (idx = 2*ctx + write),
        # not under the Chisel io_ prefix.
        if flavor == "cu_exec_n1" and bus.startswith("io_cuEarly_"):
            bus = "cu_early_" + bus[len("io_cuEarly_"):]
        total = width * nctx * (ninner or 1)
        flat_groups[(prefix, leaf)] = (d, width, nctx, elems, bus, ninner)
        boundary.append((d, total, bus, prefix))

    # Native VME compatibility aliases: the production top also names the owner
    # fields OwnerCtx/Gen/OpSeq/Subop and consumes the per-element owner pins.
    owner_alias_specs = []
    owner_alias_assigns = []
    if keep_dbus:
        suffix = {"ctx_slot": "Ctx", "ctx_generation": "Gen",
                  "owner_op_seq": "OpSeq", "subop_id": "Subop"}
        for (prefix, leaf), (dd, width, nctx, elems, bus, ninner) in flat_groups.items():
            if dd != "output" or prefix not in (
                "io_ctx_cnFlagsOwner", "io_ctx_cnZvtFlagsOwner", "io_ctx_declOwner"):
                continue
            leafname = leaf.lstrip("_")
            if leafname not in suffix:
                continue
            alias = prefix + suffix[leafname] + "_flat"
            owner_alias_specs.append(("output", width * nctx, alias))
            owner_alias_assigns.append(f"    assign {alias} = {bus};")
            for idx, (name, _, bits) in elems.items():
                owner_alias_specs.append(("output", bits, name))
                pos = idx[0] * (ninner or 1) + (idx[1] if len(idx) > 1 else 0)
                if bits == 1:
                    owner_alias_assigns.append(f"    assign {name} = {bus}[{pos}];")
                else:
                    owner_alias_assigns.append(f"    assign {name} = {bus}[{pos*bits} +: {bits}];")

    lines = []
    a = lines.append
    a(f"// {module_name}.sv - GENERATED by rtl/top/gen_core_wrap.py; do not edit.")
    a(f"// Uniform structural wrapper around the emitted {core_name}.  Pure")
    a("// pass-through re-grouping of Chisel-flattened element ports into packed")
    a("// flat buses; no logic and no state of its own.  For a port group")
    a("// `<prefix>_<c><leaf>` the bit slice of context c lives at")
    a("// `<prefix><leaf>_flat[c*width +: width]`, context 0 at the low end.")
    a("`timescale 1ns/1ps")
    boundary.extend((d, bits, name, name) for d, bits, name in owner_alias_specs)
    a(f"module {module_name} (")
    decls = []
    for d, bits, pname, _src in boundary:
        # flat buses are always packed vectors, even when degenerate
        # (single context / single lane): bit-selects must stay legal.
        if pname.endswith("_flat"):
            wtxt = f"[{bits-1}:0] "
        else:
            wtxt = "" if bits == 1 else f"[{bits-1}:0] "
        decls.append(f"    {d} {wtxt}{pname}")
    a(",\n".join(decls))
    a(");")
    a("")

    a("    // element wires")
    # NOTE: every parsed core port gets its own element wire, including the
    # element members of fully dropped groups (tied-off inputs and dropped
    # outputs).  The core instance below connects ALL of the core's ports to
    # these wires, so an omitted declaration would silently become an
    # implicit 1-bit net and, for an input, a floating core input.  This is
    # exactly the defect this generation order prevents: declaration is by
    # the authoritative parse, never by the boundary projection.
    wire_decls = []
    for name, (_direction, bits) in scalars.items():
        wire_decls.append(f"    logic w_{name};" if bits == 1 else f"    logic [{bits-1}:0] w_{name};")
    for elems in groups.values():
        for name, _direction, bits in elems.values():
            wire_decls.append(f"    logic w_{name};" if bits == 1 else f"    logic [{bits-1}:0] w_{name};")
    a("\n".join(wire_decls))
    a("")

    a("    // input fan-in: boundary -> element wires")
    # Same coverage rule: an input element of a fully dropped group is still
    # a real core input and must receive its tie-off constant here.  Only
    # inputs listed in TIE_OFF_INPUTS may ever be tied; anything else must
    # reach a boundary bus, so a missing mapping is a generation error,
    # never a silent float.
    assigns = []
    for name, (d, bits) in scalars.items():
        if d != "input":
            continue
        if name in tie_inputs:
            assigns.append(
                f"    assign w_{name} = {bits}'d0;" if bits > 1 else f"    assign w_{name} = 1'b0;"
            )
        else:
            assigns.append(f"    assign w_{name} = {name};")
    for key, elems in groups.items():
        for idx, (name, dd, bits) in elems.items():
            if dd != "input":
                continue
            if name in tie_inputs:
                assigns.append(
                    f"    assign w_{name} = {bits}'d0;" if bits > 1 else f"    assign w_{name} = 1'b0;"
                )
                continue
            assert key in flat_groups, \
                f"input element {name} is neither tied off nor on the boundary"
            _d, width, nctx, _elems, bus, ninner = flat_groups[key]
            pos = idx[0] * (ninner or 1) + (idx[1] if len(idx) > 1 else 0)
            if bits == 1:
                assigns.append(f"    assign w_{name} = {bus}[{pos}];")
            else:
                assigns.append(f"    assign w_{name} = {bus}[{pos*bits} +: {bits}];")
    a("\n".join(assigns))
    a("")
    a("    // output fan-out: element wires -> boundary")
    outs = []
    for name, (d, _bits) in scalars.items():
        if d != "output":
            continue
        if dropped(name, d):
            continue
        outs.append(f"    assign {name} = w_{name};")
    for d, _width, _nctx, elems, bus, ninner in flat_groups.values():
        if d != "output":
            continue
        for idx, (name, _direction, bits) in elems.items():
            if dropped(name, d):
                continue
            pos = idx[0] * (ninner or 1) + (idx[1] if len(idx) > 1 else 0)
            if bits == 1:
                outs.append(f"    assign {bus}[{pos}] = w_{name};")
            else:
                outs.append(f"    assign {bus}[{pos*bits} +: {bits}] = w_{name};")
    a("\n".join(outs + owner_alias_assigns))
    a("")

    a(f"    {core_name} u_core (")
    conns = [f"        .{name}(w_{name})" for name in ports]
    a(",\n".join(conns))
    a("    );")
    a("endmodule")
    a("")
    out.write("\n".join(lines))
    return len(boundary), sum(len(v[3]) for v in flat_groups.values())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--core-sv", required=True)
    ap.add_argument("--core-module", default=None)
    ap.add_argument("--variant", required=True, choices=["c1", "c2"])
    ap.add_argument("--flavor", choices=["scalar", "vme", "cu_exec_n1"], default="scalar")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    if args.flavor == "cu_exec_n1" and args.variant != "c2":
        print("error: --flavor cu_exec_n1 requires --variant c2", file=sys.stderr)
        return 1
    text = open(args.core_sv).read()
    core_mod = args.core_module or ("NexusScalarCoreC1" if args.variant == "c1" else "NexusScalarCoreC2")
    ports = parse_ports(text, core_mod)
    if not ports:
        print(f"error: no ports parsed from {args.core_sv} module {core_mod}", file=sys.stderr)
        return 1
    if args.flavor == "cu_exec_n1":
        wrap_mod = "nexus_core_wrap_cu_exec_n1"
    else:
        wrap_mod = f"nexus_core_wrap_{args.variant}" + ("_vme" if args.flavor == "vme" else "")
    with open(args.out, "w") as f:
        nb, _ = emit_wrapper(wrap_mod, core_mod, ports, f, flavor=args.flavor)
    print(f"written {args.out}: {len(ports)} core ports -> {nb} wrapper boundary ports")
    return 0


if __name__ == "__main__":
    sys.exit(main())

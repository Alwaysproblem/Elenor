#!/usr/bin/env python3
"""gen_core_store_tap.py - C041 verification-only storeComplete tap adapter.

Cuts the single LSU -> retirement partition bank `storeComplete` connection of
an emitted Core (the `nexusLsu` -> `retirement_buffer` wires inside `SCore`)
and brings both ends to the Core boundary as uniform named ports, so the Tile
top can carry the REAL pulse through its VERILATOR-only store-completion
latency and observe both real transfers (source: the LSU's pulse; delivered:
what the retirement bank consumes). Purely structural: no logic is added and
every field is the emission's own wire.

  python3 rtl/top/gen_core_store_tap.py --module NexusScalarCoreC2 \
      <emitted NexusScalarCoreC2.sv> <out NexusScalarCoreC2.sv>

Applied as a Bazel genrule (env/overlay/coralnpu/nexus/BUILD.bazel) to the
emitted Verilog right before Verilation. The emitted Core itself is untouched,
so no non-verification flow ever sees the adapter.

Ports added to `SCore` and to the Core module (same names at both levels):
  io_sc_src_valid, io_sc_src_ctx_slot, io_sc_src_ctx_generation,
  io_sc_src_owner_op_seq, io_sc_src_carried                 (outputs)
  io_sc_sink_valid, io_sc_sink_ctx_slot, io_sc_sink_ctx_generation,
  io_sc_sink_owner_op_seq                                   (inputs)

`io_sc_src_carried` is a build fact, one bit per tag field (bit 0 ctx_slot,
bit 1 ctx_generation, bit 2 owner_op_seq): 1 when the emission's wire carries
the field, 0 when the optimizer removed it because nothing consumed it or it
is constant (the single-Context C1 emission has no ctx_slot wire; the 0202
verification mutant consumes no owner_op_seq). An absent field is tied to zero
and its sink twin left unconnected inside, so the port list never depends on
the emission and one wrapper serves every variant and mutant.

The LSU instance's own `io_storeComplete_*` ports are the authority on what an
emission carries. Every anchor must match exactly once; any drift of the
emission fails the build loudly instead of producing a silently uncut core.
"""
import argparse
import re
import sys

# tap suffix -> (wire infix, declared width text; None = 1 bit); `valid` is mandatory
SC_FIELDS = [
    ("valid", "valid", None),
    ("ctx_slot", "bits_ctx_slot", None),
    ("ctx_generation", "bits_ctx_generation", "[15:0]"),
    ("owner_op_seq", "bits_owner_op_seq", "[31:0]"),
]
CARRIED = "carried"
CARRIED_BITS = len(SC_FIELDS) - 1


def find_one(lines, pred, lo, hi, what):
    hits = [i for i in range(lo, hi) if pred(lines[i])]
    if len(hits) != 1:
        raise ValueError(f"expected exactly one {what} in lines {lo + 1}..{hi}, found {len(hits)}")
    return hits[0]


def find_first(lines, pred, lo, hi, what):
    for i in range(lo, hi):
        if pred(lines[i]):
            return i
    raise ValueError(f"no {what} in lines {lo + 1}..{hi}")


def decl_lines(prefix, direction):
    out = []
    for suffix, _infix, width in SC_FIELDS:
        w = f"{width} " if width else "      "
        out.append(f"  {direction:<7}{w}{prefix}_{suffix},")
        if suffix == "owner_op_seq" and prefix == "io_sc_src":
            out.append(f"  {direction:<7}[{CARRIED_BITS - 1}:0] {prefix}_{CARRIED},")
    return out


def rewrite(text, core):
    lines = text.split("\n")

    def module_range(name):
        start = find_one(lines, lambda line: line == f"module {name}(", 0, len(lines), f"`module {name}(`")
        end = find_first(
            lines, lambda line: line == "endmodule", start + 1, len(lines), f"`endmodule` of {name}"
        )
        return start, end

    def instance(block, inst, lo, hi):
        i_lo = find_one(
            lines, lambda line: line == f"  {block} {inst} (", lo, hi, f"`{block} {inst}` instance"
        )
        i_hi = find_first(lines, lambda line: line == "  );", i_lo + 1, hi, f"closing `  );` of {inst}")
        return i_lo, i_hi

    # ---- SCore: expose the LSU wires, cut the bank input -------------------
    s_lo, s_hi = module_range("SCore")
    lsu_lo, lsu_hi = instance("NexusScalarLsu", "nexusLsu", s_lo, s_hi)
    bank_lo, bank_hi = instance("RetirementPartitionBank", "retirement_buffer", s_lo, s_hi)
    if not lsu_hi < bank_lo:
        raise ValueError("unexpected instance order: nexusLsu must precede retirement_buffer")
    body = "\n".join(lines[s_lo:s_hi])
    lsu_block = "\n".join(lines[lsu_lo:lsu_hi])
    bank_block = "\n".join(lines[bank_lo:bank_hi])

    # The LSU instance's own storeComplete ports are the authority on what the
    # emission carries; a field the bank loads must be a field the LSU drives.
    known = {"io_storeComplete_" + infix: suffix for suffix, infix, _w in SC_FIELDS}

    def store_ports(block):
        return set(re.findall(r"\.(io_storeComplete_[A-Za-z0-9_]+)\s*\(", block))

    lsu_ports, bank_ports = store_ports(lsu_block), store_ports(bank_block)
    if lsu_ports != bank_ports:
        raise ValueError(
            f"LSU storeComplete ports {sorted(lsu_ports)} differ from the bank's {sorted(bank_ports)}"
        )
    if "io_storeComplete_valid" not in lsu_ports or lsu_ports - set(known):
        raise ValueError(f"unexpected storeComplete field set on the connection: {sorted(lsu_ports)}")
    carried = {suffix: "io_storeComplete_" + infix in lsu_ports for suffix, infix, _w in SC_FIELDS}

    for suffix, infix, width in SC_FIELDS:
        net = f"_nexusLsu_io_storeComplete_{infix}"
        decls = re.findall(rf"^\s*wire\s+(\[[^\]]+\])?\s*{re.escape(net)};$", body, re.M)
        if not carried[suffix]:
            if decls:
                raise ValueError(f"{net}: declared but not on the storeComplete connection")
            continue  # removed by this emission's optimizer: nothing consumes it
        if decls != [width or ""]:
            raise ValueError(
                f"{net}: declaration {decls!r} is not the expected single "
                f"`wire {width + ' ' if width else ''}{net};`"
            )
        counts = (lsu_block.count(f"({net})"), bank_block.count(f"({net})"), body.count(net))
        if counts != (1, 1, 3):
            raise ValueError(f"{net}: LSU driver / bank load / mentions = {counts}, expected (1, 1, 3)")
        lines[bank_lo:bank_hi] = [
            line.replace(f"({net})", f"(io_sc_sink_{suffix})") for line in lines[bank_lo:bank_hi]
        ]

    mask = sum(1 << (i - 1) for i, (suffix, _infx, _w) in enumerate(SC_FIELDS) if i > 0 and carried[suffix])
    assigns = ["  // C041 storeComplete tap (gen_core_store_tap.py): the LSU pulse, verbatim."]
    for suffix, infix, _w in SC_FIELDS:
        if carried[suffix]:
            assigns.append(f"  assign io_sc_src_{suffix} = _nexusLsu_io_storeComplete_{infix};")
        else:
            assigns.append(f"  assign io_sc_src_{suffix} = 32'h0;  // removed by this emission's optimizer")
    assigns.append(f"  assign io_sc_src_{CARRIED} = {CARRIED_BITS}'b{mask:0{CARRIED_BITS}b};")
    decl = decl_lines("io_sc_src", "output") + decl_lines("io_sc_sink", "input")
    # bottom-up insertion keeps the earlier indices valid
    lines[s_hi:s_hi] = assigns
    lines[s_lo + 1:s_lo + 1] = decl

    # ---- Core module: plumb both sides to the boundary ----------------------
    c_lo, c_hi = module_range(core)
    score_lo = find_one(
        lines, lambda line: line == "  SCore score (", c_lo, c_hi, "`SCore score` instance"
    )
    score_hi = find_first(lines, lambda line: line == "  );", score_lo + 1, c_hi, "closing `  );` of score")
    if any(".io_sc_" in line for line in lines[score_lo:score_hi]):
        raise ValueError("SCore score instance already carries io_sc_* connections")
    if lines[score_hi - 1].rstrip().endswith(","):
        raise ValueError("last score port line unexpectedly ends with a comma")
    lines[score_hi - 1] = lines[score_hi - 1] + ","
    conns = [(f"io_sc_src_{suffix}", True) for suffix, _i, _w in SC_FIELDS]
    conns.append((f"io_sc_src_{CARRIED}", True))
    conns += [(f"io_sc_sink_{suffix}", suffix != "owner_op_seq") for suffix, _i, _w in SC_FIELDS]
    lines[score_hi:score_hi] = [f"    .{name:<48}({name}){',' if comma else ''}" for name, comma in conns]
    lines[c_lo + 1:c_lo + 1] = decl
    return "\n".join(lines), mask


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--module", required=True, help="emitted Core module name, e.g. NexusScalarCoreC2")
    ap.add_argument("core_sv")
    ap.add_argument("out")
    args = ap.parse_args()
    try:
        out, mask = rewrite(open(args.core_sv).read(), args.module)
    except ValueError as exc:
        print(f"gen_core_store_tap: error: {exc}", file=sys.stderr)
        return 1
    with open(args.out, "w") as f:
        f.write(out)
    print(f"written {args.out}: storeComplete cut, carried mask {mask:0{CARRIED_BITS}b}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

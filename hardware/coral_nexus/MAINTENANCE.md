# Coral Nexus hardware workspace maintenance

Operational handbook for the `hardware/coral_nexus` workspace (CN-G0 onward).
Verification evidence lives under `out/coral_nexus/<CARD>/attempt-NNN/`;
`out/` is gitignored and never constitutes an archive by itself.

## Fresh-machine bootstrap (full sequence)

Every step below is a verified entry on a new clone. The G0 gate only turns
green after the evidence producers have actually run on THIS machine (or
their archived outputs were restored and re-pinned — the pin verifies bytes,
it does not create them).

```bash
git clone --recurse-submodules <repo> && cd coral-npu-nexus
alias cn="$PWD/hardware/coral_nexus/scripts/cn.sh"

cn env build        # or: docker load < archived image, then cn env verify
cn sources verify   # 19 checks; the bare form defaults --lock/--out

# Evidence producers (fresh attempts under out/coral_nexus/...):
cn baseline --config hardware/coral_nexus/configs/p0_coral.yaml \
  --out out/coral_nexus/C005/baseline
cn bf16-baseline --out out/coral_nexus/C006/attempt-001  # ~10 min, two-seed KAT

# Offline archive: needs ONE online build first to produce the vendor source
# tree (see Offline seeds), then export and the two proofs:
cn env export --out out/coral_nexus/C004/export-001
python3 hardware/coral_nexus/scripts/lib/sources_tool.py materialize \
  --lock hardware/coral_nexus/env/sources.lock \
  --out out/coral_nexus/C004/offline/work
cn env offline-rebuild --export out/coral_nexus/C004/export-001 \
  --work out/coral_nexus/C004/offline/work \
  --out out/coral_nexus/C004/offline/rebuild
cn env devcontainer-probe --out out/coral_nexus/C004/devcontainer

cn gate --stage G0 --out out/coral_nexus/C007/gate  # 31 checks, exit 0
```

Known gap on a new machine: the ~7 GB vendor archive bytes are NOT in git
(only the pinned digest is). Rebuilding them requires one online C005-style
build followed by `bazel vendor`, or fetching the archive from an artifact
store that does not exist yet.

## Two dispatchers, one registry

| Where     | Entry point                                  | Behaviour                                                                                    |
| --------- | -------------------------------------------- | -------------------------------------------------------------------------------------------- |
| Host      | `hardware/coral_nexus/scripts/cn.sh`         | runs host commands (`env`, `sources`, `gate`, `unit`, `baseline`, `bf16-baseline`, `verify`) |
| Container | `/workspace/hardware/coral_nexus/scripts/cn` | refuses any command whose `executor` is not `container` (exit 3)                             |

Both read the same registry (`scripts/commands.yaml`); there is no shadow
list. For convenience on the host:

```bash
alias cn="$PWD/hardware/coral_nexus/scripts/cn.sh"   # or: export PATH
```

Exit codes are part of the contract: `0` success, `1` checker/assertion
failure, `2` usage error, `3` unknown command or suite, `4` registered but
not implemented.

## Environment

- One locked build image: `coral-nexus-builder:c002` built from
  `env/Dockerfile` (base digest, tool versions and deviations recorded in
  `env/image.lock`). Build and verify:

  ```bash
  cn env build
  cn env verify --out out/coral_nexus/C002/verify
  ```

- Jobs always run as the caller UID/GID; no docker socket, no
  `--privileged`, repository mounted read-only.
- Python split: validator in conda env `elenor-validator`
  (`pipeline_validator/environment.yml`, hash locked in
  `env/requirements.lock`); container python is distro-managed only.

## Sources

- Upstreams are pristine submodules pinned in `env/sources.lock`
  (gitlink + git-archive sha256 per source; compiler-embedded pins recorded,
  never aligned). Verify: `cn sources verify --out <dir>`.
- Derived builds materialize into fresh work roots under
  `out/coral_nexus/work/` via `scripts/lib/materialize.sh`; overlay entries
  (`env/overlay.yaml`) and the patch series (`patches/series`,
  single-owner enforced by `patches/file_owners.yaml`) apply strictly there.

## Focused C027 acceptance

The `w2` suite contains C026, C027 and C028. To verify C027 without rerunning
the other cards, use its independent pytest entry:

```bash
EVIDENCE=out/coral_nexus/C027/attempt-NNN
mkdir -p "$EVIDENCE"
conda run --no-capture-output -n elenor-validator python -m pytest \
  hardware/coral_nexus/verification/unit/w2/test_w2_c027.py \
  -n0 -v --basetemp="$EVIDENCE/pytest"
```

Requires the locked Docker builder, the populated `cache/w2_bazel` offline
caches, and the C021 pinned Spike/toolchain cache. The runner materializes
strict patches, builds the hermetic Bazel Verilator, executes native SV
cases and Scala RTL scenarios, then compares cancel-time retirement records
with independent Spike runs. It preserves logs, JUnit, native results and
oracle comparison output under the attempt. A mutation is accepted only
for a real behavioral assertion failure; build errors and skipped cases fail.
`PROTOCOL_FREEZE.json` must remain byte-identical.

Patch files are excluded from whitespace/EOF fixers: removing a trailing
blank context line can corrupt a unified diff. Regenerate patch artifacts
from the derived tree rather than formatting them.

Prettier also excludes C012 declaration artifacts and the sealed W3 field
requests. `clang-format` excludes C018's `bootstrap_control.c` and
`bootstrap_helpers.h`: `kernel_measurement.json` pins their source bytes.
Restore formatter-only changes to these files; do not change the protocol
seal or measurement merely to accept formatting.

ChiselSim test titles become build-directory names: use shell-safe words,
not semicolons, pipes or ampersands. The simulation launcher adds ChiselSim's
`support-artifacts` include directory and parses macro headers before SV
consumers; FPnew definitions must not depend on resource enumeration order.
Native-resource simulations retain warnings under the upstream
`fpga/coralnpu_soc.core` `-Wno-fatal` policy; this is functional acceptance,
not a warning-free lint claim. Chisel-only cases keep fatal warnings.

## Focused C028 acceptance

C028 consumes the reopened C019 target field `fetch_outstanding_per_context`.
Generate its Scala consumer after an authorized target update; the acceptance
entry rejects a stale consumer or an invalid joint seal before building.

```bash
python3 hardware/coral_nexus/scripts/lib/gen_frontend_params.py
EVIDENCE=out/coral_nexus/C028/attempt-NNN
mkdir -p "$EVIDENCE"
conda run --no-capture-output -n elenor-validator python -m pytest \
  hardware/coral_nexus/verification/unit/w2/test_w2_c028.py \
  -n0 -v --basetemp="$EVIDENCE/pytest"
```

The isolated entry executes the stale-fetch and non-prefix mutants before the
green fetch, dispatch and real-Core specs, retaining JUnit and per-target logs.
It does not execute C026/C027. Build failures are not mutation kills. The
frontend's tagged-port tests cover delayed/out-of-order responses; the native
Core adapter retains the existing fixed-next-cycle IBus timing. Neither result
claims C030 physical-port arbitration or C040 full-Tile assembly is complete.

## Focused C029 acceptance

C029 consumes the sealed C013 memory bounds and C019 C1/C2 targets through
`scripts/lib/gen_memory_params.py`. Its generated `c029_params_pkg.sv` is an
experimental geometry consumer, not a new capacity authority or silicon-width
freeze. Regeneration must not modify the protocol seal.

```bash
python3 hardware/coral_nexus/scripts/lib/gen_memory_params.py --check
EVIDENCE=out/coral_nexus/C029/attempt-NNN
bash hardware/coral_nexus/scripts/cn.sh unit --suite w4 \
  --config hardware/coral_nexus/configs/cs1_c2.yaml --out "$EVIDENCE/unit"
conda run -n elenor-validator python -m pytest \
  pipeline_validator/tests/test_memory_invariants.py -n0 -q \
  -k "double_release or stale_generation"
```

The unit handler forwards `--config` as `CN_UNIT_CONFIG` and retains pytest
temporary artifacts under `<out>/pytest`. The W4 runner rejects a config that
differs from its sealed target; C2 also exercises the C1 same-RTL degradation
direction. It builds the pinned Verilator from the existing offline
`cache/w2_bazel` caches inside the locked builder, then runs behavioral mutants
before the bank, SlotFrame and integrated arena-ledger benches. A mutation
must compile and reach an RTL assertion; build failures and process timeouts
are not mutation kills.

Bank clients capture `req_generation_o` on acceptance and echo that incarnation
in `fin_generation_i`; caller txn IDs alone are not lifetime identities.
Invalidation waits for bank ownership, clears one sourced data word per cycle,
and ACKs only after the final clear. It never rewrites the SRAM bytes.

Frame PREPARE streams immutable layout records without imposing a whole-program
buffer-count limit. VIEW_BIND consumes the resident descriptor owner's immutable
per-buffer lookup; Frame storage remains bounded by live Slots. The ledger
returns a fresh `rsp_view_alloc_id`, and its engine-facing shadow query exposes
the actual handle. Closing views are no longer query-valid.

`exec_drained` is a current-Task retirement handshake, not merely an empty ROB
bit; `exec_drained_generation_i` must match the current Context. The ledger uses
a selected sourced profile (`ACTIVE_PROFILE_IDX`); integrated runtime profile
sequencing remains C058. Reference events must arrive exactly once from their
producer, which retains transaction de-duplication ownership.

The 48-byte indexed stimulus verifies actual bank bytes and ordering, not an
unimplemented Gather/Scatter FSM. Python lifecycle tests use existing reference
objects only; they do not create a second L1 execution ledger. This entry does
not execute C026/C027/C028 or claim C030/C040 completion.

## Focused C030 acceptance

C030 (MSHR, banked cache, program port, native fetch integration) runs under
the same `cn unit --suite w4` entry as C029. All four RTL runners share
`verification/unit/w4/w4_rtl_harness.py` (sealed-target fence, source/seal
hashes, offline Verilator build, Docker run, mutant/green verdict rules); a
runner only declares its bench, sources and mutant globs. A slice's mutants
must match every glob it names, and each must compile and then die on an
executed `C030_ASSERT`.

```bash
EVIDENCE=out/coral_nexus/C030/attempt-NNN
bash hardware/coral_nexus/scripts/cn.sh unit --suite w4 \
  --config "$PWD/hardware/coral_nexus/configs/cs1_c2.yaml" --out "$EVIDENCE/unit"
```

`--config` must be a path, not a bare name. Tests run only if registered in
`scripts/commands.yaml` under `unit.suites.w4`; an unregistered runner is
silently skipped by this entry. Editing `cache.sv` or `transfer_outbridge.sv`
requires regenerating the matching `cache-*`/`bridge-*` patches, since a patch
that no longer applies fails the whole runner rather than a single mutant.
Benches must stay valid at CONTEXT_COUNT 1 and 2: index peer Contexts through
a clamped constant, never a bare `[1]`.

## Focused C031 acceptance

C031 is the scalar LSU module-level integration, not the complete C040 Tile
top. `rtl/memory/lsu_mslot.sv` owns bounded per-Context requests, real bank
accesses and reliable owner-tagged completions. `lsu_cache_path.sv` drives the
C030 cache/MSHR/outbridge; cached windows are trusted read-only bindings, not
free global pointers. The per-Context limit is consumed from the sealed
`configs/w4_capacity_decisions.yaml`; do not substitute the upstream
single-Context transaction-ID count.

```bash
EVIDENCE=out/coral_nexus/C031/attempt-NNN
CN_UNIT_CONFIG="$PWD/hardware/coral_nexus/configs/cs1_c2.yaml" \
  conda run --no-capture-output -n elenor-validator python -m pytest \
  hardware/coral_nexus/verification/unit/w4/test_w4_c031.py \
  -n0 -v --basetemp="$EVIDENCE/pytest"
```

The integration bench exchanges actual requests and terminal ACKs over local
FIFOs with `pipeline_validator.cosim.memory_service.MemoryService`. That service
owns only external bytes and terminal references; Python never executes L1.
Each mutant/green run gets an isolated service, with `memory-service.json` and
`*.service.log` retaining the request/terminal history. Delayed, reordered and
duplicate transport responses must not duplicate completion or return credit
before terminal settlement. The native-return proof uses the generated full
C026 retirement bank; the mini-ROB emitted by the default CoreMiniVerification
target is not sufficient evidence.

## Focused C032 acceptance

C032 covers the MFE direct-move engine plus per-transaction settlement. The
bench drives real read and write payloads against the C023
`pipeline_validator.cosim.memory_service.MemoryService` over FIFO endpoints, so
`c032_mfe_peer.py` owns only external bytes and terminal references — no L1
execution and no completion timers. Run it through the registered slice:

```bash
EVIDENCE=out/coral_nexus/C032/attempt-NNN
CN_UNIT_CONFIG="$PWD/hardware/coral_nexus/configs/cs1_c2.yaml" \
  conda run --no-capture-output -n elenor-validator python -m pytest \
  hardware/coral_nexus/verification/unit/w4/test_w4_c032.py \
  -n0 -v --basetemp="$EVIDENCE/pytest"
```

The MFE engine itself has no Context dimension, but since C040d its local leg
runs on the real shared L1, so the bench elaborates at the sealed C1/C2
counts (`contexts=(1, 2)`). Settlement rule shared with the Python manager: a
cancel settles ISOLATED only when no external write leg was accepted for that
transaction; an already-completed write binds COMPLETED, and the
tracker/cancel_tracker poison may only be cleared by an explicit quiescent
reset. `test_w4_cancel_isolation.py` pins the Python half of that rule and is
registered in the w4 suite, so a Python-only regression also fails the suite.
The binding table is owner-keyed since the C041 prerequisite (see the C041
section below); the runner asserts the bench's `C032_BIND` line and a local
leg ledger of two stale, three faulted and two retracted responses.

Wire ACK versus local visibility: each accepted MEM_REQ leg gets exactly one
wire TERMINAL_ACK (`term_ack_o`), which settles only the transport obligation,
while each accepted descriptor gets exactly one local terminal (`term_o`, via
the tracker). Only a successful, non-absorbed inbound MEM_RSP writes the local
window — cancelled (absorbed) or faulted inbound responses write nothing — and
those bytes commit on the MEM_RSP itself, before that leg's wire ACK, so they
are peekable while the ACK stalls.

The `S_TERM` presenter in `rtl/memory/mfe_top.sv` parks its selected record, so
a reordered older MEM_RSP arriving while a younger ACK stalls under
`term_ack_ready_i=0` cannot swap the offered payload: valid and payload stay
stable through the fire cycle and the tracker counts exactly that record. A
surviving mutant against this logic needs a distinguishing legal input (a
reordered MEM_RSP under sustained ACK backpressure, whole offered ACK stable,
each handshake exactly once) or an equivalence proof plus a rebase onto
observable behavior — never a watchdog, tautological or source-only assertion.

## Focused C040d shared-L1 acceptance

C040d removes the MFE's private local memory. `rtl/memory/mfe_l1_port.sv` maps
a Frame-local offset of the real `mfe_top` onto the second, non-scalar SPM
requester port of `lsu_mslot` (`spm_req_i`/`spm_rsp_o`), which is muxed onto
the same `l1_bank` port as the scalar LSU below the record and credit
bookkeeping. The bank's invalidation pins are exposed per Context (`inv_*`)
instead of being tied to zero. `mfe_l1_port` validates the full-width Context
slot, the live Context/arena generations and the byte range against the
installed Frame placement (`c031_lsu_pkg::mfe_frame_t`) before any bank
access, and answers with `c031_lsu_pkg::SPM_STS_*` only after the bank
released the holder. A read of never-written bytes is
`SPM_STS_UNINITIALIZED` and never carries data.

`tb_c040d_shared_l1` runs the real `mfe_top`, the adapter, the real LSU, the
real cache path and two `MemoryService` ledgers over one HBM byte store
(`c040d_shared_peer.py`): MFE-in bytes are proven by LSU loads, LSU stores by
the bytes of the real external MFE write. Run it through the registered
slice:

```bash
EVIDENCE=out/coral_nexus/C040d/attempt-NNN
CN_UNIT_CONFIG="$PWD/hardware/coral_nexus/configs/cs1_c2.yaml" \
  conda run --no-capture-output -n elenor-validator python -m pytest \
  hardware/coral_nexus/verification/unit/w4/test_w4_c040d.py \
  -n0 -v --basetemp="$EVIDENCE/pytest"
```

Every instantiation of `lsu_mslot` must tie `spm_req_i` and the `inv_*` inputs
explicitly; there are no defaults. The `lsu-core-*` and `sharedl1-*` mutants
are unified diffs against `lsu_mslot.sv`/`mfe_l1_port.sv` and must be
regenerated after editing those files.

## Focused C041 binding-lifetime acceptance

The `mfe_top` binding table is owner-keyed (C041 prerequisite). An entry is
`(id, generation)` under the exact owner triple `(ctx_slot, ctx_generation,
arena_generation)` that every descriptor of the Task carries and that the
launch installs from the placement. Rules, all in `rtl/memory/mfe_top.sv`:

- AUTHORIZE accepts a descriptor only at the live entry of its own owner, so
  one Task never uses another Task's or another generation's entry or
  permissions; two Contexts may each hold an entry for one shared read-only
  view.
- An exact re-presentation is idempotent. The same owner and `(id,
generation)` with another size or permissions, or a replay of another
  Context generation of the same slot, is refused: `bind_ready_o` stays low
  and `bind_conflict_o` is high (fail closed). A full table is a plain stall.
- Only a matched local retire releases entries. `rst_n` is the only other
  clear; a new install never evicts, so a relaunch of a slot works without a
  reset once the previous Task retired.

Release signal and timing (the only path):

1. `rtl/w1/tile_ctrl_endpoint.sv` consumes a RETIRE that matches the exact
   Task (tile, slot, Context generation, Arena generation of a RUNNING Task
   whose RETIRE*READY already fired, which implied `launch_pending_i = 0`).
   On that consuming edge it registers `ctx_retired_o` and
   `ctx_retired*{slot,generation,arena}\_o`: a one-cycle pulse, the cycle
   after the consuming edge. A stale, unmatched or replayed RETIRE, a
   rollback, a compensation and a reset never pulse it.
2. `rtl/top/coral_tile_scalar_top.sv` forwards the pulse as
   `u_mfe.rel_valid_i` with `rel_i` set to the same 32-bit triple the Task's
   descriptors carry. An install the table refuses (`bind_conflict_o`) is
   latched as `fatal_code` 2 (launch-setup invariant) instead of stalling
   `LS_BIND` silently.
3. `mfe_top` clears every live entry of exactly that owner at the next
   posedge and counts them in `bind_released_o`. A release whose owner still
   has a live record (a retire the drain did not precede) is refused whole
   and counted in `bind_release_refused_o`: no entry of that owner changes,
   so a retire cannot cut an in-flight transaction short. A release naming
   no entry does nothing.

`tb_mfe_binding_lifetime` runs the real `mfe_top` (`BINDINGS = 4`, the
oneTile value), the real shared L1 and the real `MemoryService`
(`c032_mfe_peer.py`). It covers two Contexts sharing one read-only view,
idempotent and refused replays, the relaunch refusal before the retire, a
refused drain bypass, stale and unmatched retires, two relaunch cycles
without reset and a stale generation against the actual byte path. Run it
through its slice:

```bash
EVIDENCE=out/coral_nexus/C041/attempt-NNN
CN_UNIT_CONFIG="$PWD/hardware/coral_nexus/configs/cs1_c2.yaml" \
  conda run --no-capture-output -n elenor-validator python -m pytest \
  hardware/coral_nexus/verification/unit/w4/test_w4_c041_binding.py \
  -n0 -v --basetemp="$EVIDENCE/pytest"
```

The runner belongs in `scripts/commands.yaml` under the `w4` suite's
`tests`. The `mfebind-*` mutants are unified diffs against `mfe_top.sv`;
regenerate them and `mfe-*.patch` after every `mfe_top.sv` edit. `tb_mfe_top`
(C032) and `tb_c040d_shared_l1` install owner-keyed entries as well and
print `C032_BIND` / `C040_BIND` lines their runners assert.

### C041 native ADD7 co-simulation

Run from the repository root. Build the sealed ADD7 A/B pair and all directed witness
packages (`flags_clear`, `fetch_redirect`, `isa_subset`) independently for each target
(`packages` and `witness` need fresh package directories on a clean checkout; use `verify`
to check existing pairs). The Python transport runs inside the locked builder and the host
grader invokes pinned Spike.

```bash
H=hardware/coral_nexus
W2="$H/verification/unit/w2"
conda run -n elenor-validator python "$W2/native_fixture_prepare.py" packages
conda run -n elenor-validator python "$W2/native_fixture_prepare.py" witness --witness all
E=$(mktemp -d "$PWD/out/coral_nexus/C041/run-XXXXXX")
for v in c1 c2; do
  bash "$H/scripts/cn.sh" build --config "$H/configs/cs1_$v.yaml" --out "$E/build-$v" || break
  bash "$H/scripts/cn.sh" cosim --scenario "$W2/scenarios/nativescalar_$v.yaml" \
    --config "$H/configs/cs1_$v.yaml" --backend rtl --rtl-tile-mask 0x1 \
    --library "$E/build-$v/libcn_cosim.so" --out "$E/$v"
done
```

Inspect each `report.json`: a case capture checks execution, memory and closure;
`oracle/oracle_report.json` grades native retirements and terminal state; `graded-checker.json`
grades the trace independently. A plan with a required blocked case is not PASS. Do not use
an aggregate exit 2 as proof that a runnable case passed.

The native capture writes `trace_evidence_sha256` into the case `report.json` before publishing
`run_end.json`. This pins the exact `trace/evidence.json` to that execution. The grader and G2
check it before replay.
`terminal_state_sha256` in the same sealed report pins `rtl/arch_raw.jsonl` and one
`ctx<slot>-g<generation>.actual.bin` per accepted owner. The grader decodes the verified
bytes; the gate checks the complete file set against the owners in the sealed manifest.
For either a positive or a negative oracle verdict, the oracle's
`launch_spec.sha256`, `run.run_end.sha256` and `run.retirements.sha256` must match the selected
spec, case seal and retirement stream. Paths may change when an archive moves; the bytes may not.
Captures missing any required pin need a fresh execution; do not add digests after the fact.

`ab_wait_park_ctx0` holds an MFE read response; `ab_held_head_ctx0` holds the first real
scalar load completion of Context 0 before Core writeback. Only the latter tests T-09:
`report.retire_head` records the matching physical ROB head, hold edges and peer retirements.
For its negative build, add `--verification-mutant 0501-retire-coupled-to-stalled-peer`
to `cn build` in a separate fresh output directory. Mutated libraries are not production inputs.

`bb_same_pc_dual_context` runs the same sealed image B on both Contexts. Its timing
check joins LSU notification, ROB delivery and retirement by owner, not by PC. The `0202-pc-key-store`
patch drops the ROB entry's owner comparison; it does **not** remove the outer `ctx_slot`
filter. A per-Context store can therefore retire on an older store's completion even when
both final memories and both Spike streams are correct. Build the negative with
`--verification-mutant 0202-pc-key-store`. A different cycle count is not a kill: the
gate requires a store to retire before delivery of **its own** completion.

`partial_accept_unit_ready_jitter` (C1) and `ab_partial_accept_unit_ready_jitter` (C2)
use the case seed at the scalar helper's instruction-side ready/valid handshake.
After Context 0 issues `MFE_SUBMIT 0`, its first `EVENT_WAIT 0` is held for 128 edges.
`report.partial_accept` is replayed from the pinned `rtl/issue_raw.jsonl` and native retirements:
the fetch bank must preserve the withheld instructions even when the scheduler presents no lane.
Setting TilePort ready low, or observing only the final registers, is not this test.

#### C041 negative single-case capture and grade

For directed native RTL controls,
`verification/unit/w2/c041_negative.py` captures ONE witness case in the locked builder and
grades it on the host, validating the mutant `cn_cosim_build/v1` receipt against the
declarative `witness.detects_mutants` of `scenarios/nativescalar_c2.yaml`:
`bb_same_pc_dual_context` (T-02, `0202-pc-key-store`), `ab_held_head_ctx0` (T-09,
`0501-retire-coupled-to-stalled-peer`), `ab_partial_accept_unit_ready_jitter` (T-11,
`0302b-held-suffix-deformation`), `ab_banked_register_x5` (`0203b-shared-read-scoreboard`),
and `ab_flags_clear_dual_context` (T-06, original `0402` plus companion `0402b`).
An assertion or timeout without a controlled case seal is not
a measured kill. The mutation digest must equal the committed patch bytes; target,
context count and constraints fingerprint must be the canonical production
C2 ones; the grade re-validates everything and refuses any library differing from the sealed
capture manifest's pin. Exit codes: 0 PASS (the mutation SURVIVED — a failed negative
control), 1 measured FAIL, 2 incomplete capture, 3 input refusal. Exit 1 is evidence for a
kill only with the measured failure in the verdict, never by itself.

```bash
H=hardware/coral_nexus
W2="$H/verification/unit/w2"
E=$(mktemp -d "$PWD/out/coral_nexus/C041/neg-XXXXXX")
IMAGE=$(python3 -c 'import json; print(json.load(open("hardware/coral_nexus/env/image.lock"))["tag"])')
conda run -n elenor-validator python "$W2/native_fixture_prepare.py" packages   # once per fresh checkout

# Fresh mutant build (must not exist yet): T-02 uses 0202-pc-key-store, T-09 uses
# 0501-retire-coupled-to-stalled-peer.
bash "$H/scripts/cn.sh" build --config "$H/configs/cs1_c2.yaml" \
  --verification-mutant 0202-pc-key-store --out "$E/build-0202"

# Capture inside the locked builder: same mounts and offline xdsl venv as `cn cosim`,
# --out maps the evidence root to /out so the capture lands at $E/bb_same_pc_dual_context.
docker run --rm --network=none --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$PWD:/repo:ro" -v "$PWD/out/coral_nexus/cache/cosim_wheels:/wheels:ro" \
  -v "$E:/out" -w /repo "$IMAGE" bash -ec '
    python3 -m venv --system-site-packages /tmp/cosim-venv
    /tmp/cosim-venv/bin/pip install --quiet --no-index --find-links /wheels xdsl
    exec /tmp/cosim-venv/bin/python /repo/hardware/coral_nexus/verification/unit/w2/c041_negative.py \
      capture --case bb_same_pc_dual_context \
      --library /repo/out/coral_nexus/C041/'"$(basename "$E")"'/build-0202/libcn_cosim.so --out /out'

# Host grade: re-validates the same receipt and refuses any library differing from the
# captured pin, including a separately valid same-mutant build.
conda run --no-capture-output -n elenor-validator python \
  "$W2/c041_negative.py" grade --case bb_same_pc_dual_context \
  --library "$E/build-0202/libcn_cosim.so" --out "$E"
```

Input refusals exit 3 before any write: a missing, positive-only, wrong-target or
foreign-fingerprint build; a mutant the case does not witness or whose digest differs from
the committed patch; a substituted library at grade time; an existing capture output; an
incomplete, blocked, relabelled or tampered capture; and any re-grade. A second run needs a
fresh evidence root; sealed captures are never modified or backfilled.

For T-11, the native capture is only one half of the negative proof. From the repo root,
run `python hardware/coral_nexus/verification/unit/w2/t11_prefix_unit.py --out "$E/prefix-unit"`
with a fresh output path. It runs the same focused W2-03 test with and without the original
`0302-nonprefix-dispatch` patch. With MUL not ready, the clean dispatch accepts `0011`;
the mutant accepts `1111` and must fail `T11_PREFIX_NONPREFIX_CONSUMPTION`.

For the native half, use `0302b-held-suffix-deformation` and case `ab_partial_accept_unit_ready_jitter`
in the capture/grade commands above. In the `partial_accept` mutation row, point `prefix_unit`
at the unit `receipt.json` by path and SHA-256; use the companion's artifacts for the native refs.
G2 requires the same held instruction to change in the fetch bank, the retirement stream, and
Spike's instruction comparison. Both owners must finish; the peer must remain unchanged and
W7 must pass. The original `0302` full-Tile abort is diagnostic only.

For `banked_register`, first run
`python hardware/coral_nexus/verification/unit/w2/banked_owner_unit.py --out "$E/owner-unit"`.
The focused MLU test compares the accepted request owner with the owner returned alongside
the correct multiply result. The original `0203-tie-owner-const` must return an all-zero
tag for the nonzero owner; a build failure, timeout, or the old full-Tile scoreboard
assertion is not this proof.

For the native half use `ab_banked_register_x5` and `0203b-shared-read-scoreboard` in the
capture/grade commands above. Context 0 has a pending load to `x5`. Compare the actual
issue of Context 1's `addi x5,x5,7` with its own bank readiness, not just its retirement
time or final register. Both runs must finish with matching per-owner architecture and
output, and pass Spike and W7. In the mutation row, set `owner_unit` to the unit receipt's
path and SHA-256; use the shared-scoreboard capture for the native references. Neither
half alone establishes both return routing and absence of cross-Context read hazards.

For `ordered_flags`, build the separate C1/C2 `K-SCALAR-FLAGSCLR` release with
`python hardware/coral_nexus/verification/unit/w2/native_fixture_prepare.py witness` on a
fresh checkout. `verify` checks existing packages without rebuilding. The ADD7 program
has no younger FP after its clear; it cannot substitute for this release.

Run `python hardware/coral_nexus/verification/unit/w2/ordered_flags_unit.py --out "$E/flags-unit"`
for the original Decode interlock. Capture and grade the C2 FLAGSCLR case separately with
`0402-disable-csr-interlock` and `0402b-stale-flags-read`. The latter disables the same
F-read check at both Scheduler and Decode; it is not a different name for the original.
Supply the unit receipt as `flags_unit`, the original native run's six references
(`build_meta`, `library`, `patch`, `run_end`, `oracle`, `launch_spec`) under `original_native`,
and the companion's references directly on the mutation row. Spike must identify the
affected owner's actual CSR read, not just a different final value or completion cycle.

For `old_fetch`, build the `K-SCALAR-REDIRECT` (and `K-SCALAR-ISA`) C1/C2 releases with
`python hardware/coral_nexus/verification/unit/w2/native_fixture_prepare.py witness --witness all`.
Run `python hardware/coral_nexus/verification/unit/w2/old_fetch_unit.py --out "$E/old-fetch-unit"`
for the original `0303-pc-only-fetch` same-PC redirect unit RED/GREEN pair. For the native half,
build `--verification-mutant 0303b-drop-fetch-epoch` and capture/grade `ab_oldfetch_redirect`
via `c041_negative.py`. Supply the unit receipt under `old_fetch_unit` and the companion's
references directly on the mutation row; Context 0 must retire authentic old-epoch fall-through
words (`0x14..0x7c`) caught by Spike at `op_seq=5` while Context 1's 39-word straight-line
execution and output stay intact.

## Focused C033 acceptance

C033 is W6-02 unit evidence: `tb_c033` instantiates the real `rtl/w6`
`event_table` and `terminal_store` (with their internal `wait_record` and
`completion_bus`). It is not full-Tile assembly (C040), not the retirement
chain (C035), and not the reset/drain FSM (C034).

```bash
EVIDENCE=out/coral_nexus/C033/attempt-NNN
bash hardware/coral_nexus/scripts/cn.sh unit --suite w6 \
  --config "$PWD/hardware/coral_nexus/configs/cs1_c2.yaml" --out "$EVIDENCE/unit"
```

The suite is registered in `scripts/commands.yaml` under `unit.suites.w6`;
an unregistered runner is silently skipped by this entry. The runner shares
`verification/unit/w4/w4_rtl_harness.py` (sealed-target fence, source/seal
hash fence, offline Verilator build in the locked builder, Docker run,
mutant/green verdict rules) with `rtl_dir`/`mutants_dir` pointed at the W6
roots; the W4 defaults are unchanged.

Geometry: CONTEXT_COUNT is generated from the sealed target (C1 and C2 both
run). FRONTIER=2, OPERANDS=3 and the terminal reserve of 1 follow the C015
`make` test fixture; COUNTER_BITS=4 is deliberately narrowed so stress runs
saturate the counters, and SOURCES=4 stands for the four producer classes
(engine/MFE/VME/Group). All are verification geometry instantiated inside the
bench, not frozen silicon values; identities are full 64-bit transport words.
Greens are exactly `tb_c033` at the C1 and requested counts plus
`tb_c033_min` — the same fixture file instantiated with OPERANDS=2, this
bench's configured WAITALL ceiling (it matches the explicit
`make(..., waitall_max=2)` C015 boundary test; the sealed contract makes 2 the
WAITALL minimum and leaves the maximum unresolved, owner C018) — at C1 only;
no mutant runs against the alternate top.

The runner loads the nine explicit scenario YAMLs
(`verification/scenarios/w6/u2?_*.yaml`, cases `U2-a`..`U2-i`, each with a
`seed` and an `expect` mapping) fail-closed, and materializes them as twelve
space-separated lowercase-hex 64-bit words per row (four seed words then
eight expected: armed, success, failure, consumer_refs, future_uses, phases,
retire_ready, completions), rows sorted a..i, into
`evidence/c033-vectors.txt`. Every simulator invocation — mutants included —
receives `+VECTORS=/out/c033-vectors.txt`; the bench owns comparing real RTL
state against those words and emits exactly one `C033_CASE U2-x` line per case
plus a single `C033_PASS <top> contexts=N checks=M` record. The runner never
hard-codes green output: it requires the nine case lines exactly once per green
run, binds each PASS record's top and `contexts=N` to that run's planned
identity, asserts the exact (top, Context count) green pairs, replays each
green's PHASE_SIGNAL handshakes through the live C024
EventService/Group (`c033_phase_replay.py`), and derives C1/C2 from the real
sealed config.

Receipts retained per attempt: `requested-target.json`, `source-sha256.json`
(nine YAMLs, runner, harness, phase replay, EventService and its Group replay
inputs `tile_group.py`/`test_runtime.py`, both C015 contract fragments, W6 RTL
sources and mutant patches — fenced before and after), `c033-scenarios.json`
(per-case file hash plus validated seed/expect) and `c015-fragments.json`
(both fragment hashes cross-checked against the actual C020
`PROTOCOL_FREEZE.json`; the seal itself must stay byte-identical).
Behavioral mutants live under `verification/unit/w6/mutants/event-*.patch`;
at least nine must apply, compile, and die on an executed `C033_ASSERT` —
build failures, timeouts and watchdogs are not mutation kills.

## Focused C034 acceptance

C034 is W6-03 unit evidence: `tb_c034` instantiates the real `rtl/w6`
`event_table`, `terminal_store`, `first_fault_latch` and `reset_endpoint`
next to the real C032 `mfe_top` (internal `transfer_cancel_tracker`) and the
real C023 MemoryService, so reset/drain behavior is checked against live
Group cycles and live memory legs rather than a stub. It is not full-Tile
assembly (C040), not the retirement chain (C035), and not C035 reset policy.

```bash
EVIDENCE=out/coral_nexus/C034/attempt-NNN
bash hardware/coral_nexus/scripts/cn.sh unit --suite w6 \
  --config "$PWD/hardware/coral_nexus/configs/cs1_c2.yaml" --out "$EVIDENCE/unit"
```

The `unit.suites.w6` registry entry keeps the unmodified C033 runner, adds
`verification/unit/w6/test_w6_c034.py`, and registers the focused Python
regression `pipeline_validator/tests/test_w6_reset_endpoint.py`; the gate
therefore runs both C033 and C034. The runner reuses
`verification/unit/w4/w4_rtl_harness.py` with `rtl_dir` pointed at
`hardware/coral_nexus/rtl` so the W6 reset sources, the C032 tracker and
`mfe_top` compile in one bench; sources are ordered `w6/c033_event_pkg.sv`,
`w6/c034_reset_pkg.sv`, `w6/wait_record.sv`, `w6/completion_bus.sv`,
`w6/event_table.sv`, `w6/terminal_store.sv`, `memory/c029_params_pkg.sv`,
`memory/c032_mfe_pkg.sv`, `memory/transfer_cancel_tracker.sv`,
`memory/mfe_top.sv`, `w6/first_fault_latch.sv`, `w6/reset_endpoint.sv`,
`w6/tb/tb_c034_memory.sv`, `w6/tb/tb_c034.sv` — the memory testbench file
compiles immediately before the reset top and carries the C032 MFE / C023
service tasks, splitting them from the reset behavioral checks. Greens are
exactly `tb_c034` at the C1 and requested Context counts; mutants run
against the same bench.

The runner loads the nine scenario YAMLs
(`verification/scenarios/w6/u3?_*.yaml`, cases `U3-a`..`U3-i`, each an
`inject` mapping of generation/tag/hold_cycles and an `expect` mapping of
winner/suppressed/marked/terminals/stale/poisoned — all strict unsigned
words) fail-closed and materializes them as nine lowercase-hex words per row
(three inject then six expect), rows sorted a..i, behind
`+VECTORS=/out/c034-vectors.txt`. Scenario loading, vector serialization and
the C015-fragment seal receipts are shared with the C033 runner through
`verification/unit/w6/w6_scenario_io.py`, fenced in both host_sources. Every
simulator invocation also receives `+PEER=/out/<label>`.

`c034_group_peer.py` is the live boundary behind `+PEER`; its module
docstring is the command reference (every reply exactly three words, errors
nonzero, never a hang). In brief: U3-f/U3-h/U3-i run real Group cycles —
genuine Simulator/TileGroup, production `accept_tile_fault` (GROUP),
per-phase requests from stepping the actual ResetDomain (bounded 64 steps
per the C034 contract), observed RESET_PHASE_ACKs, the production isolation
poison, explicit `TileGroup.reset()` recovery with ordered receipts, and a
`Z` that demands the real DONE observation plus zero residue. U3-e/U3-f open
real C023 windows through the reused `c032_mfe_peer.Peer`, and `G` observes
a real bounded FaultRing (retention, oldest source, physical index).

In U3-f, an ordinary `RUN_BEGIN` after recovery must strictly increase the
unsigned generation. Quiescence alone does not authorize restarting an old
epoch or executing a delayed `FREEZE_ISSUE` for it.

Receipts retained per attempt: the shared harness set plus `group-peer.json`
(per-label live cycles, memory windows, ring observations, open-state
residue, errors) and the per-label `.peer.log` transcripts. Greens must show
three completed live Group resets with the U3-f ordered recovery exactly
`(refused, poisoned)` then `(allowed, cleared)`, two closed memory windows
whose ordered W4 terminal classes are exactly [0,1,2,0] (U3-e, with exactly
one 8-byte write) and [1] (U3-f inbound), and real FaultRing observations.
Behavioral mutants live under `verification/unit/w6/mutants/reset-*.patch`;
at least nine distinct patches must apply, compile and die on an executed
`C034_ASSERT` — build failures, timeouts and watchdogs are not kills.

C015 anchor drift at the C034/v3 baseline: the frozen contracts cited ten Python statements in
`pipeline_validator/tile_group.py` and
`pipeline_validator/runtime/reset_domain.py` whose lines moved (six had
already drifted at the C033 base; four moved with the C034 ResetDomain
rework; all statements are unchanged and remain in the same owning methods).
`validate_w6_contract.py` binds exactly those ten citations by their contract
identity (label + field location) AND their sealed (file, original line,
needle) triple, in a fail-closed author-time table (`ANCHOR_RELOCATIONS`,
derived from seal revision `5ed2217`; C035/v4 re-pins only the changed watchdog comparison). The sealed identity is verified
FIRST: an altered line, needle, file or a swapped citation fails with the
ordinary SOURCE_LINE_MISMATCH before any text is read back, so pointing a
citation at today's moved text — or at a comment or docstring — cannot
bypass the pin. The pin is then always AST-verified against the current
source: exactly one statement/header with the exact original text in the
single top-level class with the pinned name and its unique direct method
(a shadowed class re-binding rejects), walking every descendant except
nested lexical scopes (try/except and match-case bodies count; an inner
def/class/lambda and anything inside it does not — nor does a docstring or
a neighbouring method). A pinned citation deleted or retyped so the walk
never sees it fails with MISSING_SOURCE. Root/ownership mismatches and
missing, ambiguous or edited statements are rejected. Relocations are
reported additively as `relocated_sources` (original and verified current
line, source and owner) only when the live line actually moved. Every other
citation keeps its exact-line check; the validator never calls git at
runtime, there is no fuzzy needle search, and source lines are never padded
to preserve numbers.

## C035 admission and residual-resource retirement

`cn unit --suite w1 --config "$PWD/hardware/coral_nexus/configs/cs1_c2.yaml" --out "$EVIDENCE/unit"`
exercises the Python Group and the locked Verilated C ABI **unit** endpoint. The C035 tests run the
same conda interpreter read-only inside the builder: loading the builder's `.so` into an older host
glibc is not equivalent. No network, Python-package installation or system changes are required.
Each directed run retains `c035.json` with submitted frames, actual collected replies and final
parent-resource observations under the unit's pytest evidence directory.

Admission reports `WAIT_SLOT` for an unavailable Context slot and `WAIT_CONTROL_RESOURCE` for
an exhausted CTRL link or ticket table. A free, explicitly pinned Context does not consume
a ticket, R lease or L2 pin while the Group is waiting for CTRL credit.

For an external Tile, `TASK_PLAN` is not a commitment. Parent preparation takes an R lease, L2 access
pins and a participant reference on the already-reserved dispatch event. This reference is not a new
event slot or a compiler dependency. `TASK_COMMIT` obtains a local hold. An issued
`TASK_COMMIT_FINAL` cannot be withdrawn; only the matched `ACCEPTED` reply announces the Task.
Before that grant is issued, a held transaction is withdrawn by `TICKET_ROLLBACK`; reusing its
control slot requires the matching `COMPENSATED` reply. `CANCEL_TASK` remains a different operation.

The Tile re-checks the planned pool version against its live allocator at HOLD. If another
reservation or release invalidates that snapshot, the HOLD returns `STALE`, not `FAULT`.
The Group unwinds R, pins and the event reference. It retries the same Task with a fresh
transaction and the Tile's newer version only after both the compensation ACK and the matching
`RESOURCE_UPDATE`. Either channel can arrive first. A stale report's Arena generation describes
the physical slot's history; only `HOLD_READY` binds an allocation to the ticket.

`RESOURCE_UPDATE` supplies the Tile's allocation generation. `RETIRE_READY` plus that identity
permits `RETIRE` without waiting for parent R or input pins. A queued authorization is not a
handshake: parent cleanup requires `TASK_COMPLETION` after the physical grant. An input phase
releases only actual pure readers and only after all participants report it. A retired participant
can release its own remaining pins earlier. Neither action retires a root with a live Route, L2 view
or outstanding job.

`Simulator(..., boundary_ports={tile_id: port})` uses a concrete port instead of allocating a
`ComputeTile` at that physical ID. Without ports, admission and retirement remain on the local
Python path. These tests do not implement external dynamic L1 profile transitions, C036 gate wake,
C039 program installation or C040 oneTile execution; a unit stub is not CS1 evidence.

## C038 scalar kernel packages

From the repository root, with the pinned RV32 toolchain extracted:

```bash
H="$PWD/hardware/coral_nexus"
C2="$H/configs/cs1_c2.yaml"
E=$(mktemp -d)
bash "$H/scripts/cn.sh" package --binding "$H/kernels/bindings/scalar_ctl_v1.yaml" --config "$C2" --out "$E/package"
bash "$H/scripts/cn.sh" unit --suite w5 --config "$C2" --out "$E/w5"
bash "$H/scripts/cn.sh" unit --suite w7 --config "$C2" --out "$E/w7"
```

Use an empty package output directory. `A/` and `B/` contain separately linked `image.elf`,
`compiled_program.json` and `package.json`. Publication finishes with `slot_freeze.json`.
The sidecar is mandatory for scalar packages: omitting it at seal or load is `SLOT_FREEZE_MISMATCH`.
Pass it to `load_file(..., slot_freeze=freeze)` for each scalar package, then call
`pipeline_validator.package.slot_freeze.verify_slot_freeze(freeze, {"A": loaded_a, "B": loaded_b})`
before using the published index. Each package commits to the same measurements and carries its
own slot, program ID, entry, layout and image hash. A filename is not registration authority.
Package production neither installs an image nor executes a full Tile.

## C039 program installation

Rebuild with the C038 command above using the current protocol inputs. The v5 `attempt-002` archive
remains historical evidence; a v6 rebuild changes package provenance and therefore package hashes,
even when the executable bytes are unchanged. Use the matching release pins in the T58 scenario.
To exercise only host preparation and inspect the upload addresses and text digests:

```bash
python -m pipeline_validator.cosim.program_prepare \
  --scenario "$H/verification/scenarios/t58_cold_warm.yaml" \
  --package-root "$E/package" --config "$C2"
```

The scenario pins the two package hashes. Preparation runs the independent Loader and common freeze
check before registering either image. It seeds only the executable segment in the Python HBM source
region. The package hash identifies a fixed image; the install ACK measures the transferred **text**
instead (the two slot packages have different identities but identical instruction bytes).
The CLI exits after preparation. The W5 co-simulation uses `prepare_programs` **in process** so
PROGRAM pulls read the uploaded bytes in that same HBM instance. No HBM traffic belongs in `cn package`.

## C040a v6 launch binding

External admission requires an explicit `group.admission.register_launch(binding_id, role_id=...,
identity=..., descriptors=...)` after the image is registered in `group.program_table`. The identity is the loaded
package identity, not `ExecTileProgram.program_hash`. The descriptors are the Loader-verified package
launch table; admission also compares it with `execution_ir.launch_descriptors(role)`.

HOLD carries the compiled Frame reservation and stripe size. After HOLD_READY, Group resolves the
descriptor bindings against live L2 allocations (real size, generation and permissions), sends
TASK_BIND_DESC records and then TASK_BIND. FINAL waits for the matching accepted BIND receipt,
including for zero descriptors. A missing or rejected binding follows pre-FINAL compensation.
Descriptor binding IDs are task-local and resolve through the ticket's `memory_bindings`; they
are not raw addresses or recycled allocation names.

The updated unit endpoint remains a protocol fixture, not a Coral Core or instruction oracle.
Its BIND ACK neither installs code nor grants fetch authorization. C040a RTL and C040e oneTile
acceptance must be recorded separately from this protocol reopen.

## Offline seeds (C004)

- Inventory: `env/seed_targets.json` — every seed has URL/path + sha256 +
  license row in `env/notices.md`. `bazel_vendor_cache` is a `local-dir`
  seed whose sha256 is the tree digest of the **archived** copy.
- Directory seeds are archived by copying the tree and re-hashing it. In-tree
  relative symlinks are preserved (bazel uses them for interpreters and tool
  aliases); absolute or escaping links are dropped and listed under
  `dropped_links`, because they point at a producer-local path and would make
  the archive non-self-contained. A missing source or a digest mismatch is a
  hard failure that names the seed — the exporter never refills silently.
- Export into a fresh versioned directory (refuses a non-empty one):

  ```bash
  cn env export --out out/coral_nexus/C004/export-<stamp>
  ```

  Export reuses `out/coral_nexus/cache/seeds/`, verifies every sha256, and
  fails if any seed is missing or mismatched. Report: `export_manifest.json`.

### Offline rebuild proof (C004)

Rebuild the P0 targets with no network and empty build caches, using only the
exported vendor archive:

```bash
python3 hardware/coral_nexus/scripts/lib/sources_tool.py materialize \
  --lock hardware/coral_nexus/env/sources.lock --out out/coral_nexus/C004/offline/work
cn env offline-rebuild --export out/coral_nexus/C004/export-<stamp> \
  --work out/coral_nexus/C004/offline/work --out out/coral_nexus/C004/offline/rebuild
```

The probe runs `docker --network none`, asserts the bazel output root, disk
cache and repository cache are empty, re-verifies the archive digest, then
builds `-c opt`. It copies the two ELFs into `artifacts/` and records their
hashes; the G0 gate refuses an offline rebuild whose ELF bytes differ from the
recorded baseline (`offline_rebuild.matches_baseline`).

### Devcontainer proof (C004)

```bash
cn env devcontainer-probe --out out/coral_nexus/C004/devcontainer
```

Launches the container through `@devcontainers/cli` (fresh, from the current
JSON), then probes the non-root user, tool versions, the `/workspace` mount
and a real `bazel build` inside it. A static JSON check is not acceptance:
when the CLI is missing the command records a blocker and exits 3.

## Gates (C007 / C008)

```bash
cn gate --stage G0 --out out/coral_nexus/C007/gate
```

G0 verifies five evidence sets (`sources_verify`, `environment_verify`,
`seed_export`, `baseline_run`, `bf16_baseline`) against
**`verification/expected_evidence.json`** — a committed pin holding the
sha256 of every required report _and_ artifact plus the expected verdict.
The pin is the root of trust: re-hashing against a manifest rebuilt from
the same directory proves nothing, and a directory containing only
`{"pass": true}` fails. A missing or incomplete pin fails closed
(`pin.present` / `pin.coverage`).

Exit codes: `0` pass, `1` evidence mismatch, `2` usage, `4` stage not
implemented. `--evidence-index DIR` and `--pin FILE` override the
defaults (used by the negative tests in
`verification/contracts/test_g0_gate.py`).

### Refreshing the pin

After a legitimate re-run of any evidence producer, the recorded hashes
change and the gate fails until the pin is updated **in a reviewed
commit**:

```bash
cn gate --stage G0 --out out/coral_nexus/C007/gate            # see which hashes moved
python3 hardware/coral_nexus/verification/gates.py \
  --evidence-index out/coral_nexus/C007/evidence_index \
  --pin hardware/coral_nexus/verification/expected_evidence.json --write-pin
```

Never refresh the pin merely to make a red gate green: an unchanged
verdict with changed bytes means the producer changed, and that is a
review event.

## CN-G1 gate and the capacity decisions (C020)

`cn gate --stage G1 --out <dir>` re-runs every producer validator (C009-C016), re-renders every generated
artifact, checks the measured resource record and verifies the joint seal. Exit codes: 11 contracts,
12 codec artifacts, 13 CSR bindings, 14 open capacity budget, 15 measured resources, 16 targets, 17 seal,
18 gate spec drift.

Two capacities have no derivable bound and are therefore **decisions**, recorded in
`configs/w4_capacity_decisions.yaml` (read by `freeze_check.open_budgets`, sealed by hash):

- `per_ctx_outstanding_credit_cap`: per-Context CreditManager ceiling, in entries.
- `response_record_budget`: waiter response records per MSHR refill entry, in entries.

A budget is closed only when `value` is a positive integer in `entries` and `decided_by`, `rationale` and
`evidence` are non-empty (for the response budget the rationale must say the hardware stalls when full).
`null`, 0, a bool, a float or a blank field keeps it open. Recording a decision does not edit
`w4_memory_constraints.yaml`: both stay `derivable: false` there. After filling the file: run
`python hardware/coral_nexus/protocol/freeze_check.py seal`, then `cn gate --stage G1`. Changing a recorded
value later changes the file hash, so the seal stops verifying until `seal --bump`.

## Devcontainer

`.devcontainer/coral_nexus/devcontainer.json` builds the same locked image
(same Dockerfile, same digest) and runs as the non-root `builder` user with
the repository mounted; it mounts no docker socket and adds no privileges.
Static policy violations (privileged, socket mount, `build` section) are
rejected by `test_environment.py`.

## Upgrade path

1. Change the pin/hash in the relevant lock (`sources.lock`,
   `tools.lock`, `image.lock`, `seed_targets.json`); add/adjust the
   notices.md row in the same commit.
2. Rebuild the image and rerun `cn env verify`; re-materialize work roots
   and rerun affected suites — old PASS never carries over.
3. Bazel vendor seeds: after a green in-container build, refresh
   `bazel_vendor_cache` in `seed_targets.json` and re-export; offline
   rebuild verification is C073's exec-repro gate.

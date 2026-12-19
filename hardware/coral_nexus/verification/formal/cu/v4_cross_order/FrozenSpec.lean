import SpecIR.Machine

/- V4-10 frozen observational specification for one (candidate, other) cross-path
   scalar <-> vector ordering pair inside the same Context.
   - Started multi-compound accesses (`cand_started_i = 1`) always drain and are
     never blocked.
   - Read-after-Read (`cand_write_i = 0 ∧ other_write_i = 0`) and disjoint bytes
     (`overlap_i = 0`) always advance.
   - Age order is strict 32-bit half-space modular distance:
     `other` is strictly older than `cand` iff `1 ≤ (cand_seq - other_seq) mod 2^32 < 2^31`. -/
namespace SpecIR.Gen

structure In where
  cand_live_i : Nat
  cand_started_i : Nat
  cand_write_i : Nat
  cand_gen_i : Nat
  cand_seq_i : Nat
  other_live_i : Nat
  other_write_i : Nat
  other_gen_i : Nat
  other_seq_i : Nat
  overlap_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("cand_live_i", Val.mk 1 i.cand_live_i),
   ("cand_started_i", Val.mk 1 i.cand_started_i),
   ("cand_write_i", Val.mk 1 i.cand_write_i),
   ("cand_gen_i", Val.mk 16 i.cand_gen_i),
   ("cand_seq_i", Val.mk 32 i.cand_seq_i),
   ("other_live_i", Val.mk 1 i.other_live_i),
   ("other_write_i", Val.mk 1 i.other_write_i),
   ("other_gen_i", Val.mk 16 i.other_gen_i),
   ("other_seq_i", Val.mk 32 i.other_seq_i),
   ("overlap_i", Val.mk 1 i.overlap_i)]

def suite : List (List In) := []

def modDiff32 (candSeq otherSeq : Nat) : Nat :=
  (candSeq % 2^32 + 2^32 - otherSeq % 2^32) % 2^32

def older32 (otherSeq candSeq : Nat) : Prop :=
  let d := modDiff32 candSeq otherSeq
  d ≠ 0 ∧ d < 2^31

instance (otherSeq candSeq : Nat) : Decidable (older32 otherSeq candSeq) := by
  unfold older32; infer_instance

def blocked (i : In) : Prop :=
  i.cand_live_i % 2 = 1 ∧
  i.cand_started_i % 2 = 0 ∧
  i.other_live_i % 2 = 1 ∧
  i.cand_gen_i % 2^16 = i.other_gen_i % 2^16 ∧
  older32 i.other_seq_i i.cand_seq_i ∧
  (i.cand_write_i % 2 = 1 ∨ i.other_write_i % 2 = 1) ∧
  i.overlap_i % 2 = 1

instance (i : In) : Decidable (blocked i) := by
  unfold blocked; infer_instance

def observe (i : In) : List (String × Val) :=
  [("block_o", Val.mk 1 (decide (blocked i)).toNat)]

def spec : Design Unit In :=
  {name := "cu_v4_cross_order_gate", renderIn,
   machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}

end SpecIR.Gen

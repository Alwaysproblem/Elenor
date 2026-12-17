import Std

/-!
# Frozen Specification for T043 V2 Grouped Schedule (`cn_cu_grouped_progress/v0`)

Frozen before software implementation (Step 1 / Commit 1) and designed to be
instantiated on full unrolled V2-L and V2-X ELF traces in Step 3.

Five frozen propositions:
1. `LiveGroupsDisjoint`: at every step, all live unconsumed register groups
   are well-formed, disjoint from the persistent `+0` group, and pairwise
   disjoint across full register width (both lower and upper halves of `m2`).
2. `ReuseAfterLastConsume`: every value is defined at most once, consumed at
   most once strictly after definition, never overwrites `+0`, and any later
   write overlapping a prior group occurs strictly after that group's
   consumption (`t_use < t_w`). Plus per-stripe six-class pairwise disjointness.
3. `BackedgeClean`: at round exit / loop backedge, no unconsumed stripe or
   PAIR input value remains live (only persistent read-only `+0` survives).
   Also `repeat_round_safe` lifts any single-round proof to `k` loop iterations.
4. `stripe_y_bijection`: exact 16-byte byte-address bijection for C `[8192, 9728)`
   and Y `[6144, 7680)`, disjointness from A/B `[0, 6144)` and scratch
   `[10240, 12288)`, plus bijectivity of the V2 96-stripe and 48-TK2 partitions.
5. `bf16_zext_sll16_equiv`: for every `b : BitVec 16` (all 65,536 bit patterns),
   `(BitVec.zeroExtend 32 b) <<< 16 = b ++ 0#16`, preserving upper/lower halves
   and injectivity. Zero FP exceptions/canonicalization is an ISA-level
   property independently cross-checked by T038's `rvv_widen.py`.

Kernel-only tactics (`ext`, `simp`, `omega`, `decide`, `rfl`, `rcases`):
zero `sorry`, zero `native_decide`, zero `bv_decide`.
-/

namespace GroupedSchedule

/-! ## 1. Register Groups and Full-Width Disjointness -/

structure RegGroup where
  base : Nat
  width : Nat
  deriving DecidableEq, Repr

def validGroup (g : RegGroup) : Prop :=
  g.width > 0 ∧ g.base % g.width = 0 ∧ g.base + g.width ≤ 32

def validGroupB (g : RegGroup) : Bool :=
  decide (g.width > 0) && decide (g.base % g.width = 0) && decide (g.base + g.width ≤ 32)

theorem validGroupB_iff (g : RegGroup) : validGroupB g = true ↔ validGroup g := by
  simp [validGroupB, validGroup, and_assoc]

theorem validGroup_of_B {g : RegGroup} (h : validGroupB g = true) : validGroup g :=
  (validGroupB_iff g).mp h

def occupies (g : RegGroup) (r : Nat) : Prop :=
  g.base ≤ r ∧ r < g.base + g.width

def disjoint (a b : RegGroup) : Prop :=
  ∀ r, ¬(occupies a r ∧ occupies b r)

def disjointB (a b : RegGroup) : Bool :=
  decide (a.base + a.width ≤ b.base) || decide (b.base + b.width ≤ a.base)

theorem disjointB_iff (a b : RegGroup) (ha : a.width > 0) (hb : b.width > 0) :
    disjointB a b = true ↔ disjoint a b := by
  constructor
  · intro h r ⟨⟨h1, h2⟩, ⟨h3, h4⟩⟩
    simp [disjointB] at h
    omega
  · intro h
    simp only [disjointB, Bool.or_eq_true, decide_eq_true_eq]
    by_cases h1 : a.base + a.width ≤ b.base
    · exact Or.inl h1
    · by_cases h2 : b.base + b.width ≤ a.base
      · exact Or.inr h2
      · exfalso
        exact h (max a.base b.base)
          ⟨⟨Nat.le_max_left _ _, by omega⟩, ⟨Nat.le_max_right _ _, by omega⟩⟩

theorem disjoint_symm {a b : RegGroup} (h : disjoint a b) : disjoint b a :=
  fun r ⟨hb, ha⟩ => h r ⟨ha, hb⟩

theorem disjoint_of_disjointB {a b : RegGroup} (h : disjointB a b = true) : disjoint a b := by
  intro r ⟨⟨h1, h2⟩, ⟨h3, h4⟩⟩
  simp [disjointB] at h
  omega

def StripeSixClassesDisjoint (c z w m n zero : RegGroup) : Prop :=
  validGroup c ∧ validGroup z ∧ validGroup w ∧ validGroup m ∧ validGroup n ∧ validGroup zero ∧
  disjoint c z ∧ disjoint c w ∧ disjoint c m ∧ disjoint c n ∧ disjoint c zero ∧
  disjoint z w ∧ disjoint z m ∧ disjoint z n ∧ disjoint z zero ∧
  disjoint w m ∧ disjoint w n ∧ disjoint w zero ∧
  disjoint m n ∧ disjoint m zero ∧
  disjoint n zero

/-! ## 2. General Step Trace Model (Reusable for Full Unrolled ELF Traces) -/

abbrev ValId := Nat

structure Step where
  reads : List (ValId × RegGroup)
  persistentReads : List RegGroup
  writes : List (ValId × RegGroup)
  deriving DecidableEq, Repr

def removeById (id : ValId) : List (ValId × RegGroup) → List (ValId × RegGroup)
  | [] => []
  | (k, g) :: rest => if k == id then rest else (k, g) :: removeById id rest

def applyReads (live : List (ValId × RegGroup)) (reads : List (ValId × RegGroup)) :
    List (ValId × RegGroup) :=
  reads.foldl (fun acc p => removeById p.1 acc) live

def stepLive (live : List (ValId × RegGroup)) (s : Step) : List (ValId × RegGroup) :=
  applyReads live s.reads ++ s.writes

def liveAt (steps : List Step) (t : Nat) : List (ValId × RegGroup) :=
  (steps.take t).foldl stepLive []

def defAt (steps : List Step) (t : Nat) (id : ValId) (g : RegGroup) : Prop :=
  ∃ s, steps[t]? = some s ∧ (id, g) ∈ s.writes

def useAt (steps : List Step) (t : Nat) (id : ValId) (g : RegGroup) : Prop :=
  ∃ s, steps[t]? = some s ∧ (id, g) ∈ s.reads

def LiveGroupsDisjoint (zero : RegGroup) (steps : List Step) : Prop :=
  validGroup zero ∧
  ∀ t, t ≤ steps.length →
    (∀ id g, (id, g) ∈ liveAt steps t → validGroup g ∧ disjoint g zero) ∧
    (liveAt steps t).Pairwise (fun a b => a.1 ≠ b.1 ∧ disjoint a.2 b.2)

def ReuseAfterLastConsume (zero : RegGroup) (steps : List Step) : Prop :=
  (∀ t1 t2 id g1 g2, defAt steps t1 id g1 → defAt steps t2 id g2 → t1 = t2 ∧ g1 = g2) ∧
  (∀ t1 t2 id g1 g2, useAt steps t1 id g1 → useAt steps t2 id g2 → t1 = t2 ∧ g1 = g2) ∧
  (∀ t_u id g, useAt steps t_u id g → ∃ t_d, t_d < t_u ∧ defAt steps t_d id g) ∧
  (∀ (t : Nat) (s : Step) p, steps[t]? = some s → p ∈ s.persistentReads → p = zero) ∧
  (∀ t id g, defAt steps t id g → validGroup g ∧ disjoint g zero) ∧
  (∀ t_d t_w id1 g1 id2 g2,
    t_d < t_w → defAt steps t_d id1 g1 → defAt steps t_w id2 g2 → ¬ disjoint g1 g2 →
    ∃ t_u, t_d < t_u ∧ t_u < t_w ∧ useAt steps t_u id1 g1)

def BackedgeClean (steps : List Step) : Prop :=
  liveAt steps steps.length = []

/-! ## 3. Computable Verifier and Soundness Proof -/

def checkReads (live : List (ValId × RegGroup)) :
    List (ValId × RegGroup) → Option (List (ValId × RegGroup))
  | [] => some live
  | (id, g) :: rest =>
    if live.contains (id, g) then
      checkReads (removeById id live) rest
    else
      none

def checkWrites (zero : RegGroup) (seen : List ValId) (preLive : List (ValId × RegGroup))
    (curLive : List (ValId × RegGroup)) :
    List (ValId × RegGroup) → Option (List ValId × List (ValId × RegGroup))
  | [] => some (seen, curLive)
  | (id, g) :: rest =>
    if validGroupB g &&
       !seen.contains id &&
       disjointB g zero &&
       preLive.all (fun p => disjointB g p.2) &&
       curLive.all (fun p => p.1 != id && disjointB g p.2) then
      checkWrites zero (id :: seen) preLive (curLive ++ [(id, g)]) rest
    else
      none

def checkStep (zero : RegGroup) (seen : List ValId) (live : List (ValId × RegGroup)) (s : Step) :
    Option (List ValId × List (ValId × RegGroup)) :=
  if s.persistentReads.all (fun p => p == zero) then
    match checkReads live s.reads with
    | none => none
    | some afterReads => checkWrites zero seen live afterReads s.writes
  else
    none

def checkSteps (zero : RegGroup) (seen : List ValId) (live : List (ValId × RegGroup)) :
    List Step → Option (List ValId × List (ValId × RegGroup))
  | [] => some (seen, live)
  | s :: rest =>
    match checkStep zero seen live s with
    | none => none
    | some (seen', live') => checkSteps zero seen' live' rest

def checkTrace (zero : RegGroup) (steps : List Step) : Bool :=
  if validGroupB zero then
    match checkSteps zero [] [] steps with
    | some (_, []) => true
    | _ => false
  else
    false

/-! ### Helper Lemmas for Soundness -/

private theorem mem_removeById_of_ne {id k : ValId} {g : RegGroup} {l : List (ValId × RegGroup)}
    (hmem : (k, g) ∈ l) (hne : k ≠ id) : (k, g) ∈ removeById id l := by
  induction l with
  | nil => cases hmem
  | cons hd tl ih =>
    rcases hd with ⟨a, b⟩
    simp only [removeById]
    cases hmem with
    | head =>
      have hbeq : (k == id) = false := beq_false_of_ne hne
      simp only [hbeq, Bool.false_eq_true, ↓reduceIte]
      exact List.mem_cons_self
    | tail _ htl =>
      by_cases hka : a = id
      · simp only [hka, beq_self_eq_true, ↓reduceIte]
        exact htl
      · have hbeq : (a == id) = false := beq_false_of_ne hka
        simp only [hbeq, Bool.false_eq_true, ↓reduceIte]
        exact List.mem_cons_of_mem _ (ih htl)

private theorem removeById_sublist (id : ValId) (l : List (ValId × RegGroup)) :
    (removeById id l).Sublist l := by
  induction l with
  | nil => exact List.Sublist.slnil
  | cons hd tl ih =>
    rcases hd with ⟨a, b⟩
    simp only [removeById]
    by_cases h : a = id
    · simp only [h, beq_self_eq_true, ↓reduceIte]
      exact List.Sublist.cons _ (List.Sublist.refl tl)
    · have hbeq : (a == id) = false := beq_false_of_ne h
      simp only [hbeq, Bool.false_eq_true, ↓reduceIte]
      exact List.Sublist.cons₂ _ ih

private theorem mem_of_mem_removeById {id k : ValId} {g : RegGroup} {l : List (ValId × RegGroup)}
    (h : (k, g) ∈ removeById id l) : (k, g) ∈ l :=
  (removeById_sublist id l).subset h

private theorem not_mem_removeById_of_nodup_fst {id : ValId} {g : RegGroup}
    {l : List (ValId × RegGroup)}
    (hpair : l.Pairwise (fun a b => a.1 ≠ b.1 ∧ disjoint a.2 b.2)) :
    (id, g) ∉ removeById id l := by
  induction l with
  | nil => simp [removeById]
  | cons hd tl ih =>
    rcases hd with ⟨a, b⟩
    rw [List.pairwise_cons] at hpair
    rcases hpair with ⟨hall, htl⟩
    simp only [removeById]
    by_cases h : a = id
    · simp only [h, beq_self_eq_true, ↓reduceIte]
      intro hmem
      exact (hall (id, g) hmem).1 h
    · have hbeq : (a == id) = false := beq_false_of_ne h
      simp only [hbeq, Bool.false_eq_true, ↓reduceIte]
      intro hmem
      cases hmem with
      | head => exact h rfl
      | tail _ hmem' => exact ih htl hmem'

private theorem checkReads_eq_applyReads {live : List (ValId × RegGroup)}
    {reads : List (ValId × RegGroup)} {out : List (ValId × RegGroup)}
    (h : checkReads live reads = some out) :
    out = applyReads live reads := by
  induction reads generalizing live with
  | nil =>
    simp [checkReads, applyReads] at h ⊢
    exact h.symm
  | cons p rest ih =>
    rcases p with ⟨id, g⟩
    simp only [checkReads] at h
    split at h
    · simp only [applyReads, List.foldl_cons]
      exact ih h
    · cases h

private theorem checkReads_sublist {live reads out : List (ValId × RegGroup)}
    (h : checkReads live reads = some out) : out.Sublist live := by
  induction reads generalizing live with
  | nil =>
    simp [checkReads] at h
    subst h
    exact List.Sublist.refl _
  | cons p rest ih =>
    rcases p with ⟨id, g⟩
    simp only [checkReads] at h
    split at h
    · exact (ih h).trans (removeById_sublist id live)
    · cases h

private theorem checkReads_mem_and_nodup {live reads out : List (ValId × RegGroup)}
    (hpair : live.Pairwise (fun a b => a.1 ≠ b.1 ∧ disjoint a.2 b.2))
    (h : checkReads live reads = some out) :
    (∀ p, p ∈ reads → p ∈ live) ∧
    reads.Pairwise (fun a b => a.1 ≠ b.1) ∧
    (∀ id g, (id, g) ∈ live → ((id, g) ∈ out ↔ ∀ g', (id, g') ∉ reads)) := by
  induction reads generalizing live with
  | nil =>
    simp [checkReads] at h
    subst h
    refine ⟨?_, List.Pairwise.nil, ?_⟩
    · intro p hp; cases hp
    · intro id g hmem; simp [hmem]
  | cons p rest ih =>
    rcases p with ⟨id0, g0⟩
    simp only [checkReads] at h
    split at h
    · rename_i hcont
      have hmem0 : (id0, g0) ∈ live := List.elem_iff.mp hcont
      have hsub := removeById_sublist id0 live
      have hpair' : (removeById id0 live).Pairwise (fun a b => a.1 ≠ b.1 ∧ disjoint a.2 b.2) :=
        hpair.sublist hsub
      obtain ⟨hrest_mem, hrest_pw, hrest_iff⟩ := ih hpair' h
      refine ⟨?_, ?_, ?_⟩
      · intro q hq
        cases hq with
        | head => exact hmem0
        | tail _ htl => exact mem_of_mem_removeById (hrest_mem q htl)
      · rw [List.pairwise_cons]
        refine ⟨?_, hrest_pw⟩
        intro q hq heq
        have hq_rem : q ∈ removeById id0 live := hrest_mem q hq
        rcases q with ⟨qid, qg⟩
        simp only at heq
        subst heq
        exact not_mem_removeById_of_nodup_fst hpair hq_rem
      · intro id g hmem
        by_cases hid : id = id0
        · subst hid
          constructor
          · intro hout
            have hrem : (id, g) ∈ removeById id live := (checkReads_sublist h).subset hout
            exact False.elim (not_mem_removeById_of_nodup_fst hpair hrem)
          · intro hnot
            exact False.elim (hnot g0 List.mem_cons_self)
        · have hmem_rem : (id, g) ∈ removeById id0 live := mem_removeById_of_ne hmem hid
          rw [hrest_iff id g hmem_rem]
          constructor
          · intro hnot g' hmem'
            cases hmem' with
            | head => exact hid rfl
            | tail _ htl => exact hnot g' htl
          · intro hnot g' hmem'
            exact hnot g' (List.mem_cons_of_mem _ hmem')
    · cases h

private theorem checkWrites_props {zero : RegGroup} {seen seen' : List ValId}
    {preLive curLive live' writes : List (ValId × RegGroup)}
    (hcur_valid : ∀ id g, (id, g) ∈ curLive → validGroup g ∧ disjoint g zero)
    (hcur_pw : curLive.Pairwise (fun a b => a.1 ≠ b.1 ∧ disjoint a.2 b.2))
    (h : checkWrites zero seen preLive curLive writes = some (seen', live')) :
    live' = curLive ++ writes ∧
    (∀ id, id ∈ seen' ↔ id ∈ seen ∨ ∃ g, (id, g) ∈ writes) ∧
    (∀ id g, (id, g) ∈ writes →
      validGroup g ∧ disjoint g zero ∧ id ∉ seen ∧
      (∀ p, p ∈ preLive → disjoint g p.2)) ∧
    writes.Pairwise (fun a b => a.1 ≠ b.1 ∧ disjoint a.2 b.2) ∧
    (∀ id g, (id, g) ∈ live' → validGroup g ∧ disjoint g zero) ∧
    live'.Pairwise (fun a b => a.1 ≠ b.1 ∧ disjoint a.2 b.2) := by
  induction writes generalizing seen curLive with
  | nil =>
    simp [checkWrites] at h
    rcases h with ⟨rfl, rfl⟩
    refine ⟨by simp, ?_, ?_, List.Pairwise.nil, hcur_valid, hcur_pw⟩
    · intro id; simp
    · intro id g hm; cases hm
  | cons p rest ih =>
    rcases p with ⟨id0, g0⟩
    simp only [checkWrites] at h
    split at h
    · rename_i hcond
      simp only [Bool.and_eq_true, Bool.not_eq_true', List.all_eq_true, bne_iff_ne] at hcond
      rcases hcond with ⟨⟨⟨⟨hgv, hnotseen⟩, hdz⟩, hpre⟩, hcur⟩
      have hgv' : validGroup g0 := (validGroupB_iff g0).mp hgv
      have hdz' : disjoint g0 zero := disjoint_of_disjointB hdz
      have hnotseen' : id0 ∉ seen := by
        intro hm
        have helem : seen.contains id0 = true := List.elem_iff.mpr hm
        rw [helem] at hnotseen
        cases hnotseen
      have hpre' : ∀ q, q ∈ preLive → disjoint g0 q.2 :=
        fun q hq => disjoint_of_disjointB (hpre q hq)
      have hcur_valid' : ∀ id g, (id, g) ∈ curLive ++ [(id0, g0)] → validGroup g ∧ disjoint g zero := by
        intro id g hm
        rw [List.mem_append] at hm
        rcases hm with hm | hm
        · exact hcur_valid id g hm
        · simp at hm
          rcases hm with ⟨rfl, rfl⟩
          exact ⟨hgv', hdz'⟩
      have hcur_pw' : (curLive ++ [(id0, g0)]).Pairwise (fun a b => a.1 ≠ b.1 ∧ disjoint a.2 b.2) := by
        rw [List.pairwise_append]
        refine ⟨hcur_pw, List.pairwise_singleton _ _, ?_⟩
        intro a ha b hb
        simp at hb
        subst hb
        have hc := hcur a ha
        exact ⟨hc.1, disjoint_symm (disjoint_of_disjointB hc.2)⟩
      obtain ⟨hlive, hseen, hrest_w, hrest_pw, hlive_v, hlive_pw⟩ := ih hcur_valid' hcur_pw' h
      refine ⟨?_, ?_, ?_, ?_, hlive_v, hlive_pw⟩
      · rw [hlive, List.append_assoc]; rfl
      · intro id
        rw [hseen]
        constructor
        · intro hmem
          rcases hmem with hs | ⟨g, hg⟩
          · cases hs with
            | head => exact Or.inr ⟨g0, List.mem_cons_self⟩
            | tail _ htl => exact Or.inl htl
          · exact Or.inr ⟨g, List.mem_cons_of_mem _ hg⟩
        · intro hmem
          rcases hmem with hs | ⟨g, hg⟩
          · exact Or.inl (List.mem_cons_of_mem _ hs)
          · cases hg with
            | head => exact Or.inl List.mem_cons_self
            | tail _ htl => exact Or.inr ⟨g, htl⟩
      · intro id g hm
        cases hm with
        | head => exact ⟨hgv', hdz', hnotseen', hpre'⟩
        | tail _ htl =>
          obtain ⟨hv, hdj, hns, hpr⟩ := hrest_w id g htl
          exact ⟨hv, hdj, fun hs => hns (List.mem_cons_of_mem _ hs), hpr⟩
      · rw [List.pairwise_cons]
        refine ⟨?_, hrest_pw⟩
        intro q hq
        have hpw_mem : (id0, g0) ∈ curLive ++ [(id0, g0)] := by simp
        have hpw_all := hlive_pw
        rw [hlive, List.pairwise_append] at hpw_all
        exact hpw_all.2.2 (id0, g0) hpw_mem q hq
    · cases h

private structure Inv (zero : RegGroup) (seen : List ValId) (live : List (ValId × RegGroup))
    (pref : List Step) : Prop where
  seen_iff : ∀ id, id ∈ seen ↔ ∃ t g, defAt pref t id g
  live_eq : live = liveAt pref pref.length
  live_valid : ∀ id g, (id, g) ∈ live → validGroup g ∧ disjoint g zero
  live_pw : live.Pairwise (fun a b => a.1 ≠ b.1 ∧ disjoint a.2 b.2)
  live_def_unconsumed : ∀ id g,
    (id, g) ∈ live ↔
      (∃ t_d, defAt pref t_d id g ∧ ∀ t_u g', ¬ useAt pref t_u id g')
  live_prefix : ∀ t, t ≤ pref.length →
    (∀ id g, (id, g) ∈ liveAt pref t → validGroup g ∧ disjoint g zero) ∧
    (liveAt pref t).Pairwise (fun a b => a.1 ≠ b.1 ∧ disjoint a.2 b.2)
  reuse : ReuseAfterLastConsume zero pref

private theorem liveAt_append_le (pref : List Step) (s : Step) {t : Nat} (ht : t ≤ pref.length) :
    liveAt (pref ++ [s]) t = liveAt pref t := by
  simp [liveAt, List.take_append_of_le_length ht]

private theorem liveAt_snoc (pref : List Step) (s : Step) :
    liveAt (pref ++ [s]) (pref.length + 1) = stepLive (liveAt pref pref.length) s := by
  have hlen : (pref ++ [s]).length = pref.length + 1 := by simp
  simp only [liveAt, ← hlen, List.take_length, List.foldl_append, List.foldl_cons, List.foldl_nil]

private theorem defAt_snoc_iff {pref : List Step} {s : Step} {t : Nat} {id : ValId} {g : RegGroup} :
    defAt (pref ++ [s]) t id g ↔
      (t < pref.length ∧ defAt pref t id g) ∨ (t = pref.length ∧ (id, g) ∈ s.writes) := by
  unfold defAt
  constructor
  · rintro ⟨s', hs', hm⟩
    by_cases ht : t < pref.length
    · rw [List.getElem?_append_left ht] at hs'
      exact Or.inl ⟨ht, s', hs', hm⟩
    · by_cases hteq : t = pref.length
      · subst hteq
        rw [List.getElem?_append_right (Nat.le_refl _)] at hs'
        simp at hs'
        subst hs'
        exact Or.inr ⟨rfl, hm⟩
      · have hgt : (pref ++ [s]).length ≤ t := by simp; omega
        rw [List.getElem?_eq_none hgt] at hs'
        cases hs'
  · rintro (⟨ht, s', hs', hm⟩ | ⟨rfl, hm⟩)
    · exact ⟨s', by rw [List.getElem?_append_left ht]; exact hs', hm⟩
    · exact ⟨s, by rw [List.getElem?_append_right (Nat.le_refl _)]; simp, hm⟩

private theorem useAt_snoc_iff {pref : List Step} {s : Step} {t : Nat} {id : ValId} {g : RegGroup} :
    useAt (pref ++ [s]) t id g ↔
      (t < pref.length ∧ useAt pref t id g) ∨ (t = pref.length ∧ (id, g) ∈ s.reads) := by
  unfold useAt
  constructor
  · rintro ⟨s', hs', hm⟩
    by_cases ht : t < pref.length
    · rw [List.getElem?_append_left ht] at hs'
      exact Or.inl ⟨ht, s', hs', hm⟩
    · by_cases hteq : t = pref.length
      · subst hteq
        rw [List.getElem?_append_right (Nat.le_refl _)] at hs'
        simp at hs'
        subst hs'
        exact Or.inr ⟨rfl, hm⟩
      · have hgt : (pref ++ [s]).length ≤ t := by simp; omega
        rw [List.getElem?_eq_none hgt] at hs'
        cases hs'
  · rintro (⟨ht, s', hs', hm⟩ | ⟨rfl, hm⟩)
    · exact ⟨s', by rw [List.getElem?_append_left ht]; exact hs', hm⟩
    · exact ⟨s, by rw [List.getElem?_append_right (Nat.le_refl _)]; simp, hm⟩

private theorem defAt_lt_length {pref : List Step} {t : Nat} {id : ValId} {g : RegGroup}
    (h : defAt pref t id g) : t < pref.length := by
  rcases h with ⟨s, hs, _⟩
  exact (List.getElem?_eq_some_iff.mp hs).1

private theorem useAt_lt_length {pref : List Step} {t : Nat} {id : ValId} {g : RegGroup}
    (h : useAt pref t id g) : t < pref.length := by
  rcases h with ⟨s, hs, _⟩
  exact (List.getElem?_eq_some_iff.mp hs).1

private theorem pairwise_nodup_same_id {l : List (ValId × RegGroup)} {id : ValId} {g1 g2 : RegGroup}
    (hpw : l.Pairwise (fun a b => a.1 ≠ b.1))
    (h1 : (id, g1) ∈ l) (h2 : (id, g2) ∈ l) : g1 = g2 := by
  induction l with
  | nil => cases h1
  | cons hd tl ih =>
    rw [List.pairwise_cons] at hpw
    cases h1 with
    | head =>
      cases h2 with
      | head => rfl
      | tail _ h2' => exact False.elim (hpw.1 _ h2' rfl)
    | tail _ h1' =>
      cases h2 with
      | head => exact False.elim (hpw.1 _ h1' rfl)
      | tail _ h2' => exact ih hpw.2 h1' h2'

private theorem inv_step {zero : RegGroup} {seen seen' : List ValId}
    {live live' : List (ValId × RegGroup)} {pref : List Step} {s : Step}
    (hinv : Inv zero seen live pref)
    (hstep : checkStep zero seen live s = some (seen', live')) :
    Inv zero seen' live' (pref ++ [s]) := by
  simp only [checkStep] at hstep
  split at hstep
  · rename_i hpers
    cases hcr : checkReads live s.reads with
    | none => rw [hcr] at hstep; cases hstep
    | some afterReads =>
      rw [hcr] at hstep
      have hpers' : ∀ p, p ∈ s.persistentReads → p = zero := by
        intro p hp
        simp only [List.all_eq_true, beq_iff_eq] at hpers
        exact hpers p hp
      have har_eq : afterReads = applyReads live s.reads := checkReads_eq_applyReads hcr
      have har_sub : afterReads.Sublist live := checkReads_sublist hcr
      have har_valid : ∀ id g, (id, g) ∈ afterReads → validGroup g ∧ disjoint g zero :=
        fun id g hm => hinv.live_valid id g (har_sub.subset hm)
      have har_pw : afterReads.Pairwise (fun a b => a.1 ≠ b.1 ∧ disjoint a.2 b.2) :=
        hinv.live_pw.sublist har_sub
      obtain ⟨hr_mem, hr_pw, hr_iff⟩ := checkReads_mem_and_nodup hinv.live_pw hcr
      obtain ⟨hlive_eq, hseen_iff, hw_props, hw_pw, hlive_v, hlive_pw⟩ :=
        checkWrites_props har_valid har_pw hstep
      have hlive_at : live' = liveAt (pref ++ [s]) (pref ++ [s]).length := by
        simp only [List.length_append, List.length_singleton, liveAt_snoc, stepLive]
        rw [hlive_eq, har_eq, hinv.live_eq]
      obtain ⟨hdef_uniq, huse_uniq, huse_def, hpers_old, hdef_valid, hreuse_old⟩ := hinv.reuse
      have hwrite_not_old : ∀ id g, (id, g) ∈ s.writes → ∀ t g', ¬ defAt pref t id g' := by
        intro id g hm t g' hd
        have hns := (hw_props id g hm).2.2.1
        exact hns ((hinv.seen_iff id).mpr ⟨t, g', hd⟩)
      have hwrite_not_read : ∀ id g, (id, g) ∈ s.writes → ∀ g', (id, g') ∉ s.reads := by
        intro id g hm g' hr
        have hml : (id, g') ∈ live := hr_mem (id, g') hr
        obtain ⟨t_d, hd, _⟩ := (hinv.live_def_unconsumed id g').mp hml
        exact hwrite_not_old id g hm t_d g' hd
      have hw_pw_id : s.writes.Pairwise (fun a b => a.1 ≠ b.1) :=
        hw_pw.imp (fun h => h.1)
      refine
        { seen_iff := ?_
          live_eq := hlive_at
          live_valid := hlive_v
          live_pw := hlive_pw
          live_def_unconsumed := ?_
          live_prefix := ?_
          reuse := ?_ }
      · intro id
        rw [hseen_iff, hinv.seen_iff]
        constructor
        · rintro (⟨t, g, hd⟩ | ⟨g, hg⟩)
          · exact ⟨t, g, defAt_snoc_iff.mpr (Or.inl ⟨defAt_lt_length hd, hd⟩)⟩
          · exact ⟨pref.length, g, defAt_snoc_iff.mpr (Or.inr ⟨rfl, hg⟩)⟩
        · rintro ⟨t, g, hd⟩
          rcases defAt_snoc_iff.mp hd with ⟨_, hd'⟩ | ⟨_, hg⟩
          · exact Or.inl ⟨t, g, hd'⟩
          · exact Or.inr ⟨g, hg⟩
      · intro id g
        rw [hlive_eq, List.mem_append]
        constructor
        · rintro (har | hw)
          · have hml : (id, g) ∈ live := har_sub.subset har
            obtain ⟨t_d, hd, hnu⟩ := (hinv.live_def_unconsumed id g).mp hml
            have hnotr : ∀ g', (id, g') ∉ s.reads := (hr_iff id g hml).mp har
            refine ⟨t_d, defAt_snoc_iff.mpr (Or.inl ⟨defAt_lt_length hd, hd⟩), ?_⟩
            intro t_u g' hu
            rcases useAt_snoc_iff.mp hu with ⟨_, hu'⟩ | ⟨_, hr⟩
            · exact hnu t_u g' hu'
            · exact hnotr g' hr
          · refine ⟨pref.length, defAt_snoc_iff.mpr (Or.inr ⟨rfl, hw⟩), ?_⟩
            intro t_u g' hu
            rcases useAt_snoc_iff.mp hu with ⟨_, hu'⟩ | ⟨_, hr⟩
            · obtain ⟨t_d, _, hd⟩ := huse_def t_u id g' hu'
              exact hwrite_not_old id g hw t_d g' hd
            · exact hwrite_not_read id g hw g' hr
        · rintro ⟨t_d, hd, hnu⟩
          rcases defAt_snoc_iff.mp hd with ⟨_, hd'⟩ | ⟨_, hw⟩
          · have hnu_old : ∀ t_u g', ¬ useAt pref t_u id g' := fun t_u g' hu =>
              hnu t_u g' (useAt_snoc_iff.mpr (Or.inl ⟨useAt_lt_length hu, hu⟩))
            have hml : (id, g) ∈ live := (hinv.live_def_unconsumed id g).mpr ⟨t_d, hd', hnu_old⟩
            have hnotr : ∀ g', (id, g') ∉ s.reads := fun g' hr =>
              hnu pref.length g' (useAt_snoc_iff.mpr (Or.inr ⟨rfl, hr⟩))
            exact Or.inl ((hr_iff id g hml).mpr hnotr)
          · exact Or.inr hw
      · intro t ht
        simp only [List.length_append, List.length_singleton] at ht
        by_cases hle : t ≤ pref.length
        · rw [liveAt_append_le pref s hle]
          exact hinv.live_prefix t hle
        · have hteq : t = pref.length + 1 := by omega
          subst hteq
          have hlen : (pref ++ [s]).length = pref.length + 1 := by simp
          rw [← hlen, ← hlive_at]
          exact ⟨hlive_v, hlive_pw⟩
      · refine ⟨?_, ?_, ?_, ?_, ?_, ?_⟩
        · intro t1 t2 id g1 g2 hd1 hd2
          rcases defAt_snoc_iff.mp hd1 with ⟨_, h1⟩ | ⟨rfl, h1⟩
          · rcases defAt_snoc_iff.mp hd2 with ⟨_, h2⟩ | ⟨_, h2⟩
            · exact hdef_uniq t1 t2 id g1 g2 h1 h2
            · exact False.elim (hwrite_not_old id g2 h2 t1 g1 h1)
          · rcases defAt_snoc_iff.mp hd2 with ⟨_, h2⟩ | ⟨rfl, h2⟩
            · exact False.elim (hwrite_not_old id g1 h1 t2 g2 h2)
            · exact ⟨rfl, pairwise_nodup_same_id hw_pw_id h1 h2⟩
        · intro t1 t2 id g1 g2 hu1 hu2
          rcases useAt_snoc_iff.mp hu1 with ⟨_, h1⟩ | ⟨rfl, h1⟩
          · rcases useAt_snoc_iff.mp hu2 with ⟨_, h2⟩ | ⟨_, h2⟩
            · exact huse_uniq t1 t2 id g1 g2 h1 h2
            · have hml := hr_mem (id, g2) h2
              obtain ⟨_, _, hnu⟩ := (hinv.live_def_unconsumed id g2).mp hml
              exact False.elim (hnu t1 g1 h1)
          · rcases useAt_snoc_iff.mp hu2 with ⟨_, h2⟩ | ⟨rfl, h2⟩
            · have hml := hr_mem (id, g1) h1
              obtain ⟨_, _, hnu⟩ := (hinv.live_def_unconsumed id g1).mp hml
              exact False.elim (hnu t2 g2 h2)
            · exact ⟨rfl, pairwise_nodup_same_id hr_pw h1 h2⟩
        · intro t_u id g hu
          rcases useAt_snoc_iff.mp hu with ⟨_, hu'⟩ | ⟨rfl, hr⟩
          · obtain ⟨t_d, hlt, hd⟩ := huse_def t_u id g hu'
            exact ⟨t_d, hlt, defAt_snoc_iff.mpr (Or.inl ⟨defAt_lt_length hd, hd⟩)⟩
          · have hml := hr_mem (id, g) hr
            obtain ⟨t_d, hd, _⟩ := (hinv.live_def_unconsumed id g).mp hml
            exact ⟨t_d, defAt_lt_length hd, defAt_snoc_iff.mpr (Or.inl ⟨defAt_lt_length hd, hd⟩)⟩
        · intro t s' p hs' hp
          by_cases ht : t < pref.length
          · rw [List.getElem?_append_left ht] at hs'
            exact hpers_old t s' p hs' hp
          · by_cases hteq : t = pref.length
            · subst hteq
              rw [List.getElem?_append_right (Nat.le_refl _)] at hs'
              simp at hs'
              subst hs'
              exact hpers' p hp
            · have hgt : (pref ++ [s]).length ≤ t := by simp; omega
              rw [List.getElem?_eq_none hgt] at hs'
              cases hs'
        · intro t id g hd
          rcases defAt_snoc_iff.mp hd with ⟨_, hd'⟩ | ⟨_, hw⟩
          · exact hdef_valid t id g hd'
          · exact ⟨(hw_props id g hw).1, (hw_props id g hw).2.1⟩
        · intro t_d t_w id1 g1 id2 g2 hlt hd1 hd2 hndj
          rcases defAt_snoc_iff.mp hd2 with ⟨htw, hd2'⟩ | ⟨rfl, hw2⟩
          · rcases defAt_snoc_iff.mp hd1 with ⟨_, hd1'⟩ | ⟨rfl, _⟩
            · obtain ⟨t_u, h1, h2, hu⟩ := hreuse_old t_d t_w id1 g1 id2 g2 hlt hd1' hd2' hndj
              exact ⟨t_u, h1, h2, useAt_snoc_iff.mpr (Or.inl ⟨useAt_lt_length hu, hu⟩)⟩
            · omega
          · rcases defAt_snoc_iff.mp hd1 with ⟨htd, hd1'⟩ | ⟨rfl, _⟩
            · by_cases hcons : ∃ t_u g', useAt pref t_u id1 g'
              · obtain ⟨t_u, g', hu⟩ := hcons
                obtain ⟨t_d', hdtu, hd'⟩ := huse_def t_u id1 g' hu
                have heq := hdef_uniq t_d t_d' id1 g1 g' hd1' hd'
                rcases heq with ⟨rfl, rfl⟩
                exact ⟨t_u, hdtu, useAt_lt_length hu,
                  useAt_snoc_iff.mpr (Or.inl ⟨useAt_lt_length hu, hu⟩)⟩
              · have hnu : ∀ t_u g', ¬ useAt pref t_u id1 g' := fun t_u g' hu => hcons ⟨t_u, g', hu⟩
                have hml : (id1, g1) ∈ live := (hinv.live_def_unconsumed id1 g1).mpr ⟨t_d, hd1', hnu⟩
                have hdj := (hw_props id2 g2 hw2).2.2.2 (id1, g1) hml
                exact False.elim (hndj (disjoint_symm hdj))
            · omega
  · cases hstep

private theorem checkSteps_inv {zero : RegGroup} {seen seen' : List ValId}
    {live live' : List (ValId × RegGroup)} {pref rest : List Step}
    (hinv : Inv zero seen live pref)
    (h : checkSteps zero seen live rest = some (seen', live')) :
    Inv zero seen' live' (pref ++ rest) := by
  induction rest generalizing pref seen live with
  | nil =>
    simp [checkSteps] at h
    rcases h with ⟨rfl, rfl⟩
    simpa using hinv
  | cons s tl ih =>
    simp only [checkSteps] at h
    cases hs : checkStep zero seen live s with
    | none => rw [hs] at h; cases h
    | some res =>
      rw [hs] at h
      rcases res with ⟨seen1, live1⟩
      have hinv1 := inv_step hinv hs
      have hfin := ih hinv1 h
      simpa [List.append_assoc] using hfin

private theorem inv_nil (zero : RegGroup) : Inv zero [] [] [] where
  seen_iff := by intro id; simp [defAt]
  live_eq := rfl
  live_valid := by intro id g hm; cases hm
  live_pw := List.Pairwise.nil
  live_def_unconsumed := by intro id g; simp [defAt]
  live_prefix := by
    intro t ht
    have h0 : t = 0 := by simp at ht; omega
    subst h0
    refine ⟨?_, List.Pairwise.nil⟩
    intro id g hm; cases hm
  reuse := by
    refine ⟨?_, ?_, ?_, ?_, ?_, ?_⟩
    · intro _ _ _ _ _ h1 _; rcases h1 with ⟨_, hs, _⟩; cases hs
    · intro _ _ _ _ _ h1 _; rcases h1 with ⟨_, hs, _⟩; cases hs
    · intro _ _ _ h1; rcases h1 with ⟨_, hs, _⟩; cases hs
    · intro _ _ _ hs _; cases hs
    · intro _ _ _ h1; rcases h1 with ⟨_, hs, _⟩; cases hs
    · intro _ _ _ _ _ _ _ h1 _ _; rcases h1 with ⟨_, hs, _⟩; cases hs

theorem checkTrace_sound {zero : RegGroup} {steps : List Step}
    (h : checkTrace zero steps = true) :
    validGroup zero ∧
    LiveGroupsDisjoint zero steps ∧
    ReuseAfterLastConsume zero steps ∧
    BackedgeClean steps := by
  simp only [checkTrace] at h
  split at h
  · rename_i hzv
    have hz : validGroup zero := (validGroupB_iff zero).mp hzv
    cases hcs : checkSteps zero [] [] steps with
    | none => rw [hcs] at h; cases h
    | some res =>
      rw [hcs] at h
      rcases res with ⟨seen', live'⟩
      cases live' with
      | cons _ _ => cases h
      | nil =>
        have hfin := checkSteps_inv (inv_nil zero) hcs
        simp only [List.nil_append] at hfin
        exact ⟨hz, ⟨hz, hfin.live_prefix⟩, hfin.reuse, hfin.live_eq.symm⟩
  · cases h

/-! ## 4. Loop Backedge Composition (`repeat_round_safe`) -/

def shiftStep (delta : Nat) (s : Step) : Step :=
  { reads := s.reads.map (fun p => (p.1 + delta, p.2))
    persistentReads := s.persistentReads
    writes := s.writes.map (fun p => (p.1 + delta, p.2)) }

def shiftSteps (delta : Nat) (steps : List Step) : List Step :=
  steps.map (shiftStep delta)

def repeatSteps (stride : Nat) : Nat → List Step → List Step
  | 0, _ => []
  | k + 1, round => repeatSteps stride k round ++ shiftSteps (k * stride) round

private theorem removeById_shift (delta id : Nat) (live : List (ValId × RegGroup)) :
    removeById (id + delta) (live.map (fun p => (p.1 + delta, p.2))) =
      (removeById id live).map (fun p => (p.1 + delta, p.2)) := by
  induction live with
  | nil => rfl
  | cons p tl ih =>
    rcases p with ⟨k, g⟩
    simp only [List.map_cons, removeById]
    by_cases h : k = id
    · subst h; simp
    · have hne : k + delta ≠ id + delta := fun heq => h (Nat.add_right_cancel heq)
      have h1 : (k + delta == id + delta) = false := beq_false_of_ne hne
      have h2 : (k == id) = false := beq_false_of_ne h
      simp [h1, h2, ih]

private theorem contains_shift_pair (delta : Nat) (pid : ValId) (pg : RegGroup)
    (l : List (ValId × RegGroup)) :
    (l.map (fun q => (q.1 + delta, q.2))).contains (pid + delta, pg) = l.contains (pid, pg) := by
  induction l with
  | nil => rfl
  | cons q tl ih =>
    rcases q with ⟨qid, qg⟩
    simp only [List.map_cons, List.contains_cons]
    have hbeq : ((pid + delta, pg) == (qid + delta, qg)) = ((pid, pg) == (qid, qg)) := by
      by_cases h1 : pid = qid
      · subst h1
        by_cases h2 : pg = qg
        · subst h2; simp
        · have hne1 : (pid + delta, pg) ≠ (pid + delta, qg) := fun h => h2 (Prod.mk.inj h).2
          have hne2 : (pid, pg) ≠ (pid, qg) := fun h => h2 (Prod.mk.inj h).2
          rw [beq_false_of_ne hne1, beq_false_of_ne hne2]
      · have hne1 : (pid + delta, pg) ≠ (qid + delta, qg) :=
          fun h => h1 (Nat.add_right_cancel (Prod.mk.inj h).1)
        have hne2 : (pid, pg) ≠ (qid, qg) := fun h => h1 (Prod.mk.inj h).1
        rw [beq_false_of_ne hne1, beq_false_of_ne hne2]
    rw [hbeq, ih]

private theorem checkReads_shift (delta : Nat) (live reads out : List (ValId × RegGroup))
    (h : checkReads live reads = some out) :
    checkReads (live.map (fun p => (p.1 + delta, p.2)))
      (reads.map (fun p => (p.1 + delta, p.2))) =
      some (out.map (fun p => (p.1 + delta, p.2))) := by
  induction reads generalizing live with
  | nil =>
    simp [checkReads] at h ⊢
    exact congrArg _ h
  | cons p rest ih =>
    rcases p with ⟨id, g⟩
    simp only [List.map_cons, checkReads] at h ⊢
    rw [contains_shift_pair delta id g live]
    split at h
    · rename_i hc
      simp only [hc, ↓reduceIte]
      rw [removeById_shift]
      exact ih _ h
    · cases h

private theorem checkWrites_shift (zero : RegGroup) (delta : Nat)
    (baseSeen seen seen' : List ValId) (preLive curLive live' writes : List (ValId × RegGroup))
    (hdisj : ∀ id, id ∈ baseSeen → id < delta)
    (h : checkWrites zero seen preLive curLive writes = some (seen', live')) :
    checkWrites zero (seen.map (· + delta) ++ baseSeen)
      (preLive.map (fun p => (p.1 + delta, p.2)))
      (curLive.map (fun p => (p.1 + delta, p.2)))
      (writes.map (fun p => (p.1 + delta, p.2))) =
      some (seen'.map (· + delta) ++ baseSeen, live'.map (fun p => (p.1 + delta, p.2))) := by
  induction writes generalizing seen curLive with
  | nil =>
    simp [checkWrites] at h ⊢
    rcases h with ⟨rfl, rfl⟩
    exact ⟨rfl, rfl⟩
  | cons p rest ih =>
    rcases p with ⟨id, g⟩
    simp only [List.map_cons, checkWrites] at h ⊢
    split at h
    · rename_i hcond
      simp only [Bool.and_eq_true, Bool.not_eq_true', List.all_eq_true, bne_iff_ne] at hcond
      rcases hcond with ⟨⟨⟨⟨hgv, hns⟩, hdz⟩, hpre⟩, hcur⟩
      have hnotmem_seen : id ∉ seen := by
        intro hm
        have helem : seen.contains id = true := List.elem_iff.mpr hm
        rw [helem] at hns
        cases hns
      have hns_new : (seen.map (· + delta) ++ baseSeen).contains (id + delta) = false := by
        rw [Bool.eq_false_iff]
        intro hmem
        have hm := List.elem_iff.mp hmem
        rw [List.mem_append, List.mem_map] at hm
        rcases hm with ⟨k, hk, heq⟩ | hb
        · have hkid : k = id := Nat.add_right_cancel heq
          subst hkid
          exact hnotmem_seen hk
        · have hlt := hdisj (id + delta) hb
          exact Nat.not_lt_of_ge (Nat.le_add_left delta id) hlt
      have hpre_new : (preLive.map (fun q => (q.1 + delta, q.2))).all (fun q => disjointB g q.2) = true := by
        simp only [List.all_eq_true, List.mem_map]
        rintro _ ⟨q, hq, rfl⟩
        exact hpre q hq
      have hcur_new :
          (curLive.map (fun q => (q.1 + delta, q.2))).all (fun q => q.1 != id + delta && disjointB g q.2) = true := by
        simp only [List.all_eq_true, List.mem_map, Bool.and_eq_true, bne_iff_ne]
        rintro _ ⟨q, hq, rfl⟩
        have hc := hcur q hq
        exact ⟨fun heq => hc.1 (Nat.add_right_cancel heq), hc.2⟩
      have hcond_new :
          (validGroupB g && !(seen.map (· + delta) ++ baseSeen).contains (id + delta) &&
           disjointB g zero &&
           (preLive.map (fun q => (q.1 + delta, q.2))).all (fun q => disjointB g q.2) &&
           (curLive.map (fun q => (q.1 + delta, q.2))).all (fun q => q.1 != id + delta && disjointB g q.2)) = true := by
        rw [hgv, hns_new, hdz, hpre_new, hcur_new]
        rfl
      rw [if_pos hcond_new]
      have hmap_app :
          curLive.map (fun q => (q.1 + delta, q.2)) ++ [(id + delta, g)] =
            (curLive ++ [(id, g)]).map (fun q => (q.1 + delta, q.2)) := by simp
      rw [hmap_app]
      simpa only [List.map_cons, List.cons_append] using ih (id :: seen) (curLive ++ [(id, g)]) h
    · cases h

private theorem checkStep_shift (zero : RegGroup) (delta : Nat)
    (baseSeen seen seen' : List ValId) (live live' : List (ValId × RegGroup)) (s : Step)
    (hdisj : ∀ id, id ∈ baseSeen → id < delta)
    (h : checkStep zero seen live s = some (seen', live')) :
    checkStep zero (seen.map (· + delta) ++ baseSeen)
      (live.map (fun p => (p.1 + delta, p.2))) (shiftStep delta s) =
      some (seen'.map (· + delta) ++ baseSeen, live'.map (fun p => (p.1 + delta, p.2))) := by
  simp only [checkStep, shiftStep] at h ⊢
  split at h
  · rename_i hp
    rw [if_pos hp]
    cases hcr : checkReads live s.reads with
    | none => rw [hcr] at h; cases h
    | some ar =>
      rw [hcr] at h
      rw [checkReads_shift delta live s.reads ar hcr]
      exact checkWrites_shift zero delta baseSeen seen seen' live ar live' s.writes hdisj h
  · cases h

private theorem checkSteps_shift (zero : RegGroup) (delta : Nat)
    (baseSeen seen seen' : List ValId) (live live' : List (ValId × RegGroup)) (steps : List Step)
    (hdisj : ∀ id, id ∈ baseSeen → id < delta)
    (h : checkSteps zero seen live steps = some (seen', live')) :
    checkSteps zero (seen.map (· + delta) ++ baseSeen)
      (live.map (fun p => (p.1 + delta, p.2))) (shiftSteps delta steps) =
      some (seen'.map (· + delta) ++ baseSeen, live'.map (fun p => (p.1 + delta, p.2))) := by
  induction steps generalizing seen live with
  | nil =>
    simp [checkSteps, shiftSteps] at h ⊢
    rcases h with ⟨rfl, rfl⟩
    exact ⟨rfl, rfl⟩
  | cons s tl ih =>
    simp only [checkSteps, shiftSteps, List.map_cons] at h ⊢
    cases hs : checkStep zero seen live s with
    | none => rw [hs] at h; cases h
    | some res =>
      rw [hs] at h
      rcases res with ⟨seen1, live1⟩
      rw [checkStep_shift zero delta baseSeen seen seen1 live live1 s hdisj hs]
      exact ih seen1 live1 h

private theorem checkSteps_append (zero : RegGroup) (seen seen1 seen2 : List ValId)
    (live live1 live2 : List (ValId × RegGroup)) (a b : List Step)
    (ha : checkSteps zero seen live a = some (seen1, live1))
    (hb : checkSteps zero seen1 live1 b = some (seen2, live2)) :
    checkSteps zero seen live (a ++ b) = some (seen2, live2) := by
  induction a generalizing seen live with
  | nil =>
    simp [checkSteps] at ha
    rcases ha with ⟨rfl, rfl⟩
    exact hb
  | cons s tl ih =>
    simp only [List.cons_append, checkSteps] at ha ⊢
    cases hs : checkStep zero seen live s with
    | none => rw [hs] at ha; cases ha
    | some res =>
      rw [hs] at ha
      rcases res with ⟨s1, l1⟩
      exact ih s1 l1 ha

private theorem checkWrites_seen_mem {zero : RegGroup} {seen seen' : List ValId}
    {preLive curLive live' writes : List (ValId × RegGroup)}
    (h : checkWrites zero seen preLive curLive writes = some (seen', live')) :
    ∀ id, id ∈ seen' → id ∈ seen ∨ ∃ g, (id, g) ∈ writes := by
  induction writes generalizing seen curLive with
  | nil =>
    simp [checkWrites] at h
    rcases h with ⟨rfl, _⟩
    exact fun id hm => Or.inl hm
  | cons p rest ih =>
    rcases p with ⟨pid, pg⟩
    simp only [checkWrites] at h
    split at h
    · intro id hm
      rcases ih h id hm with hm' | ⟨g, hg⟩
      · cases hm' with
        | head => exact Or.inr ⟨pg, List.mem_cons_self⟩
        | tail _ htl => exact Or.inl htl
      · exact Or.inr ⟨g, List.mem_cons_of_mem _ hg⟩
    · cases h

private theorem checkSteps_seen_bound {zero : RegGroup} {seen seen' : List ValId}
    {live live' : List (ValId × RegGroup)} {steps : List Step} {bound : Nat}
    (hseen : ∀ id, id ∈ seen → id < bound)
    (hsteps : ∀ s, s ∈ steps → ∀ p, p ∈ s.writes → p.1 < bound)
    (h : checkSteps zero seen live steps = some (seen', live')) :
    ∀ id, id ∈ seen' → id < bound := by
  induction steps generalizing seen live with
  | nil =>
    simp [checkSteps] at h
    rcases h with ⟨rfl, rfl⟩
    exact hseen
  | cons s tl ih =>
    simp only [checkSteps] at h
    cases hs : checkStep zero seen live s with
    | none => rw [hs] at h; cases h
    | some res =>
      rw [hs] at h
      rcases res with ⟨s1, l1⟩
      have hs1 : ∀ id, id ∈ s1 → id < bound := by
        simp only [checkStep] at hs
        split at hs
        · cases hcr : checkReads live s.reads with
          | none => rw [hcr] at hs; cases hs
          | some ar =>
            rw [hcr] at hs
            intro id hm
            rcases checkWrites_seen_mem hs id hm with hold | ⟨g, hg⟩
            · exact hseen id hold
            · exact hsteps s List.mem_cons_self (id, g) hg
        · cases hs
      exact ih hs1 (fun s' hs' => hsteps s' (List.mem_cons_of_mem _ hs')) h

theorem repeat_round_check {zero : RegGroup} {round : List Step} {stride : Nat}
    (hround : checkTrace zero round = true)
    (hbound : ∀ s, s ∈ round → ∀ p, p ∈ s.writes → p.1 < stride)
    (k : Nat) :
    checkTrace zero (repeatSteps stride k round) = true := by
  simp only [checkTrace] at hround ⊢
  split at hround
  · rename_i hzv
    rw [if_pos hzv]
    cases hcs : checkSteps zero [] [] round with
    | none => rw [hcs] at hround; cases hround
    | some res =>
      rw [hcs] at hround
      rcases res with ⟨rSeen, rLive⟩
      cases rLive with
      | cons _ _ => cases hround
      | nil =>
        have hmain : ∀ n, ∃ seenN,
            checkSteps zero [] [] (repeatSteps stride n round) = some (seenN, []) ∧
            (∀ id, id ∈ seenN → id < n * stride) := by
          intro n
          induction n with
          | zero =>
            exact ⟨[], rfl, by intro id hm; cases hm⟩
          | succ m ih =>
            obtain ⟨seenM, hcheckM, hboundM⟩ := ih
            have hshift :=
              checkSteps_shift zero (m * stride) seenM [] rSeen [] [] round hboundM hcs
            simp only [List.map_nil] at hshift
            have happ := checkSteps_append zero [] seenM (rSeen.map (· + m * stride) ++ seenM)
              [] [] [] (repeatSteps stride m round) (shiftSteps (m * stride) round) hcheckM hshift
            refine ⟨rSeen.map (· + m * stride) ++ seenM, happ, ?_⟩
            intro id hm
            rw [List.mem_append, List.mem_map] at hm
            have hmul : (m + 1) * stride = m * stride + stride := by
              rw [Nat.add_mul, Nat.one_mul]
            rcases hm with ⟨x, hx, rfl⟩ | hold
            · have hxlt : x < stride :=
                checkSteps_seen_bound (by intro _ h; cases h) hbound hcs x hx
              rw [hmul, Nat.add_comm (m * stride) stride]
              exact Nat.add_lt_add_right hxlt (m * stride)
            · have hlt := hboundM id hold
              rw [hmul]
              exact Nat.lt_of_lt_of_le hlt (Nat.le_add_right _ _)
        obtain ⟨seenK, hcheckK, _⟩ := hmain k
        rw [hcheckK]
  · cases hround

theorem repeat_round_safe {zero : RegGroup} {round : List Step} {stride : Nat}
    (hround : checkTrace zero round = true)
    (hbound : ∀ s, s ∈ round → ∀ p, p ∈ s.writes → p.1 < stride)
    (k : Nat) :
    validGroup zero ∧
    LiveGroupsDisjoint zero (repeatSteps stride k round) ∧
    ReuseAfterLastConsume zero (repeatSteps stride k round) ∧
    BackedgeClean (repeatSteps stride k round) :=
  checkTrace_sound (repeat_round_check hround hbound k)

/-! ## 5. Proposition 4: Stripe-to-C/Y Byte Bijection and V2 Schedule Partitions -/

def cOffset (blk stripe : Nat) : Nat := 8192 + 512 * blk + 16 * stripe
def yOffset (blk stripe : Nat) : Nat := 6144 + 512 * blk + 16 * stripe

def cByte (blk stripe laneByte : Nat) : Nat := cOffset blk stripe + laneByte
def yByte (blk stripe laneByte : Nat) : Nat := yOffset blk stripe + laneByte

theorem cByte_range (b : Fin 3) (s : Fin 32) (o : Fin 16) :
    8192 ≤ cByte b.val s.val o.val ∧ cByte b.val s.val o.val < 9728 := by
  simp only [cByte, cOffset]; omega

theorem yByte_range (b : Fin 3) (s : Fin 32) (o : Fin 16) :
    6144 ≤ yByte b.val s.val o.val ∧ yByte b.val s.val o.val < 7680 := by
  simp only [yByte, yOffset]; omega

theorem cByte_injective {b1 b2 : Fin 3} {s1 s2 : Fin 32} {o1 o2 : Fin 16}
    (h : cByte b1.val s1.val o1.val = cByte b2.val s2.val o2.val) :
    b1 = b2 ∧ s1 = s2 ∧ o1 = o2 := by
  simp only [cByte, cOffset] at h
  exact ⟨Fin.ext (by omega), Fin.ext (by omega), Fin.ext (by omega)⟩

theorem yByte_injective {b1 b2 : Fin 3} {s1 s2 : Fin 32} {o1 o2 : Fin 16}
    (h : yByte b1.val s1.val o1.val = yByte b2.val s2.val o2.val) :
    b1 = b2 ∧ s1 = s2 ∧ o1 = o2 := by
  simp only [yByte, yOffset] at h
  exact ⟨Fin.ext (by omega), Fin.ext (by omega), Fin.ext (by omega)⟩

theorem cByte_surjective (addr : Nat) (hlo : 8192 ≤ addr) (hhi : addr < 9728) :
    ∃ (b : Fin 3) (s : Fin 32) (o : Fin 16), cByte b.val s.val o.val = addr := by
  refine ⟨⟨(addr - 8192) / 512, by omega⟩,
          ⟨((addr - 8192) % 512) / 16, by omega⟩,
          ⟨(addr - 8192) % 16, by omega⟩, ?_⟩
  simp only [cByte, cOffset]; omega

theorem yByte_surjective (addr : Nat) (hlo : 6144 ≤ addr) (hhi : addr < 7680) :
    ∃ (b : Fin 3) (s : Fin 32) (o : Fin 16), yByte b.val s.val o.val = addr := by
  refine ⟨⟨(addr - 6144) / 512, by omega⟩,
          ⟨((addr - 6144) % 512) / 16, by omega⟩,
          ⟨(addr - 6144) % 16, by omega⟩, ?_⟩
  simp only [yByte, yOffset]; omega

theorem stripe_y_disjoint_frame_regions (b : Fin 3) (s : Fin 32) (o : Fin 16) :
    (6144 ≤ yByte b.val s.val o.val ∧ yByte b.val s.val o.val < 7680) ∧
    (8192 ≤ cByte b.val s.val o.val ∧ cByte b.val s.val o.val < 9728) ∧
    (∀ a, a < 6144 → a ≠ yByte b.val s.val o.val ∧ a ≠ cByte b.val s.val o.val) ∧
    (∀ sc, 10240 ≤ sc → sc ≠ yByte b.val s.val o.val ∧ sc ≠ cByte b.val s.val o.val) ∧
    (yByte b.val s.val o.val < cByte b.val s.val o.val) := by
  simp only [yByte, yOffset, cByte, cOffset]
  refine ⟨by omega, by omega, fun a ha => by omega, fun sc hsc => by omega, by omega⟩

theorem stripe_y_bijection :
    (∀ b1 b2 : Fin 3, ∀ s1 s2 : Fin 32, ∀ o1 o2 : Fin 16,
      yByte b1.val s1.val o1.val = yByte b2.val s2.val o2.val → b1 = b2 ∧ s1 = s2 ∧ o1 = o2) ∧
    (∀ addr, 6144 ≤ addr → addr < 7680 →
      ∃ (b : Fin 3) (s : Fin 32) (o : Fin 16), yByte b.val s.val o.val = addr) ∧
    (∀ b1 b2 : Fin 3, ∀ s1 s2 : Fin 32, ∀ o1 o2 : Fin 16,
      cByte b1.val s1.val o1.val = cByte b2.val s2.val o2.val → b1 = b2 ∧ s1 = s2 ∧ o1 = o2) ∧
    (∀ addr, 8192 ≤ addr → addr < 9728 →
      ∃ (b : Fin 3) (s : Fin 32) (o : Fin 16), cByte b.val s.val o.val = addr) :=
  ⟨fun _ _ _ _ _ _ => yByte_injective, yByte_surjective,
   fun _ _ _ _ _ _ => cByte_injective, cByte_surjective⟩

/-- V2 schedule stripe visit order: C0 (prelude 4 + 7 rounds × 4), C1 (prelude 4 + 7 rounds × 4),
    C2 (32 contiguous tail stripes). -/
def v2StripeOrder : List (Nat × Nat) :=
  let blockRounds (blk : Nat) : List (Nat × Nat) :=
    (List.range 4).map (fun j => (blk, j)) ++
    ((List.range 7).flatMap fun r => (List.range 4).map fun q => (blk, 4 + 4 * r + q))
  blockRounds 0 ++ blockRounds 1 ++ (List.range 32).map (fun j => (2, j))

def allStripes : List (Nat × Nat) :=
  (List.range 3).flatMap fun b => (List.range 32).map fun s => (b, s)

theorem v2StripeOrder_exact :
    v2StripeOrder.length = 96 ∧
    v2StripeOrder.Nodup ∧
    v2StripeOrder = allStripes := by
  decide

/-- V2 schedule TK2 MAC parent visit order across C0 (16 in front), C1 (2 in front + 7 rounds × 2),
    and C2 (1 in front + 1 standalone + 7 rounds × 2) = 48 parents total. -/
def v2Tk2Order : List (Nat × Nat) :=
  let c0 := (List.range 16).map (fun k => (0, k))
  let c1 := [(1, 0), (1, 1)] ++
    ((List.range 7).flatMap fun r => [(1, 2 + 2 * r), (1, 3 + 2 * r)])
  let c2 := [(2, 0), (2, 1)] ++
    ((List.range 7).flatMap fun r => [(2, 2 + 2 * r), (2, 3 + 2 * r)])
  c0 ++ c1 ++ c2

def allTk2 : List (Nat × Nat) :=
  (List.range 3).flatMap fun b => (List.range 16).map fun k => (b, k)

theorem v2Tk2Order_exact :
    v2Tk2Order.length = 48 ∧
    v2Tk2Order.Nodup ∧
    v2Tk2Order = allTk2 := by
  decide

/-! ## 6. Proposition 5: Arbitrary BF16 Bit-Pattern Zero-Extend + Shift-Left-16 Equivalence -/

def widenBf16 (b : BitVec 16) : BitVec 32 :=
  (BitVec.zeroExtend 32 b) <<< 16

theorem bf16_zext_sll16_equiv (b : BitVec 16) :
    widenBf16 b = b ++ (0#16 : BitVec 16) := by
  apply BitVec.eq_of_getLsbD_eq
  intro i
  simp only [widenBf16, BitVec.getLsbD_shiftLeft, BitVec.getLsbD_append]
  by_cases hlt : i < 16
  · simp [hlt]
  · by_cases h32 : i < 32
    · have hsub : i - 16 < 16 := by omega
      have hsub32 : i - 16 < 32 := by omega
      simp [hlt, h32, hsub, hsub32]
    · simp [hlt, h32]

theorem bf16_widen_upper (b : BitVec 16) :
    (widenBf16 b).extractLsb 31 16 = b := by
  rw [bf16_zext_sll16_equiv]
  apply BitVec.eq_of_toNat_eq
  have hb : b.toNat < 2 ^ 16 := b.isLt
  simp only [BitVec.extractLsb, BitVec.extractLsb', BitVec.toNat_ofNat, BitVec.toNat_append,
    Nat.shiftLeft_eq, Nat.zero_mod, Nat.or_zero, Nat.shiftRight_eq_div_pow]
  omega

theorem bf16_widen_lower (b : BitVec 16) :
    (widenBf16 b).extractLsb 15 0 = (0#16 : BitVec 16) := by
  rw [bf16_zext_sll16_equiv]
  apply BitVec.eq_of_getLsbD_eq
  intro i
  simp only [BitVec.getLsbD_extractLsb, BitVec.getLsbD_append, BitVec.getLsbD_zero]
  by_cases h16 : i < 16
  · simp [h16]
  · simp [h16]

theorem bf16_widen_injective (a b : BitVec 16) (h : widenBf16 a = widenBf16 b) : a = b := by
  have hu := congrArg (fun x => x.extractLsb 31 16) h
  dsimp only at hu
  rw [bf16_widen_upper, bf16_widen_upper] at hu
  exact hu

/-- Negative counterexamples showing shift-by-17 breaks both layout equivalence and injectivity. -/
theorem shift17_not_equiv :
    ((BitVec.zeroExtend 32 (0x8000#16)) <<< 17) ≠ ((0x8000#16) ++ (0#16 : BitVec 16)) := by
  decide

theorem shift17_not_injective :
    ((BitVec.zeroExtend 32 (0x8000#16)) <<< 17) = ((BitVec.zeroExtend 32 (0x0000#16)) <<< 17) ∧
    (0x8000#16 : BitVec 16) ≠ (0x0000#16 : BitVec 16) := by
  decide

/-! ## 7. Concrete §4.1 Allocation Traces (V2-L and V2-X) and Semantic Negative Witnesses -/

def zeroGroup : RegGroup := ⟨30, 2⟩

def pairSteps : List Step :=
  [ -- 8 TK2 m2 input loads: v8,v12,v16,v20 (MAC 0) and v10,v14,v18,v22 (MAC 1)
    ⟨[], [], [(100, ⟨8, 2⟩)]⟩,
    ⟨[], [], [(101, ⟨12, 2⟩)]⟩,
    ⟨[], [], [(102, ⟨16, 2⟩)]⟩,
    ⟨[], [], [(103, ⟨20, 2⟩)]⟩,
    ⟨[], [], [(104, ⟨10, 2⟩)]⟩,
    ⟨[], [], [(105, ⟨14, 2⟩)]⟩,
    ⟨[], [], [(106, ⟨18, 2⟩)]⟩,
    ⟨[], [], [(107, ⟨22, 2⟩)]⟩,
    -- MAC 0 consumes v8:v9, v12:v13, v16:v17, v20:v21
    ⟨[(100, ⟨8, 2⟩), (101, ⟨12, 2⟩), (102, ⟨16, 2⟩), (103, ⟨20, 2⟩)], [], []⟩,
    -- MAC 1 consumes v10:v11, v14:v15, v18:v19, v22:v23
    ⟨[(104, ⟨10, 2⟩), (105, ⟨14, 2⟩), (106, ⟨18, 2⟩), (107, ⟨22, 2⟩)], [], []⟩
  ]

def read4Steps : List Step :=
  [ ⟨[], [], [(0, ⟨2, 1⟩)]⟩,
    ⟨[], [], [(1, ⟨3, 1⟩)]⟩,
    ⟨[], [], [(2, ⟨24, 1⟩)]⟩,
    ⟨[], [], [(3, ⟨25, 1⟩)]⟩ ]

def wide4Steps : List Step :=
  [ -- q = 0
    ⟨[(0, ⟨2, 1⟩)], [], [(10, ⟨4, 2⟩)]⟩,
    ⟨[(10, ⟨4, 2⟩)], [], [(20, ⟨6, 2⟩)]⟩,
    -- q = 1
    ⟨[(1, ⟨3, 1⟩)], [], [(11, ⟨4, 2⟩)]⟩,
    ⟨[(11, ⟨4, 2⟩)], [], [(21, ⟨26, 2⟩)]⟩,
    -- q = 2
    ⟨[(2, ⟨24, 1⟩)], [], [(12, ⟨4, 2⟩)]⟩,
    ⟨[(12, ⟨4, 2⟩)], [], [(22, ⟨28, 2⟩)]⟩,
    -- q = 3
    ⟨[(3, ⟨25, 1⟩)], [], [(13, ⟨4, 2⟩)]⟩,
    ⟨[(13, ⟨4, 2⟩)], [], [(23, ⟨2, 2⟩)]⟩ ]

def max4Steps : List Step :=
  [ ⟨[(20, ⟨6, 2⟩)], [zeroGroup], [(30, ⟨24, 2⟩)]⟩,
    ⟨[(21, ⟨26, 2⟩)], [zeroGroup], [(31, ⟨6, 2⟩)]⟩,
    ⟨[(22, ⟨28, 2⟩)], [zeroGroup], [(32, ⟨26, 2⟩)]⟩,
    ⟨[(23, ⟨2, 2⟩)], [zeroGroup], [(33, ⟨28, 2⟩)]⟩ ]

def store4Steps : List Step :=
  [ ⟨[(30, ⟨24, 2⟩)], [], [(40, ⟨1, 1⟩)]⟩,
    ⟨[(40, ⟨1, 1⟩)], [], []⟩,
    ⟨[(31, ⟨6, 2⟩)], [], [(41, ⟨1, 1⟩)]⟩,
    ⟨[(41, ⟨1, 1⟩)], [], []⟩,
    ⟨[(32, ⟨26, 2⟩)], [], [(42, ⟨1, 1⟩)]⟩,
    ⟨[(42, ⟨1, 1⟩)], [], []⟩,
    ⟨[(33, ⟨28, 2⟩)], [], [(43, ⟨1, 1⟩)]⟩,
    ⟨[(43, ⟨1, 1⟩)], [], []⟩ ]

def v2lRoundTrace : List Step :=
  pairSteps ++ read4Steps ++ wide4Steps ++ max4Steps ++ store4Steps

def v2xRoundTrace : List Step :=
  read4Steps ++ wide4Steps ++ pairSteps ++ max4Steps ++ store4Steps

theorem v2l_check_true : checkTrace zeroGroup v2lRoundTrace = true := by decide
theorem v2x_check_true : checkTrace zeroGroup v2xRoundTrace = true := by decide

theorem v2l_round_valid :
    validGroup zeroGroup ∧
    LiveGroupsDisjoint zeroGroup v2lRoundTrace ∧
    ReuseAfterLastConsume zeroGroup v2lRoundTrace ∧
    BackedgeClean v2lRoundTrace :=
  checkTrace_sound v2l_check_true

theorem v2x_round_valid :
    validGroup zeroGroup ∧
    LiveGroupsDisjoint zeroGroup v2xRoundTrace ∧
    ReuseAfterLastConsume zeroGroup v2xRoundTrace ∧
    BackedgeClean v2xRoundTrace :=
  checkTrace_sound v2x_check_true

theorem v2l_seven_rounds_valid :
    validGroup zeroGroup ∧
    LiveGroupsDisjoint zeroGroup (repeatSteps 200 7 v2lRoundTrace) ∧
    ReuseAfterLastConsume zeroGroup (repeatSteps 200 7 v2lRoundTrace) ∧
    BackedgeClean (repeatSteps 200 7 v2lRoundTrace) :=
  repeat_round_safe v2l_check_true (by decide) 7

theorem v2x_seven_rounds_valid :
    validGroup zeroGroup ∧
    LiveGroupsDisjoint zeroGroup (repeatSteps 200 7 v2xRoundTrace) ∧
    ReuseAfterLastConsume zeroGroup (repeatSteps 200 7 v2xRoundTrace) ∧
    BackedgeClean (repeatSteps 200 7 v2xRoundTrace) :=
  repeat_round_safe v2x_check_true (by decide) 7

theorem ref_stripe0_six_classes :
    StripeSixClassesDisjoint ⟨2, 1⟩ ⟨4, 2⟩ ⟨6, 2⟩ ⟨24, 2⟩ ⟨1, 1⟩ zeroGroup :=
  ⟨validGroup_of_B (by decide), validGroup_of_B (by decide), validGroup_of_B (by decide),
   validGroup_of_B (by decide), validGroup_of_B (by decide), validGroup_of_B (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide)⟩

theorem ref_stripe1_six_classes :
    StripeSixClassesDisjoint ⟨3, 1⟩ ⟨4, 2⟩ ⟨26, 2⟩ ⟨6, 2⟩ ⟨1, 1⟩ zeroGroup :=
  ⟨validGroup_of_B (by decide), validGroup_of_B (by decide), validGroup_of_B (by decide),
   validGroup_of_B (by decide), validGroup_of_B (by decide), validGroup_of_B (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide)⟩

theorem ref_stripe2_six_classes :
    StripeSixClassesDisjoint ⟨24, 1⟩ ⟨4, 2⟩ ⟨28, 2⟩ ⟨26, 2⟩ ⟨1, 1⟩ zeroGroup :=
  ⟨validGroup_of_B (by decide), validGroup_of_B (by decide), validGroup_of_B (by decide),
   validGroup_of_B (by decide), validGroup_of_B (by decide), validGroup_of_B (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide)⟩

theorem ref_stripe3_six_classes :
    StripeSixClassesDisjoint ⟨25, 1⟩ ⟨4, 2⟩ ⟨2, 2⟩ ⟨28, 2⟩ ⟨1, 1⟩ zeroGroup :=
  ⟨validGroup_of_B (by decide), validGroup_of_B (by decide), validGroup_of_B (by decide),
   validGroup_of_B (by decide), validGroup_of_B (by decide), validGroup_of_B (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide), disjoint_of_disjointB (by decide),
   disjoint_of_disjointB (by decide)⟩

/-! ### Semantic Negative Counterexamples (`¬ Prop` + `checkTrace = false`) -/

/-- Counterexample 1: Early write to `v2:v3` at q=0 while `v3` (`c[1]`) is still live. -/
def badEarlyV2V3 : List Step :=
  [ ⟨[], [], [(0, ⟨0, 1⟩)]⟩,
    ⟨[], [], [(1, ⟨3, 1⟩)]⟩,
    ⟨[(0, ⟨0, 1⟩)], [], [(10, ⟨4, 2⟩)]⟩,
    ⟨[(10, ⟨4, 2⟩)], [], [(20, ⟨2, 2⟩)]⟩,
    ⟨[(1, ⟨3, 1⟩)], [], [(11, ⟨4, 2⟩)]⟩ ]

theorem badEarlyV2V3_rejected :
    checkTrace zeroGroup badEarlyV2V3 = false ∧ ¬ ReuseAfterLastConsume zeroGroup badEarlyV2V3 := by
  refine ⟨by decide, ?_⟩
  intro ⟨_, _, _, _, _, hreuse⟩
  have hd1 : defAt badEarlyV2V3 1 1 ⟨3, 1⟩ := ⟨_, rfl, List.mem_cons_self⟩
  have hd2 : defAt badEarlyV2V3 3 20 ⟨2, 2⟩ := ⟨_, rfl, List.mem_cons_self⟩
  have hndj : ¬ disjoint ⟨3, 1⟩ ⟨2, 2⟩ :=
    fun h => h 3 ⟨⟨Nat.le_refl 3, by decide⟩, ⟨by decide, by decide⟩⟩
  obtain ⟨t_u, h1, h2, hu⟩ := hreuse 1 3 1 ⟨3, 1⟩ 20 ⟨2, 2⟩ (by omega) hd1 hd2 hndj
  have ht2 : t_u = 2 := by omega
  subst ht2
  rcases hu with ⟨s, hs, hm⟩
  simp [badEarlyV2V3] at hs
  subst hs
  simp at hm

/-- Counterexample 2: Upper-half-only write `v7` while `v6:v7` is live. -/
def badUpperHalf : List Step :=
  [ ⟨[], [], [(20, ⟨6, 2⟩)]⟩,
    ⟨[], [], [(40, ⟨7, 1⟩)]⟩ ]

theorem badUpperHalf_rejected :
    checkTrace zeroGroup badUpperHalf = false ∧ ¬ LiveGroupsDisjoint zeroGroup badUpperHalf := by
  refine ⟨by decide, ?_⟩
  intro ⟨_, hpref⟩
  have hpw := (hpref 2 (by simp [badUpperHalf])).2
  simp [liveAt, badUpperHalf, stepLive, applyReads] at hpw
  exact hpw 7 ⟨⟨by decide, by decide⟩, ⟨Nat.le_refl 7, by decide⟩⟩

/-- Counterexample 3: Writing upper half `v31` of persistent `+0` (`v30:v31`). -/
def badClobberZero : List Step :=
  [ ⟨[], [], [(40, ⟨31, 1⟩)]⟩ ]

theorem badClobberZero_rejected :
    checkTrace zeroGroup badClobberZero = false ∧ ¬ LiveGroupsDisjoint zeroGroup badClobberZero := by
  refine ⟨by decide, ?_⟩
  intro ⟨_, hpref⟩
  have hv := (hpref 1 (by simp [badClobberZero])).1 40 ⟨31, 1⟩
    (by simp [liveAt, badClobberZero, stepLive, applyReads])
  exact hv.2 31 ⟨⟨Nat.le_refl 31, by decide⟩, ⟨by decide, by decide⟩⟩

/-- Counterexample 4: Early reuse of `v1` before its store consumes it. -/
def badEarlyV1 : List Step :=
  [ ⟨[], [], [(30, ⟨24, 2⟩)]⟩,
    ⟨[], [], [(31, ⟨6, 2⟩)]⟩,
    ⟨[(30, ⟨24, 2⟩)], [], [(40, ⟨1, 1⟩)]⟩,
    ⟨[(31, ⟨6, 2⟩)], [], [(41, ⟨1, 1⟩)]⟩,
    ⟨[(40, ⟨1, 1⟩)], [], []⟩,
    ⟨[(41, ⟨1, 1⟩)], [], []⟩ ]

theorem badEarlyV1_rejected :
    checkTrace zeroGroup badEarlyV1 = false ∧ ¬ ReuseAfterLastConsume zeroGroup badEarlyV1 := by
  refine ⟨by decide, ?_⟩
  intro ⟨_, _, _, _, _, hreuse⟩
  have hd1 : defAt badEarlyV1 2 40 ⟨1, 1⟩ := ⟨_, rfl, List.mem_cons_self⟩
  have hd2 : defAt badEarlyV1 3 41 ⟨1, 1⟩ := ⟨_, rfl, List.mem_cons_self⟩
  have hndj : ¬ disjoint ⟨1, 1⟩ ⟨1, 1⟩ :=
    fun h => h 1 ⟨⟨Nat.le_refl 1, by decide⟩, ⟨Nat.le_refl 1, by decide⟩⟩
  obtain ⟨t_u, h1, h2, _⟩ := hreuse 2 3 40 ⟨1, 1⟩ 41 ⟨1, 1⟩ (by omega) hd1 hd2 hndj
  omega

/-- Counterexample 5: Unclosed live stripe at round exit / backedge. -/
def badUnclosedBackedge : List Step :=
  [ ⟨[], [], [(0, ⟨2, 1⟩)]⟩ ]

theorem badUnclosedBackedge_rejected :
    checkTrace zeroGroup badUnclosedBackedge = false ∧ ¬ BackedgeClean badUnclosedBackedge := by
  refine ⟨by decide, ?_⟩
  intro hclean
  simp [BackedgeClean, liveAt, badUnclosedBackedge, stepLive, applyReads] at hclean

/-! ## 8. Axiom Audit -/

#print axioms checkTrace_sound
#print axioms repeat_round_safe
#print axioms stripe_y_bijection
#print axioms v2StripeOrder_exact
#print axioms v2Tk2Order_exact
#print axioms bf16_zext_sll16_equiv
#print axioms bf16_widen_injective
#print axioms v2l_round_valid
#print axioms v2x_round_valid
#print axioms v2l_seven_rounds_valid
#print axioms v2x_seven_rounds_valid
#print axioms badEarlyV2V3_rejected
#print axioms badUpperHalf_rejected
#print axioms badClobberZero_rejected
#print axioms badEarlyV1_rejected
#print axioms badUnclosedBackedge_rejected

end GroupedSchedule

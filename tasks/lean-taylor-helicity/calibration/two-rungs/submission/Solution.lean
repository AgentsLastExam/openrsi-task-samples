import HelicityDefinitions

noncomputable section
open MeasureTheory Filter Set
open scoped Topology ENNReal

namespace TaylorHelicity
theorem baseline_zero : Solenoidal ball (0 : Field) := by
  constructor
  · exact MemLp.zero
  · intro φ g hg
    simp [pair]

lemma pair_eq_L2_inner {Ω : Set V} {f g : Field}
    (hf : L2 Ω f) (hg : L2 Ω g) :
    pair Ω f g = inner ℝ (hf.toLp f) (hg.toLp g) := by
  rw [pair, MeasureTheory.L2.inner_def]
  apply integral_congr_ae
  filter_upwards [hf.coeFn_toLp, hg.coeFn_toLp] with x hfx hgx
  rw [hfx, hgx]

lemma integrable_inner_memLp {α E : Type*} [MeasurableSpace α]
    [NormedAddCommGroup E] [InnerProductSpace ℝ E]
    {μ : Measure α} {f g : α → E} (hf : MemLp f 2 μ) (hg : MemLp g 2 μ) :
    Integrable (fun x => inner ℝ (f x) (g x)) μ := by
  apply (MeasureTheory.L2.integrable_inner (hf.toLp f) (hg.toLp g)).congr
  filter_upwards [hf.coeFn_toLp, hg.coeFn_toLp] with x hfx hgx
  rw [hfx, hgx]

lemma time_pair_eq_L2_inner {Ω : Set V} {T : ℝ} {F G : Evolution}
    (hF : MemLp (fun p : ℝ × V => F p.1 p.2) 2 (jointMeasure Ω T))
    (hG : MemLp (fun p : ℝ × V => G p.1 p.2) 2 (jointMeasure Ω T)) :
    (∫ t, pair Ω (F t) (G t) ∂dt T) =
      inner ℝ (hF.toLp (fun p : ℝ × V => F p.1 p.2))
        (hG.toLp (fun p : ℝ × V => G p.1 p.2)) := by
  letI : SFinite (dt T) := by unfold dt; infer_instance
  letI : SFinite (dx Ω) := by unfold dx; infer_instance
  rw [MeasureTheory.L2.inner_def]
  calc
    (∫ t, pair Ω (F t) (G t) ∂dt T) =
        ∫ p : ℝ × V, inner ℝ (F p.1 p.2) (G p.1 p.2) ∂jointMeasure Ω T := by
          rw [jointMeasure, MeasureTheory.integral_prod _
            (integrable_inner_memLp hF hG)]
          rfl
    _ = _ := by
      apply integral_congr_ae
      filter_upwards [hF.coeFn_toLp, hG.coeFn_toLp] with p hfp hgp
      rw [hfp, hgp]

lemma integrable_time_pair {Ω : Set V} {T : ℝ} {F G : Evolution}
    (hF : MemLp (fun p : ℝ × V => F p.1 p.2) 2 (jointMeasure Ω T))
    (hG : MemLp (fun p : ℝ × V => G p.1 p.2) 2 (jointMeasure Ω T)) :
    Integrable (fun t => pair Ω (F t) (G t)) (dt T) := by
  letI : SFinite (dt T) := by unfold dt; infer_instance
  letI : SFinite (dx Ω) := by unfold dx; infer_instance
  have hi := integrable_inner_memLp hF hG
  rw [jointMeasure] at hi
  simpa only [pair] using hi.integral_prod_left

lemma abs_pair_le_l2_mul_l2 {Ω : Set V} {f g : Field}
    (hf : L2 Ω f) (hg : L2 Ω g) :
    |pair Ω f g| ≤ l2 Ω f * l2 Ω g := by
  rw [pair_eq_L2_inner hf hg, l2, l2, ← Lp.norm_toLp f hf,
    ← Lp.norm_toLp g hg]
  exact abs_real_inner_le_norm _ _

lemma pair_sub_pair {Ω : Set V} {A B C D : Field}
    (hA : L2 Ω A) (hB : L2 Ω B) (hC : L2 Ω C) (hD : L2 Ω D) :
    pair Ω A B - pair Ω C D =
      pair Ω (A - C) B + pair Ω C (B - D) := by
  rw [pair_eq_L2_inner hA hB, pair_eq_L2_inner hC hD,
    pair_eq_L2_inner (hA.sub hC) hB, pair_eq_L2_inner hC (hB.sub hD),
    hA.toLp_sub hC, hB.toLp_sub hD, inner_sub_left, inner_sub_right]
  ring

theorem gauge_stability :
    ∀ (A C B D : Field) (φ ψ : V → ℝ) (g h : Field),
      L2 ball A → L2 ball C → Solenoidal ball B → Solenoidal ball D →
      ScalarH1 ball φ g → ScalarH1 ball ψ h →
      pair ball (A + g) B = pair ball A B ∧
      |pair ball (A + g) B - pair ball (C + h) D| ≤
        l2 ball (A-C) * l2 ball B + l2 ball C * l2 ball (B-D) := by
  intro A C B D φ ψ g h hA hC hB hD hφ hψ
  have hg : L2 ball g := hφ.2.1
  have hh : L2 ball h := hψ.2.1
  have hgB : pair ball g B = 0 := hB.2 φ g hφ
  have hhD : pair ball h D = 0 := hD.2 ψ h hψ
  have hAB : pair ball (A + g) B = pair ball A B := by
    rw [pair_eq_L2_inner (hA.add hg) hB.1,
      pair_eq_L2_inner hA hB.1, (hA.toLp_add hg), inner_add_left,
      ← pair_eq_L2_inner hg hB.1, hgB, add_zero]
  have hCD : pair ball (C + h) D = pair ball C D := by
    rw [pair_eq_L2_inner (hC.add hh) hD.1,
      pair_eq_L2_inner hC hD.1, (hC.toLp_add hh), inner_add_left,
      ← pair_eq_L2_inner hh hD.1, hhD, add_zero]
  refine ⟨hAB, ?_⟩
  rw [hAB, hCD, pair_sub_pair hA hB.1 hC hD.1]
  exact (abs_add_le _ _).trans
    (add_le_add (abs_pair_le_l2_mul_l2 (hA.sub hC) hB.1)
      (abs_pair_le_l2_mul_l2 hC (hB.1.sub hD.1)))

theorem small_resistivity_bound :
    ∀ (T η M D : ℝ) (A B J : Evolution),
      0 < T → 0 < η → 0 ≤ M → 0 ≤ D →
      MemLp (fun p : ℝ × V => B p.1 p.2) 2 (jointMeasure ball T) →
      MemLp (fun p : ℝ × V => J p.1 p.2) 2 (jointMeasure ball T) →
      (∀ t ∈ Icc 0 T, L2 ball (B t) ∧ pair ball (B t) (B t) ≤ M^2) →
      η * (∫ t, pair ball (J t) (J t) ∂dt T) ≤ D^2 →
      HelicityBalance ball T η A B J →
      ∀ t ∈ Icc 0 T,
        |pair ball (A t) (B t) - pair ball (A 0) (B 0)| ≤
          2 * M * D * Real.sqrt (η*T) := by
  intro T η M D A B J hT hη hM hD hB hJ hBB hdis hbal t ht
  letI : SFinite (dx ball) := by unfold dx; infer_instance
  letI : SFinite (dt t) := by unfold dt; infer_instance
  letI : SFinite (dt T) := by unfold dt; infer_instance
  letI : IsFiniteMeasure (dt t) := by unfold dt; infer_instance
  have hdt : dt t ≤ dt T :=
    Measure.restrict_mono (Ioo_subset_Ioo_right ht.2) le_rfl
  have hjoint : jointMeasure ball t ≤ jointMeasure ball T := by
    exact Measure.prod_mono hdt le_rfl
  have hBt := hB.mono_measure hjoint
  have hJt := hJ.mono_measure hjoint
  let b := hBt.toLp (fun p : ℝ × V => B p.1 p.2)
  let j := hJt.toLp (fun p : ℝ × V => J p.1 p.2)
  have hb_sq : ‖b‖ ^ 2 = ∫ s, pair ball (B s) (B s) ∂dt t := by
    rw [← real_inner_self_eq_norm_sq]
    exact (time_pair_eq_L2_inner hBt hBt).symm
  have hj_sq : ‖j‖ ^ 2 = ∫ s, pair ball (J s) (J s) ∂dt t := by
    rw [← real_inner_self_eq_norm_sq]
    exact (time_pair_eq_L2_inner hJt hJt).symm
  have hb_bound : ‖b‖ ^ 2 ≤ t * M ^ 2 := by
    rw [hb_sq]
    calc
      (∫ s, pair ball (B s) (B s) ∂dt t) ≤ ∫ _s : ℝ, M ^ 2 ∂dt t := by
        apply integral_mono_ae (integrable_time_pair hBt hBt) (integrable_const _)
        filter_upwards [ae_restrict_mem measurableSet_Ioo] with s hs
        exact (hBB s ⟨hs.1.le, hs.2.le.trans ht.2⟩).2
      _ = t * M ^ 2 := by
        rw [integral_const]
        simp [dt, Measure.real, Real.volume_Ioo, ht.1]
  have hJ_nonneg : 0 ≤ ∫ s, pair ball (J s) (J s) ∂dt T := by
    apply integral_nonneg_of_ae
    exact Filter.Eventually.of_forall fun s =>
      integral_nonneg_of_ae (Filter.Eventually.of_forall fun x => real_inner_self_nonneg)
  have hj_mono : ‖j‖ ^ 2 ≤ ∫ s, pair ball (J s) (J s) ∂dt T := by
    rw [hj_sq]
    apply integral_mono_measure hdt
    · exact Filter.Eventually.of_forall fun s =>
        integral_nonneg_of_ae (Filter.Eventually.of_forall fun x => real_inner_self_nonneg)
    · exact integrable_time_pair hJ hJ
  have hinner : |inner ℝ b j| ≤ ‖b‖ * ‖j‖ := abs_real_inner_le_norm _ _
  have hinner_sq : |inner ℝ b j| ^ 2 ≤ ‖b‖ ^ 2 * ‖j‖ ^ 2 := by
    have hs := mul_self_le_mul_self (abs_nonneg (inner ℝ b j)) hinner
    simpa [pow_two, mul_mul_mul_comm] using hs
  have hprod : η ^ 2 * |inner ℝ b j| ^ 2 ≤ η * T * M^2 * D^2 := by
    have ht0 : 0 ≤ t := ht.1
    have htT : t ≤ T := ht.2
    have hnB : 0 ≤ ‖b‖ ^ 2 := sq_nonneg _
    have hnJ : 0 ≤ ‖j‖ ^ 2 := sq_nonneg _
    have hnormprod : ‖b‖ ^ 2 * ‖j‖ ^ 2 ≤ (t * M^2) *
        (∫ s, pair ball (J s) (J s) ∂dt T) :=
      mul_le_mul hb_bound hj_mono hnJ (mul_nonneg ht0 (sq_nonneg M))
    have htprod : (t * M^2) * (∫ s, pair ball (J s) (J s) ∂dt T) ≤
        (T * M^2) * (∫ s, pair ball (J s) (J s) ∂dt T) := by
      gcongr
    have hfirst := (mul_le_mul_of_nonneg_left (hinner_sq.trans (hnormprod.trans htprod))
      (sq_nonneg η))
    have hcoef : 0 ≤ η * T * M^2 := by positivity
    have hsecond := mul_le_mul_of_nonneg_left hdis hcoef
    calc
      η ^ 2 * |inner ℝ b j| ^ 2 ≤
          η^2 * ((T * M^2) * (∫ s, pair ball (J s) (J s) ∂dt T)) := hfirst
      _ = (η * T * M^2) *
          (η * (∫ s, pair ball (J s) (J s) ∂dt T)) := by ring
      _ ≤ (η * T * M^2) * D^2 := hsecond
      _ = η * T * M^2 * D^2 := by ring
  rw [hbal t ht]
  change |-2 * η * (∫ s, pair ball (B s) (J s) ∂dt t)| ≤ _
  rw [time_pair_eq_L2_inner hBt hJt]
  have habscoef : |-2 * η| = 2 * η := by rw [abs_of_nonpos (by linarith)]; ring
  rw [abs_mul, habscoef]
  have hsqrt : 0 ≤ Real.sqrt (η * T) := Real.sqrt_nonneg _
  have hetaT : 0 ≤ η * T := mul_nonneg hη.le hT.le
  have hsqrt_sq : (Real.sqrt (η * T)) ^ 2 = η * T := Real.sq_sqrt hetaT
  have hrhs : 0 ≤ 2 * M * D * Real.sqrt (η * T) := by positivity
  have hlhs : 0 ≤ 2 * η * |inner ℝ b j| := by positivity
  apply (sq_le_sq₀ hlhs hrhs).mp
  calc
    (2 * η * |inner ℝ b j|) ^ 2 = 4 * (η^2 * |inner ℝ b j|^2) := by ring
    _ ≤ 4 * (η * T * M^2 * D^2) := mul_le_mul_of_nonneg_left hprod (by norm_num)
    _ = 4 * M^2 * D^2 * (Real.sqrt (η*T))^2 := by rw [hsqrt_sq]; ring
    _ = (2 * M * D * Real.sqrt (η*T))^2 := by ring
end TaylorHelicity

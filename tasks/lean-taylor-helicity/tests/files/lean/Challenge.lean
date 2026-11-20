import HelicityDefinitions
noncomputable section
open MeasureTheory Filter Set
open scoped Topology ENNReal
namespace TaylorHelicity

/-- An unscored environment baseline. -/
theorem baseline_zero : Solenoidal ball (0 : Field) := by
  sorry

/-- Gauge invariance plus an explicit L2 stability estimate, even for unrelated gauges. -/
theorem gauge_stability :
    ∀ (A C B D : Field) (φ ψ : V → ℝ) (g h : Field),
      L2 ball A → L2 ball C → Solenoidal ball B → Solenoidal ball D →
      ScalarH1 ball φ g → ScalarH1 ball ψ h →
      pair ball (A + g) B = pair ball A B ∧
      |pair ball (A + g) B - pair ball (C + h) D| ≤
        l2 ball (A-C) * l2 ball B + l2 ball C * l2 ball (B-D) := by
  sorry

/-- Smooth resistive balance, derived from the induction PDE and conducting wall. -/
theorem smooth_balance :
    ∀ T η, 0 < T → 0 < η → ∀ S : SmoothResistive T η,
      HelicityBalance ball T η S.A S.B (fun t => curl (S.B t)) := by
  sorry

/-- A priori energy estimate; the balance is input, independently of smooth_balance. -/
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
  sorry

/-- Construct the analytic inverse and prove weak continuity, rather than assuming it. -/
theorem ball_curl_inverse :
    ∃ K : Field → H1Field ball, BoundedCurlInverse ball K ∧ HelicityWeakContinuous ball K := by
  sorry

/-- Space-time compactness and balance passage for the actual weak solution sequence. -/
theorem ball_ideal_compactness :
    ∀ T, 0 < T → ∀ W : WeakIdealLimit ball T,
      ∃ K : Field → H1Field ball, BoundedCurlInverse ball K ∧
        StrongSpaceTime ball T (fun n t => (K ((W.approximant n).b t)).val)
          (fun t => (K (W.b t)).val) ∧
        (∀ θ : ℝ → ℝ, ContDiff ℝ (⊤ : ℕ∞) θ → HasCompactSupport θ →
          tsupport θ ⊆ Ioo 0 T →
          Tendsto (fun n => ∫ t, θ t * pair ball
            (K ((W.approximant n).b t)).val ((W.approximant n).b t) ∂dt T) atTop
            (𝓝 (∫ t, θ t * pair ball (K (W.b t)).val (W.b t) ∂dt T))) ∧
        (∀ A : ℝ → H1Field ball, UniformPotentials ball T A W.b →
          ∃ c : ℝ, ∀ᵐ t ∂dt T, pair ball (A t).val (W.b t) = c) := by
  sorry

/-- The continuum theorem on every bounded simply connected C1,1 source domain. -/
theorem taylor_ideal_limit :
    ∀ Ω : Set V, SourceRegular Ω → ∀ T, 0 < T →
      ∀ W : WeakIdealLimit Ω T, ∀ A : ℝ → H1Field Ω,
        UniformPotentials Ω T A W.b →
          ∃ c : ℝ, ∀ᵐ t ∂dt T, pair Ω (A t).val (W.b t) = c := by
  sorry

end TaylorHelicity

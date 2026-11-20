import HelicityDefinitions

noncomputable section
open MeasureTheory Filter Set
open scoped Topology ENNReal

namespace TaylorHelicity

theorem baseline_zero : Solenoidal ball (0 : Field) := by
  refine ⟨?_, ?_⟩
  · unfold L2
    exact MemLp.zero
  · intro φ g _
    simp [pair]

end TaylorHelicity

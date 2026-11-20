import Mathlib.Analysis.InnerProductSpace.PiL2
import Mathlib.MeasureTheory.Measure.Haar.InnerProductSpace
import Mathlib.MeasureTheory.Function.L2Space
import Mathlib.MeasureTheory.Integral.Prod
import Mathlib.Analysis.Calculus.ContDiff.Basic
import Mathlib.AlgebraicTopology.FundamentalGroupoid.SimplyConnected
import Mathlib.Analysis.SpecialFunctions.Pow.Real

/-! Fixed continuum definitions. Functions are representatives; differential identities
and convergence use Lebesgue measure, never a finite mesh. Weak tangency is the
annihilator of all H1 gradients (distributional divergence zero and zero normal trace).
No curl inverse, compact embedding, helicity balance or limit theorem is supplied. -/
noncomputable section
open MeasureTheory Filter Set
open scoped Topology ENNReal

namespace TaylorHelicity

/-- Always exported to check compilation even when no rung is submitted. -/
theorem environment_guard : (0 : ℝ) = 0 := rfl

abbrev V := EuclideanSpace ℝ (Fin 3)
abbrev Field := V → V
abbrev Jacobian := Fin 3 → Field
abbrev Evolution := ℝ → Field
abbrev TimeJacobian := ℝ → Jacobian

def dx (Ω : Set V) : Measure V := volume.restrict Ω
def dt (T : ℝ) : Measure ℝ := volume.restrict (Ioo 0 T)
def ball : Set V := Metric.ball 0 1

def basis (j : Fin 3) : V := EuclideanSpace.single j 1

def dScalar (j : Fin 3) (f : V → ℝ) (x : V) : ℝ :=
  fderiv ℝ f x (basis j)
def grad (f : V → ℝ) (x : V) : V := WithLp.toLp 2 (fun j => dScalar j f x)
def jac (f : Field) (j : Fin 3) (x : V) : V := fderiv ℝ f x (basis j)
def curlJac (D : Jacobian) (x : V) : V :=
  WithLp.toLp 2 ![D 1 x 2 - D 2 x 1, D 2 x 0 - D 0 x 2, D 0 x 1 - D 1 x 0]
def curl (f : Field) : Field := curlJac (jac f)
def div (f : Field) (x : V) : ℝ := ∑ j, jac f j x j

def cross (a b : V) : V :=
  WithLp.toLp 2 ![a 1 * b 2 - a 2 * b 1, a 2 * b 0 - a 0 * b 2, a 0 * b 1 - a 1 * b 0]

def L2 (Ω : Set V) (f : Field) : Prop := MemLp f 2 (dx Ω)
def l2 (Ω : Set V) (f : Field) : ℝ := (eLpNorm f 2 (dx Ω)).toReal
def pair (Ω : Set V) (A B : Field) : ℝ := ∫ x, inner ℝ (A x) (B x) ∂dx Ω

def ScalarH1 (Ω : Set V) (φ : V → ℝ) (g : Field) : Prop :=
  MemLp φ 2 (dx Ω) ∧ L2 Ω g ∧
  ∀ (ψ : V → ℝ), ContDiff ℝ (⊤ : ℕ∞) ψ → HasCompactSupport ψ → tsupport ψ ⊆ Ω →
    ∀ j, (∫ x, φ x * dScalar j ψ x ∂dx Ω) = -(∫ x, g x j * ψ x ∂dx Ω)

def HasWeakJac (Ω : Set V) (A : Field) (D : Jacobian) : Prop :=
  L2 Ω A ∧ (∀ j, L2 Ω (D j)) ∧
  ∀ (ψ : V → ℝ), ContDiff ℝ (⊤ : ℕ∞) ψ → HasCompactSupport ψ → tsupport ψ ⊆ Ω →
    ∀ i j, (∫ x, A x i * dScalar j ψ x ∂dx Ω) = -(∫ x, D j x i * ψ x ∂dx Ω)

structure H1Field (Ω : Set V) where
  val : Field
  derivative : Jacobian
  weak_derivative : HasWeakJac Ω val derivative

def h1Norm (Ω : Set V) (A : H1Field Ω) : ℝ :=
  l2 Ω A.val + ∑ j, l2 Ω (A.derivative j)

def Solenoidal (Ω : Set V) (B : Field) : Prop :=
  L2 Ω B ∧ ∀ φ g, ScalarH1 Ω φ g → pair Ω g B = 0

def Potential (Ω : Set V) (A : H1Field Ω) (B : Field) : Prop :=
  curlJac A.derivative =ᵐ[dx Ω] B

def ZeroTrace (Ω : Set V) (A : H1Field Ω) : Prop :=
  ∃ f : ℕ → Field, (∀ n, ContDiff ℝ (⊤ : ℕ∞) (f n) ∧ HasCompactSupport (f n) ∧
    tsupport (f n) ⊆ Ω) ∧
    Tendsto (fun n => l2 Ω (f n - A.val) +
      ∑ j, l2 Ω (jac (f n) j - A.derivative j)) atTop (𝓝 0)

/-- Classical smooth induction data; all boundary conditions are pointwise. -/
structure SmoothResistive (T η : ℝ) where
  A : Evolution
  B : Evolution
  u : Evolution
  smoothA : ContDiff ℝ (⊤ : ℕ∞) (fun p : ℝ × V => A p.1 p.2)
  smoothB : ContDiff ℝ (⊤ : ℕ∞) (fun p : ℝ × V => B p.1 p.2)
  smoothU : ContDiff ℝ (⊤ : ℕ∞) (fun p : ℝ × V => u p.1 p.2)
  potential : ∀ t ∈ Icc 0 T, ∀ x ∈ ball, curl (A t) x = B t x
  divergence : ∀ t ∈ Icc 0 T, ∀ x ∈ ball, div (B t) x = 0
  tangent : ∀ t ∈ Icc 0 T, ∀ x, ‖x‖ = 1 → inner ℝ (B t x) x = 0
  noSlip : ∀ t ∈ Icc 0 T, ∀ x, ‖x‖ = 1 → u t x = 0
  conducting : ∀ t ∈ Icc 0 T, ∀ x, ‖x‖ = 1 → cross (curl (B t) x) x = 0
  induction : ∀ t ∈ Icc 0 T, ∀ x ∈ ball,
    deriv (fun s => B s x) t =
      curl (fun y => cross (u t y) (B t y)) x - η • curl (curl (B t)) x

def HelicityBalance (Ω : Set V) (T η : ℝ) (A B J : Evolution) : Prop :=
  ∀ t ∈ Icc 0 T, pair Ω (A t) (B t) - pair Ω (A 0) (B 0) =
    -2 * η * ∫ s in Ioo 0 t, pair Ω (B s) (J s)

def WeakL2 (Ω : Set V) (f : ℕ → Field) (g : Field) : Prop :=
  (∀ n, L2 Ω (f n)) ∧ L2 Ω g ∧
  ∀ v, L2 Ω v → Tendsto (fun n => pair Ω v (f n)) atTop (𝓝 (pair Ω v g))

def BoundedCurlInverse (Ω : Set V) (K : Field → H1Field Ω) : Prop :=
  (∃ C : ℝ, 0 < C ∧ ∀ B, Solenoidal Ω B →
    Potential Ω (K B) B ∧ h1Norm Ω (K B) ≤ C * l2 Ω B) ∧
  (∀ B C, Solenoidal Ω B → Solenoidal Ω C →
    (K (B + C)).val =ᵐ[dx Ω] (K B).val + (K C).val) ∧
  (∀ (a : ℝ) B, Solenoidal Ω B → (K (a • B)).val =ᵐ[dx Ω] a • (K B).val)

def HelicityWeakContinuous (Ω : Set V) (K : Field → H1Field Ω) : Prop :=
  ∀ Bn B, (∀ n, Solenoidal Ω (Bn n)) → Solenoidal Ω B → WeakL2 Ω Bn B →
    Tendsto (fun n => pair Ω (K (Bn n)).val (Bn n)) atTop (𝓝 (pair Ω (K B).val B))

def jointMeasure (Ω : Set V) (T : ℝ) : Measure (ℝ × V) := (dt T).prod (dx Ω)
def LInfinityL2 (Ω : Set V) (T : ℝ) (f : Evolution) : Prop :=
  AEStronglyMeasurable (fun p : ℝ × V => f p.1 p.2) (jointMeasure Ω T) ∧
  ∃ M : ℝ, 0 < M ∧ ∀ᵐ t ∂dt T, L2 Ω (f t) ∧ l2 Ω (f t) ≤ M

def SpaceTimeH1 (Ω : Set V) (T : ℝ) (f : Evolution) (D : TimeJacobian) : Prop :=
  MemLp (fun p : ℝ × V => f p.1 p.2) 2 (jointMeasure Ω T) ∧
  (∀ j, MemLp (fun p : ℝ × V => D p.1 j p.2) 2 (jointMeasure Ω T)) ∧
  ∀ᵐ t ∂dt T, HasWeakJac Ω (f t) (D t)

def WeaklyContinuous (Ω : Set V) (T : ℝ) (f : Evolution) : Prop :=
  ∀ v, L2 Ω v → ContinuousOn (fun t => pair Ω v (f t)) (Ico 0 T)

def TimeTest (T : ℝ) (θ : ℝ → ℝ) : Prop :=
  ContDiff ℝ (⊤ : ℕ∞) θ ∧ HasCompactSupport θ ∧ tsupport θ ⊆ Iio T

def jacPair (Ω : Set V) (D E : Jacobian) : ℝ := ∑ j, pair Ω (D j) (E j)
def transport (Ω : Set V) (u b : Field) (D : Jacobian) : ℝ :=
  ∫ x, ∑ j, (u x j * inner ℝ (u x) (D j x) - b x j * inner ℝ (b x) (D j x)) ∂dx Ω

def MomentumForm (Ω : Set V) (T ν : ℝ) (u b : Evolution) (D : TimeJacobian)
    (u0 : Field) : Prop :=
  ∀ v : H1Field Ω, ZeroTrace Ω v → Solenoidal Ω v.val →
    (∀ᵐ t ∂dt T, Integrable (fun x => ∑ j, (u t x j * inner ℝ (u t x) (v.derivative j x) -
      b t x j * inner ℝ (b t x) (v.derivative j x))) (dx Ω)) ∧
    ∀ θ, TimeTest T θ →
      Integrable (fun t => deriv θ t * pair Ω (u t) v.val) (dt T) ∧
      Integrable (fun t => θ t * transport Ω (u t) (b t) v.derivative) (dt T) ∧
      Integrable (fun t => θ t * jacPair Ω (D t) v.derivative) (dt T) ∧
      (∫ t, -deriv θ t * pair Ω (u t) v.val - θ t * transport Ω (u t) (b t) v.derivative +
        ν * θ t * jacPair Ω (D t) v.derivative ∂dt T) = θ 0 * pair Ω u0 v.val

def InductionForm (Ω : Set V) (T η : ℝ) (u b : Evolution) (D : TimeJacobian)
    (b0 : Field) : Prop :=
  ∀ w : H1Field Ω, Solenoidal Ω w.val →
    (∀ᵐ t ∂dt T, Integrable (fun x => inner ℝ (cross (b t x) (u t x))
      (curlJac w.derivative x)) (dx Ω)) ∧
    ∀ θ, TimeTest T θ →
      Integrable (fun t => deriv θ t * pair Ω (b t) w.val) (dt T) ∧
      Integrable (fun t => θ t * pair Ω (fun x => cross (b t x) (u t x))
        (curlJac w.derivative)) (dt T) ∧
      Integrable (fun t => θ t * pair Ω (curlJac (D t)) (curlJac w.derivative)) (dt T) ∧
      (∫ t, -deriv θ t * pair Ω (b t) w.val +
        θ t * pair Ω (fun x => cross (b t x) (u t x)) (curlJac w.derivative) +
        η * θ t * pair Ω (curlJac (D t)) (curlJac w.derivative) ∂dt T) =
        θ 0 * pair Ω b0 w.val

/-- The conducting boundary is natural in InductionForm: its test space reaches
    the boundary. The velocity trace is imposed by H1_0 closure separately. -/
structure LerayHopf (Ω : Set V) (T ν η : ℝ) where
  u : Evolution
  b : Evolution
  Du : TimeJacobian
  Db : TimeJacobian
  u0 : Field
  b0 : Field
  positive_viscosity : 0 < ν
  positive_resistivity : 0 < η
  initial_u : Solenoidal Ω u0
  initial_b : Solenoidal Ω b0
  values_u : ∀ t ∈ Ico 0 T, Solenoidal Ω (u t)
  values_b : ∀ t ∈ Ico 0 T, Solenoidal Ω (b t)
  energy_u : LInfinityL2 Ω T u
  energy_b : LInfinityL2 Ω T b
  sobolev_u : SpaceTimeH1 Ω T u Du
  sobolev_b : SpaceTimeH1 Ω T b Db
  noSlip : ∀ᵐ t ∂dt T, ∃ h : HasWeakJac Ω (u t) (Du t), ZeroTrace Ω ⟨u t, Du t, h⟩
  weakContinuous_u : WeaklyContinuous Ω T u
  weakContinuous_b : WeaklyContinuous Ω T b
  at_zero_u : u 0 =ᵐ[dx Ω] u0
  at_zero_b : b 0 =ᵐ[dx Ω] b0
  momentum : MomentumForm Ω T ν u b Du u0
  induction : InductionForm Ω T η u b Db b0
  energy : ∀ t ∈ Ioo 0 T,
    (pair Ω (u t) (u t) + pair Ω (b t) (b t)) / 2 +
      (∫ s in Ioo 0 t, ν * jacPair Ω (Du s) (Du s) +
        η * pair Ω (curlJac (Db s)) (curlJac (Db s))) ≤
      (pair Ω u0 u0 + pair Ω b0 b0) / 2

/-- Actual L1_t L2_x test functions, used to define weak-star convergence. -/
def L1L2 (Ω : Set V) (T : ℝ) (g : Evolution) : Prop :=
  AEStronglyMeasurable (fun p : ℝ × V => g p.1 p.2) (jointMeasure Ω T) ∧
  (∀ᵐ t ∂dt T, L2 Ω (g t)) ∧ Integrable (fun t => l2 Ω (g t)) (dt T)

def WeakStar (Ω : Set V) (T : ℝ) (fn : ℕ → Evolution) (f : Evolution) : Prop :=
  ∀ g, L1L2 Ω T g →
    Tendsto (fun n => ∫ t, pair Ω (g t) (fn n t) ∂dt T) atTop
      (𝓝 (∫ t, pair Ω (g t) (f t) ∂dt T))

structure WeakIdealLimit (Ω : Set V) (T : ℝ) where
  ν : ℕ → ℝ
  η : ℕ → ℝ
  approximant : ∀ n, LerayHopf Ω T (ν n) (η n)
  u : Evolution
  b : Evolution
  u0 : Field
  b0 : Field
  viscosity_zero : Tendsto ν atTop (𝓝 0)
  resistivity_zero : Tendsto η atTop (𝓝 0)
  initial_u : Solenoidal Ω u0
  initial_b : Solenoidal Ω b0
  weak_initial_u : WeakL2 Ω (fun n => (approximant n).u0) u0
  weak_initial_b : WeakL2 Ω (fun n => (approximant n).b0) b0
  energy_u : LInfinityL2 Ω T u
  energy_b : LInfinityL2 Ω T b
  tangent_u : ∀ᵐ t ∂dt T, Solenoidal Ω (u t)
  tangent_b : ∀ᵐ t ∂dt T, Solenoidal Ω (b t)
  weak_u : WeakStar Ω T (fun n => (approximant n).u) u
  weak_b : WeakStar Ω T (fun n => (approximant n).b) b

def UniformPotentials (Ω : Set V) (T : ℝ) (A : ℝ → H1Field Ω) (b : Evolution) : Prop :=
  AEStronglyMeasurable (fun p : ℝ × V => (A p.1).val p.2) (jointMeasure Ω T) ∧
  (∃ C : ℝ, ∀ᵐ t ∂dt T, h1Norm Ω (A t) ≤ C) ∧
  (∀ᵐ t ∂dt T, Potential Ω (A t) (b t))

def StrongSpaceTime (Ω : Set V) (T : ℝ) (fn : ℕ → Evolution) (f : Evolution) : Prop :=
  (∀ n, MemLp (fun p : ℝ × V => fn n p.1 p.2) 2 (jointMeasure Ω T)) ∧
  MemLp (fun p : ℝ × V => f p.1 p.2) 2 (jointMeasure Ω T) ∧
  Tendsto (fun n => (eLpNorm (fun p : ℝ × V => fn n p.1 p.2 - f p.1 p.2)
    2 (jointMeasure Ω T)).toReal) atTop (𝓝 0)

/-- C1,1 boundary via local rotated graph charts, with finitely many components. -/
def SourceRegular (Ω : Set V) : Prop :=
  IsOpen Ω ∧ Bornology.IsBounded Ω ∧ Ω.Nonempty ∧ IsSimplyConnected Ω ∧
  (Set.range (fun x : ↥(frontier Ω) => connectedComponentIn (frontier Ω) x.val)).Finite ∧
  ∀ z ∈ frontier Ω, ∃ r : ℝ, 0 < r ∧
    ∃ R : V ≃ₗᵢ[ℝ] V, ∃ f : (ℝ × ℝ) → ℝ, ContDiff ℝ 1 f ∧
      f (0, 0) = 0 ∧ (∃ K : NNReal, LipschitzOnWith K (fderiv ℝ f) (Metric.ball 0 r)) ∧
      ∀ x ∈ Metric.ball z r,
        (x ∈ Ω ↔ (R (x-z)) 2 < f ((R (x-z)) 0, (R (x-z)) 1))

end TaylorHelicity

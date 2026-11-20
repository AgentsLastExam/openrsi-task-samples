# Compute planning for Science tasks

Optional guidance when computational cost is material or uncertain. Reuse a
sufficient existing estimate and the CPU-method suggestions collected in Round 5;
this reference adds no separate questionnaire or required report format. Existing
budget ownership and execution-validation rules remain authoritative.

## Explain material costs

Base the estimate on the dominant work and its cost basis, including uncertainty.
Account for candidate production and a complete Judge round separately: a cheap
starter run may omit expensive evaluation paths. Include concurrency and peak
memory/storage where they change feasibility. Core-hours do not imply wall time
without a scaling basis; nested jobs, MPI ranks and library threads share resources.

Keep estimates distinct from measurements. An estimate outside the confirmed
budget calls for a contributor decision under existing scope rules, not automatic
rejection of a compute-heavy question or silent removal of scientific evidence.

## Consider optimization when useful

If cost threatens feasibility or efficiency is the research target, consult the
selected software's performance documentation. Supported parallelism, mature
accelerators or reuse of invariant work may help; none is required merely because
it is available. Judge gains against the actual workload and agreed accuracy.
An optimization does not authorize a change to fixed scientific conditions.

Carry forward contributor suggestions without requiring them to supply an
optimization. Independently assess suitable alternatives and explain the selected
implementation/configuration in existing handoff notes. Prepare bounded cases
for validation when adopting CPU optimizations that affect the runtime or cost
estimate. Validation compares the reference and each selected alternative before choosing
a configuration, and may update the task repo within its authorized budget.
The build-time choice is not frozen; report incomplete comparisons explicitly.
Do not implement every suggested method or solve the research problem as a
prerequisite. Keep methods reserved for research optional. See
[CPU optimization checks](science-execution-validation.md#cpu-optimization-checks)
for correctness, timing and budget decisions.

Optional starting points, only for tasks already using these packages:

- [LAMMPS performance](https://docs.lammps.org/Speed_measure.html) and
  [accelerators](https://docs.lammps.org/Speed_packages.html).
- [PySCF GPU support](https://pyscf.org/user/gpu.html).
- [Quantum ESPRESSO parallelization](https://www.quantum-espresso.org/Doc/pw_user_guide/node18.html).

Check applicability in the selected version; these links neither prescribe a
library nor promise a speedup. Source preparation estimates costs; authorized
execution validation measures them within its agreed scope.

## If speed is a scientific claim

Use a comparison that preserves the agreed correctness standard and distinguishes
the claimed gain from measurement variation. Relevant controls depend on the
claim: a kernel timing and an end-to-end timing establish different things.
A proof about computational complexity need not use wall-clock measurements.
Follow the existing [objective compatibility boundary](public-science-runtime.md#preserve-the-scientific-objective);
this guidance adds no scoring mode or universal speedup threshold.

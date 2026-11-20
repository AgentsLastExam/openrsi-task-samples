"""The d153 environment route (WP-v3-4 of V3_PLAN.md, decision 8 the fallback).

An operator service outside Work, reached from Work only through the egress
gateway (``/envroute/...`` on the gateway, ``environment/tools/envroute.py`` in
Work). It runs the AutoEnvScaling proposer (GPT-6.1 Sol in Codex 0.162.1 at
reasoning effort xhigh, its model calls through the operator's gateway on a
ChatGPT login, an API key the backup only) in Daytona sandboxes of an
organization of its own, admits what the proposer writes (the AutoEnvScaling
validation, the canary step, the 13 word contamination rule against
Terminal-Bench 2.1 and SWE-bench Verified, the d153 screens and an offline
verify), builds each admitted environment's image, admits its digest through
the image gate and returns the task tree, the image pin, the admission report
and an Ed25519 signed receipt.

Work's requests are structured only: an assignment names a parent
environment and a direction (harder or simpler), a revision names a chain and
a direction, a build names a gateway file receipt (and, for an archive of
many tasks, a task member of that archive). No other field and no free text
reaches the proposer, and the route takes no rollouts from Work.

Modules: ``schema`` (request rules), ``config`` (the operator's route
configuration), ``canary``, ``contamination`` and ``screens`` (the d153 checks),
``tree`` (task tree digests and archives), ``sandboxes`` (the live cap and the
round cap), ``budget`` (budgets and the login's plan check), ``imaging`` (image
build, registry reads, image gate admission), ``sources`` (gateway receipts and
the pinned converters of ``build``), ``ports`` (what the core needs from
AutoEnvScaling and Daytona), ``service`` (chains, admission, receipts), ``server``
(the HTTP service the gateway forwards to), ``prompt`` (the d153 episode
prompt), ``aes_adapter`` (the AutoEnvScaling fork glue, imported only by the
running service) and ``__main__`` (the command line). See README.md.
"""

VERSION = "d153-envroute/1"

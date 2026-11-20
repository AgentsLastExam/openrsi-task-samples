"""d153nel: the d153 additions around NeMo Evaluator 230c8411 and Harbor 0.3.0.

The library exists twice with identical bytes: ``environment/tools/d153nel``
(visible to Work, inside the task image, used by the dev proxy) and
``tests/d153nel`` (the Judge copy). Its modules are

* ``register``: hooks H1 to H4, installed by ``register.install(pins_path)``
  after every pinned NeMo Evaluator, Harbor and recipe file hashed equal to
  ``nel-pins.json``;
* ``ledger_tag``: the header only request interceptor ``d153_ledger_tag``;
* ``configgen``: the NeMo Evaluator config of one shard, made from the Gym
  recipe copies under ``gym/``;
* ``entry``: the NeMo Evaluator process entry of a shard;
* ``backend``, ``broker``, ``pins``, ``relay``, ``layers``, ``pymirror``,
  ``pymirrord``: the sandbox side (other work packages).

Importing the package imports nothing else, so the pin check runs before
any NeMo Evaluator or Harbor module is loaded.
"""

__all__: list[str] = []

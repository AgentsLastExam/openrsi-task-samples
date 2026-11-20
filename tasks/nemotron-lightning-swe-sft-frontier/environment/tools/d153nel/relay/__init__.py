"""Model only relay d153r/2 (DESIGN_v3 5.5, interface I2).

* ``frames``: the wire format, shared by both ends (standard library only).
* ``relayd``: the in sandbox daemon, run as ``python3.11 -I -S relayd.py``
  next to ``frames.py``.
* ``channel``: the Judge side, ``RelayChannel``.
* ``replay``: byte exact replay of recorded requests (test T3).

Importing the package imports nothing else.
"""

__all__: list[str] = []

"""Operator monitoring of d153 pilot and official runs (decision 17 b and c).

Operator tooling: never part of Work or the Judge, standard library only,
and read only towards the run (the watcher's one action is the harness's
own end of a run). See README.md.

    watch    stop a run cleanly after its Nth scored round (``watch.py``)
    report   one timeline of every source after the fact, with alerts and
             a digest per period (``timeline.py``)
    live     the same while the run goes on, optionally sampling the node
"""

VERSION = "d153-monitor/1"

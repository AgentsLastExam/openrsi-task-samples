"""Start NeMo Evaluator's adapter proxy from captured keyword arguments.

Used inside a recording sandbox (M1 rig): the job side NEL run captures the
exact ``start_adapter_proxy`` arguments its orchestrator built from the
recipe (interceptor chain, extra body, timeouts, key, model id), and this
script starts the same proxy code with the same arguments next to
OpenHands, with only the upstream URL and the port replaced and without
the job's model traffic store.
"""

import json
import sys
import time


def main() -> int:
    kwargs = json.load(open(sys.argv[1]))
    ready = sys.argv[2]
    from nemo_evaluator.adapters.proxy import start_adapter_proxy

    handle = start_adapter_proxy(**kwargs)
    with open(ready + ".tmp", "w") as stream:
        stream.write(str(handle.port))
    import os

    os.replace(ready + ".tmp", ready)
    print(f"proxy ready on {handle.port}", flush=True)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    sys.exit(main())

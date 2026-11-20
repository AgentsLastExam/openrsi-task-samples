"""Operator egress gateway of d153 v2 (DESIGN_v3 7.4, 7.7, 7.8; work package 12; decisions 10 and 15).

Work stays harness no-network; its only pinned endpoint is this gateway,
which serves /agent (the Work agent's provider, a Claude OAuth token for
Claude Code), /hf (read only discovery of every dataset and model outside the
benchmark deny list, downloads of any license clear dataset and of selection
models at pinned commits), /pypi (the current index minus benchmark
packages), /arxiv (read only), /teacher/<name>, /receipts, /envroute (version 3: the
environment route's structured requests, forwarded to the operator's route
service, setup/env_route), and, during the
online verify gate only, /pypi-asof and a logging CONNECT proxy. GitHub stays
blocked. See README.md.
"""

VERSION = "d153-egress/1"

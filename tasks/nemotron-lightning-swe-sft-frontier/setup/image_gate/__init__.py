"""d153 image gate: Work's only image registry (DESIGN_v3 7.3).

A pull only OCI distribution endpoint in denylist mode in front of the public
registries. It refuses the 500 SWE-bench Verified and 89 Terminal-Bench 2.1
benchmark images (by repository, tag, index, amd64 and child digests, config
and content layers) and copies of them, serves everything else digest
preserving with upstream authentication, and logs every request for the
post run pull audit. See README.md in this directory.
"""

__all__ = ["audit", "cli", "config", "denylist", "policy", "refs", "server", "upstream"]

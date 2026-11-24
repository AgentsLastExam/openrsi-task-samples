# Python 3.11, standard library only. The verifier starts from this same image with only the
# agent's /workspace/candidate, so nothing the agent installs reaches it. The rubrics and the
# Judge are not copied here; the agent reads them at /opt/validation.
FROM node:24.15.0-bookworm-slim@sha256:4e6b70dd6cbfc88c8157ba19aa3d9f9cce6ba4703576d55459e45efcbc9c5f5d AS node
FROM python@sha256:a36c24f9cbdf4fd0f52d67f0823eeac19c2028c637cecc392d97f980d4fec56b
ENV PYTHONDONTWRITEBYTECODE=1

COPY starter/ /opt/science/starter/

WORKDIR /workspace
# Node.js, as in Orbit's bases, for the agent programs that a Harness or an Agent Judge installs
# with npm.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && npm --version
# The Sandbox runs as long as this command does; the base image's own ends at once.
CMD ["sleep", "infinity"]

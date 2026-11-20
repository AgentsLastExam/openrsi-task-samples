FROM ubuntu:24.04

ARG RUNNER_VERSION=2.337.0
ARG RUNNER_SHA256=70920811a4f8ad4328818682bca5c6469c1c942fab52448868071d0063816613
ARG RUNNER_UID=1001
ARG RUNNER_GID=1000
ARG NODE_VERSION=24.19.0
ARG NODE_SHA256=14b342e71204f811bde6153be8e04b62aef63c236fef92b55f9c83154b409647
ARG CODEX_VERSION=0.156.0

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install --no-install-recommends -y \
        bubblewrap \
        ca-certificates \
        curl \
        git \
        gh \
        jq \
        python3 \
        python3-pip \
        python3-yaml \
        sudo \
        xz-utils \
    && chmod 4755 /usr/bin/bwrap \
    && rm -rf /var/lib/apt/lists/*

RUN curl --fail --location --show-error --silent \
        "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
        --output /tmp/node.tar.xz \
    && printf '%s  %s\n' "$NODE_SHA256" /tmp/node.tar.xz | sha256sum -c - \
    && tar --extract --xz --file /tmp/node.tar.xz --directory /usr/local --strip-components=1 \
    && rm /tmp/node.tar.xz \
    && npm install --global "@openai/codex@${CODEX_VERSION}" \
    && npm cache clean --force \
    && test "$(node --version)" = "v${NODE_VERSION}" \
    && test "$(codex --version)" = "codex-cli ${CODEX_VERSION}"

RUN existing_user="$(getent passwd 1000 | cut -d: -f1 || true)" \
    && if test -n "$existing_user"; then userdel -r "$existing_user"; fi \
    && existing_group="$(getent group "$RUNNER_GID" | cut -d: -f1 || true)" \
    && if test -n "$existing_group"; then groupdel "$existing_group"; fi \
    && groupadd --gid "$RUNNER_GID" runner \
    && useradd --uid "$RUNNER_UID" --gid runner --create-home \
        --home-dir /home/runner --shell /bin/bash runner

WORKDIR /opt/actions-runner

RUN curl --fail --location --show-error --silent \
        "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-x64-${RUNNER_VERSION}.tar.gz" \
        --output /tmp/actions-runner.tar.gz \
    && printf '%s  %s\n' "$RUNNER_SHA256" /tmp/actions-runner.tar.gz \
        | sha256sum -c - \
    && tar --extract --gzip --file /tmp/actions-runner.tar.gz \
    && rm /tmp/actions-runner.tar.gz \
    && ./bin/installdependencies.sh \
    && chown -R runner:runner /opt/actions-runner

RUN printf '%s\n' 'runner ALL=(ALL) NOPASSWD: ALL' \
        > /etc/sudoers.d/runner \
    && chmod 0440 /etc/sudoers.d/runner \
    && visudo -cf /etc/sudoers.d/runner

COPY --chown=root:root entrypoint.sh /usr/local/bin/rsi-runner-entrypoint
RUN chmod 0555 /usr/local/bin/rsi-runner-entrypoint

USER runner
ENTRYPOINT ["/usr/local/bin/rsi-runner-entrypoint"]

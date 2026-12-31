FROM node:22-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS node

FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

ARG TARGETARCH
# renovate: datasource=npm depName=@anthropic-ai/claude-code
ARG CLAUDE_CODE_VERSION=2.1.358
# renovate: datasource=npm depName=@earendil-works/pi-coding-agent
ARG PI_VERSION=1.11.0
# renovate: datasource=github-releases depName=cli/cli extractVersion=^v(?<version>.+)$
ARG GH_VERSION=2.103.0

# OpenShell requires iproute2, nftables and a user named sandbox.
RUN apt-get update \
  && apt-get install -y --no-install-recommends \
    bubblewrap ca-certificates curl git iproute2 lsof nftables procps tmux \
  && rm -rf /var/lib/apt/lists/* \
  && groupadd -g 1000660000 sandbox \
  && useradd -m -d /sandbox -u 1000660000 -g sandbox sandbox \
  && chmod 755 /sandbox

# Omnigent reads files inside Pi's npm package and runs helpers with Node, so Pi's standalone
# binary is not a replacement.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
  && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
  && npm install -g --no-audit --no-fund \
    "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    "@earendil-works/pi-coding-agent@${PI_VERSION}" \
  && npm cache clean --force \
  && curl -fsSL "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${TARGETARCH}.tar.gz" \
    | tar -xz -C /usr/local/bin --strip-components=2 "gh_${GH_VERSION}_linux_${TARGETARCH}/bin/gh" \
  # These updates automerge, so a release that cannot start has to fail the build.
  && claude --version \
  && pi --version \
  && gh --version

COPY requirements.txt /tmp/requirements.txt
# On Kubernetes, OpenShell copies /sandbox to a volume and lets a sandbox write only there and
# to /tmp, so the venv lives in it. The Claude SDK bundles a second Claude Code, which is
# removed because Omnigent prefers the one installed above.
RUN python -m venv /sandbox/.venv \
  && /sandbox/.venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt \
  && rm /sandbox/.venv/lib/python*/site-packages/claude_agent_sdk/_bundled/claude \
  && chown -R sandbox:sandbox /sandbox/.venv \
  && echo 'export PATH="/sandbox/.venv/bin:${PATH}"' > /etc/profile.d/omnigent-venv.sh \
  && rm /tmp/requirements.txt

ENV VIRTUAL_ENV=/sandbox/.venv \
  IS_SANDBOX=1 \
  PYTHONUNBUFFERED=1 \
  PATH=/sandbox/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

COPY policy.yaml /etc/openshell/policy.yaml
WORKDIR /sandbox
CMD ["sleep", "infinity"]

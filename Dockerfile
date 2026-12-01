# The agent, the tool server and the approval app (ADR 0008, 0013), as Container Apps runs them. ACCESS_AGENT_APP
# picks which one a container serves (src/access_agent/serve.py); the agent is the default.
#
#   docker build -t access-request-agent .
#   docker run --rm -p 8000:8000 -e ANTHROPIC_API_KEY access-request-agent
#
# The base is pinned by digest. Dependabot (or a person) moves it; a rebuild never picks up a new one by itself.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    STATE_DIR=/state

# Security fixes Debian has shipped since the base image was built.
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY policy ./policy
# The release gate's tasks and the price list. The test set stays out: the gate never runs it (ADR 0010).
COPY tasks/tasks.jsonl tasks/dev-probes.jsonl tasks/prices.toml ./tasks/
# Editable, so the package finds policy/rules.toml beside src/ as it does in a checkout.
RUN pip install -e ".[foundry,azure,serve]" \
    && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin agent \
    && mkdir -p /state && chown agent /state

# The commit this image was built from, for the traces' vcs.ref.head.revision.
ARG GIT_COMMIT=unknown
ENV GIT_COMMIT=${GIT_COMMIT}

USER 10001
EXPOSE 8000
CMD ["uvicorn", "--factory", "access_agent.serve:create_app", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]

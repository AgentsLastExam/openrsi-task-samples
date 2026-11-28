# Python 3.11, standard library only. The verifier starts from this same image with only the
# agent's /workspace/candidate, so nothing the agent installs reaches it. The rubrics and the
# Judge are not copied here; the agent reads them at /opt/validation.
FROM python@sha256:a36c24f9cbdf4fd0f52d67f0823eeac19c2028c637cecc392d97f980d4fec56b
ENV PYTHONDONTWRITEBYTECODE=1

COPY starter/ /opt/science/starter/

WORKDIR /workspace
# The Sandbox runs as long as this command does; the base image's own ends at once.
CMD ["sleep", "infinity"]

FROM python:3.15-slim
# Security updates for the Debian base; pip is not needed at runtime and carries its own CVEs.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* \
 && python -m pip uninstall -y pip setuptools wheel 2>/dev/null; \
    useradd --uid 1000 --no-create-home bridge
COPY bridge.py /app/bridge.py
USER 1000
EXPOSE 8085
HEALTHCHECK --interval=60s --timeout=5s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8085/health', timeout=4)"]
CMD ["python", "-I", "/app/bridge.py"]

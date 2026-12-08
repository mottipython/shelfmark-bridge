FROM python:3.15-slim
RUN useradd --uid 1000 --no-create-home bridge
COPY bridge.py /app/bridge.py
USER 1000
EXPOSE 8085
HEALTHCHECK --interval=60s --timeout=5s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8085/health', timeout=4)"]
CMD ["python", "-I", "/app/bridge.py"]

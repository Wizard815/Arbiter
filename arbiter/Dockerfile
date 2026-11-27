# Build from the repository root:  docker build -f arbiter/Dockerfile -t arbiter .
FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY media_doctor/lib/doctor.py /app/doctor.py
COPY arbiter/arbiter /app/arbiter
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 ARBITER_PROFILE=/config/profile.toml
EXPOSE 8095
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8095/healthz',timeout=4)"
CMD ["python", "-m", "arbiter"]

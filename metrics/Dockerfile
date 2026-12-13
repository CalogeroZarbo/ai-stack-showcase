# metrics-collector (H-01): python-slim base; the nvidia container runtime
# (set daemon-wide on this host and requested via deploy reservations below)
# injects nvidia-smi + libnvidia-ml into ANY image that asks for GPUs — same
# mechanism hermes-agent-core uses. No CUDA image needed for NVML sampling.
FROM python:3.13-slim

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

# nice is coreutils (present); ionice ships in util-linux (absent in slim).
RUN apt-get update \
    && apt-get install -y --no-install-recommends util-linux \
    && rm -rf /var/lib/apt/lists/*

COPY metrics_collector.py /app/metrics_collector.py

# Long-running sampler; writes only to the mounted data dir.
ENTRYPOINT ["python", "/app/metrics_collector.py"]

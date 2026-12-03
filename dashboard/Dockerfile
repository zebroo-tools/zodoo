# odoo_metrics_exporter — small Prometheus exporter for Odoo-specific metrics
# that no off-the-shelf exporter provides: worker settings, filestore size,
# mail throughput, queue-job and cron health.
FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1

# du(1) for filestore sizing is part of coreutils (already present in slim).
COPY exporter/requirements.txt /app/requirements.txt
# pip is only needed at build time. It vendors its own urllib3, msgpack and
# pkg_resources, which security scanners report against the image, so it is
# removed once the requirements are installed.
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && pip uninstall -y pip

COPY exporter/app.py /app/app.py
WORKDIR /app

EXPOSE 9333
CMD ["python", "/app/app.py"]

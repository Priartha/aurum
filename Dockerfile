FROM python:3.12-slim
WORKDIR /opt/aurum
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 AURUM_HOST=0.0.0.0 AURUM_DB=/var/lib/aurum/aurum.db
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip check \
    && useradd --system --uid 10001 --no-create-home aurum \
    && install -d -o aurum -g aurum /var/lib/aurum
COPY app/ app/
COPY web/ web/
COPY tools/ tools/
COPY data/calibration.json data/calibration.json
USER aurum
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=4)"
CMD ["python", "-m", "app"]

FROM python:3.14-alpine@sha256:9d944bbbe74e157fd2489f44c5217fdf29c5edde90a11f1a99626570ae0ce193

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.txt
COPY . .

USER nobody
HEALTHCHECK --interval=60s --start-period=30s --timeout=10s CMD ["python", "-m", "pinepods_plugin.health"]
CMD ["python", "plugin.py"]

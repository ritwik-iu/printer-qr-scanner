FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=5000 \
    DATA_DIR=/var/data

WORKDIR /app

# Optional LibreOffice for high-fidelity DOCX -> PDF conversion
RUN apt-get update && apt-get install -y --no-install-recommends \
    libreoffice-writer \
    fonts-dejavu \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p /var/data

EXPOSE 5000

CMD ["sh", "-c", "gunicorn -w 1 --threads 8 --bind 0.0.0.0:${PORT} wsgi:app"]

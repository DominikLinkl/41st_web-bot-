FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    DISABLE_GIT_PUSH=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# läuft als normaler User (UID 1000 = erster Benutzer auf dem Server), nicht als root
USER 1000:1000
CMD ["python", "main.py"]

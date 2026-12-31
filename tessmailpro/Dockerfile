FROM python:3.12-slim
ENV TZ=Europe/Paris PYTHONUNBUFFERED=1
# navigateur invisible (Chromium de Debian) qui garde la session Outlook ouverte
RUN apt-get update && apt-get install -y --no-install-recommends chromium fonts-liberation fonts-noto-color-emoji tesseract-ocr tesseract-ocr-fra \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir tzdata playwright pypdf pillow pywebpush openpyxl
# Chromium ne gère pas de compte Google lui-même : sans ça, il déconnecte Google à chaque démarrage
RUN mkdir -p /etc/chromium/policies/managed && echo '{"BrowserSignin": 0}' > /etc/chromium/policies/managed/mystore.json
WORKDIR /app
COPY server.py owa.py work.py app.py ./
COPY web ./web
CMD ["python3", "/app/server.py"]

# Imagen oficial de Playwright: incluye Chromium + todas las deps de sistema
FROM mcr.microsoft.com/playwright/python:v1.61.0-noble

# xvfb: display virtual para correr Chromium en modo headed (Cloudflare
# detecta y bloquea el modo headless en Linux)
RUN apt-get update \
    && apt-get install -y --no-install-recommends xvfb \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# Entrypoint: levanta Xvfb y luego uvicorn como proceso principal (exec).
# Se genera con printf para evitar problemas de fin de línea CRLF (Windows).
RUN printf '#!/bin/sh\nXvfb :99 -screen 0 1280x1024x24 &\nexport DISPLAY=:99\nexec uvicorn app.main:app --host 0.0.0.0 --port 8000\n' > /entrypoint.sh \
    && chmod +x /entrypoint.sh

EXPOSE 8000

CMD ["/entrypoint.sh"]

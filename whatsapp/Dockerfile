# Location Automate — WhatsApp sidecar (whatsapp-web.js on headless Chromium)
FROM node:20-slim

# Chromium + the libraries whatsapp-web.js/puppeteer need to run it headless.
RUN apt-get update && apt-get install -y --no-install-recommends \
      chromium \
      ca-certificates fonts-liberation \
      libnss3 libatk-bridge2.0-0 libatk1.0-0 libcups2 libdrm2 libxkbcommon0 \
      libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libasound2 \
      libpango-1.0-0 libcairo2 \
    && rm -rf /var/lib/apt/lists/*

# Let puppeteer use the system Chromium instead of downloading its own.
ENV PUPPETEER_SKIP_DOWNLOAD=true
ENV CHROME_PATH=/usr/bin/chromium

WORKDIR /app
COPY package.json ./
RUN npm install --omit=dev
COPY server.js ./

# Persisted WhatsApp session lives here (mount a volume).
RUN mkdir -p /data/wwebjs_auth
ENV WA_DATA_DIR=/data/wwebjs_auth

EXPOSE 3000
CMD ["node", "server.js"]

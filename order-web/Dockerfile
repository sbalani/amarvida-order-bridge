FROM node:24-alpine
WORKDIR /app
COPY order-web/package*.json order-web/
RUN cd order-web && npm ci --omit=dev --ignore-scripts --no-audit --no-fund
COPY order-web/ order-web/
COPY integration/quotation-contract.js integration/quotation-contract.js
USER node
EXPOSE 8080
CMD ["node", "order-web/server.js"]

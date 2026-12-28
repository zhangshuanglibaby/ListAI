FROM node:24-alpine AS build

WORKDIR /app

COPY package.json ./package.json
RUN npm install --no-audit --no-fund

COPY index.html vite.config.ts tsconfig.json ./
COPY src ./src

RUN npm run build

FROM node:24-alpine AS runtime

ENV NODE_ENV=production \
    HOST=0.0.0.0 \
    PORT=5173 \
    API_UPSTREAM=http://api:8000

WORKDIR /app

COPY --from=build /app/dist ./dist
COPY server.mjs ./server.mjs

USER node

EXPOSE 5173

CMD ["node", "server.mjs"]

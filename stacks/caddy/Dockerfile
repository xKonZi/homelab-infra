# Stage 1: Build Caddy with the Cloudflare DNS-01 module
FROM caddy:2.11-builder-alpine AS builder

RUN xcaddy build \
    --with github.com/caddy-dns/cloudflare

# Stage 2: Minimal runtime image containing only the custom binary
FROM caddy:2.11-alpine

COPY --from=builder /usr/bin/caddy /usr/bin/caddy

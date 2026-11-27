# The config is baked into the image instead of bind-mounted: identical behaviour on every host
# (no Windows path or file-sync issues), and the config is validated at build time.
FROM nginx:1.28-alpine
COPY nginx.conf /etc/nginx/nginx.conf
RUN nginx -t

# nginx/Dockerfile
FROM nginx:alpine

# Remove default config and add our own
RUN rm /etc/nginx/conf.d/default.conf || true

COPY default.conf /etc/nginx/conf.d/default.conf

# (Optional) Explicitly expose 80 (image already does this)
EXPOSE 80

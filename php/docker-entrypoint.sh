#!/bin/sh
set -eu

SERVICE_NAME="${SERVICE_NAME:-fx}"
SERVICE_PORT="${SERVICE_PORT:-8005}"
DOC_ROOT="/app/php/${SERVICE_NAME}"

if [ ! -f "${DOC_ROOT}/index.php" ]; then
  echo "Unknown PHP service: ${SERVICE_NAME}" >&2
  exit 1
fi

printf "Listen %s\n" "${SERVICE_PORT}" > /etc/apache2/ports.conf

cat > /etc/apache2/sites-available/000-default.conf <<EOF
<VirtualHost *:${SERVICE_PORT}>
    DocumentRoot ${DOC_ROOT}
    DirectoryIndex index.php

    <Directory ${DOC_ROOT}>
        Options -Indexes +FollowSymLinks
        AllowOverride None
        Require all granted
        CGIPassAuth On
        SetEnvIf Authorization "(.*)" HTTP_AUTHORIZATION=\$1
        FallbackResource /index.php
        RewriteEngine On
        RewriteCond %{REQUEST_URI} !^/index\.php$
        RewriteRule ^ /index.php [QSA,L]
    </Directory>

    ErrorLog \${APACHE_LOG_DIR}/error.log
    CustomLog \${APACHE_LOG_DIR}/access.log combined
</VirtualHost>
EOF

attempt=1
max_attempts=30
until php "${DOC_ROOT}/index.php" --setup; do
  if [ "${attempt}" -ge "${max_attempts}" ]; then
    echo "Failed to initialize database for ${SERVICE_NAME} after ${max_attempts} attempts." >&2
    exit 1
  fi
  echo "Waiting for MySQL to run ${SERVICE_NAME} --setup (attempt ${attempt}/${max_attempts})..."
  attempt=$((attempt + 1))
  sleep 2
done

exec "$@"

FROM php:8.2-apache

RUN docker-php-ext-install pdo_mysql bcmath \
    && a2enmod rewrite headers setenvif \
    && printf "date.timezone = Asia/Ho_Chi_Minh\nexpose_php = Off\n" > /usr/local/etc/php/conf.d/kthdv.ini

WORKDIR /app

COPY php ./php
COPY giao_dien/admin.html giao_dien/user.html ./giao_dien/
COPY config.example.json ./config.example.json
COPY php/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN sed -i 's/\r$//' /usr/local/bin/docker-entrypoint.sh \
    && chmod +x /usr/local/bin/docker-entrypoint.sh

ENV SERVICE_NAME=fx \
    SERVICE_PORT=8005 \
    AUTO_SETUP=1

EXPOSE 8005 8006

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["apache2-foreground"]

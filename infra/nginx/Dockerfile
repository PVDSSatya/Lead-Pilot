FROM alpine:3.25

RUN apk upgrade --no-cache \
    && apk add --no-cache nginx \
    && ln -sf /dev/stdout /var/log/nginx/access.log \
    && ln -sf /dev/stderr /var/log/nginx/error.log \
    && sed -i '/ssl_session_/d' /etc/nginx/nginx.conf \
    && rm -rf /etc/nginx/http.d/default.conf

EXPOSE 80 443

STOPSIGNAL SIGQUIT

CMD ["nginx", "-g", "daemon off;"]

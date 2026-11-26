# Per-run egress proxy. The spawner mounts a generated tinyproxy.conf and
# filter over /etc/tinyproxy at start. CONNECT is limited there to port 443
# and to the hosts in the project config (api.anthropic.com for algoinst).

FROM alpine:3.20

RUN apk add --no-cache tinyproxy \
    && command -v nc \
    && command -v tinyproxy

EXPOSE 8888

CMD ["tinyproxy", "-d", "-c", "/etc/tinyproxy/tinyproxy.conf"]

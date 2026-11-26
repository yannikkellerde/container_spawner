"""tinyproxy config for a per-run egress proxy.

The proxy is the only path off an internal network. It accepts CONNECT to
port 443 and only for the hosts named here. Anything else, including IP
literals and private addresses, is denied.
"""

import re

_HOST = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


class ProxyConfigError(Exception):
    pass


def validate_hosts(hosts: list[str]) -> tuple[str, ...]:
    if not hosts:
        raise ProxyConfigError("egress allowlist is empty")
    cleaned = []
    for host in hosts:
        name = host.strip().lower().rstrip(".")
        if not _HOST.fullmatch(name) or all(label.isdigit() for label in name.split(".")):
            raise ProxyConfigError(f"egress host is not a domain name: {host!r}")
        cleaned.append(name)
    return tuple(cleaned)


def render(hosts: tuple[str, ...]) -> tuple[str, str]:
    """Return ``(tinyproxy.conf, filter)``."""
    patterns = "\n".join(rf"^{re.escape(host)}(:443)?$" for host in hosts) + "\n"
    conf = """\
Port 8888
Listen 0.0.0.0
Timeout 86400
LogLevel Info
PidFile "/tmp/tinyproxy.pid"
MaxClients 32
Allow 10.0.0.0/8
Allow 172.16.0.0/12
Allow 192.168.0.0/16
ConnectPort 443
Filter "/etc/tinyproxy/filter"
FilterDefaultDeny Yes
FilterType ere
DisableViaHeader Yes
"""
    return conf, patterns

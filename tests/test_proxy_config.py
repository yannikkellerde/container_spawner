import pytest

from container_spawner.proxy_config import ProxyConfigError, render, validate_hosts


def test_filter_allows_only_the_named_host():
    hosts = validate_hosts(["api.anthropic.com"])
    conf, filt = render(hosts)
    assert "FilterDefaultDeny Yes" in conf
    assert "FilterType ere" in conf
    assert "ConnectPort 443" in conf
    assert "ConnectPort 80" not in conf
    assert filt == "^api\\.anthropic\\.com(:443)?$\n"
    assert ".*" not in filt
    for blocked in ("127.0.0.1", "172.17.0.1", "api.anthropic.com.evil.com"):
        assert blocked not in filt


def test_ip_literals_and_single_labels_are_rejected():
    with pytest.raises(ProxyConfigError):
        validate_hosts(["127.0.0.1"])
    with pytest.raises(ProxyConfigError):
        validate_hosts(["localhost"])
    with pytest.raises(ProxyConfigError):
        validate_hosts([])

"""验证安全网络检查、连接固定、跳转和代理策略。"""
from types import SimpleNamespace
import time
from unittest.mock import Mock

import pytest

from scientist_core.research import dataset_sources as sources


def _dns(ip):
    return [(None, None, None, None, (ip, 443))]


@pytest.mark.parametrize("address", [
    "http://publisher.example/file.csv", "https://user@publisher.example/file.csv",
    "https://publisher.example:8443/data.csv", "https://publisher.example/file.csv?auth=unused",
])
def test_rejects_unsafe_url_before_dns(monkeypatch, address):
    dns = Mock()
    monkeypatch.setattr(sources.socket, "getaddrinfo", dns)
    with pytest.raises(ValueError):
        with sources.open_public_dataset(address, time.monotonic() + 5, allowed_host="publisher.example"):
            pytest.fail("invalid URL")
    dns.assert_not_called()


def test_mixed_dns_answers_are_rejected(monkeypatch):
    monkeypatch.setattr(sources.socket, "getaddrinfo", lambda *_, **kw: _dns("8.8.8.8") + _dns("127.0.0.1"))
    with pytest.raises(ValueError, match="公网"):
        sources._check_endpoint("https://publisher.example/data.csv", allowed_host="publisher.example")


@pytest.mark.parametrize("proxy_url", [None, "http://proxy.example:8080", "https://proxy.example:8443"])
def test_connect_uses_vetted_ip_and_certificate_for_target(monkeypatch, proxy_url):
    if proxy_url:
        monkeypatch.setenv("SCIENTIST_DATASET_PROXY", proxy_url)
    else:
        monkeypatch.delenv("SCIENTIST_DATASET_PROXY", raising=False)
    monkeypatch.setattr(sources.socket, "getaddrinfo", lambda *_, **kw: _dns("8.8.8.8"))
    connector = Mock()
    connector.return_value.getresponse.return_value = SimpleNamespace(status=200, close=Mock())
    monkeypatch.setattr(sources, "HTTPSConnection", connector)
    with sources.open_public_dataset("https://publisher.example/data.csv", time.monotonic() + 5,
                                     allowed_host="publisher.example",
                                     headers={"Authorization": "irrelevant", "Cookie": "irrelevant"}):
        pass
    target = "proxy.example" if proxy_url else "8.8.8.8"
    assert connector.call_args.args[0] == target
    assert connector.call_args.kwargs["server_hostname"] == "publisher.example"
    assert connector.call_args.kwargs["assert_hostname"] == "publisher.example"
    if proxy_url:
        connector.return_value.set_tunnel.assert_called_once_with("8.8.8.8", 443, scheme=proxy_url.split(":")[0])
    assert connector.return_value.request.call_args.kwargs["headers"]["Host"] == "publisher.example"
    assert "Authorization" not in connector.return_value.request.call_args.kwargs["headers"]


def test_redirect_revalidates_dns_and_caps_chain(monkeypatch):
    replies = iter([_dns("8.8.8.8"), _dns("127.0.0.1")])
    monkeypatch.setattr(sources.socket, "getaddrinfo", lambda *_, **kw: next(replies))
    response = SimpleNamespace(status=302, headers={"Location": "/next.csv"}, close=Mock())
    connector = Mock(return_value=(Mock(), response))
    monkeypatch.setattr(sources, "_connect_dataset", connector)
    with pytest.raises(ValueError, match="公网"):
        with sources.open_public_dataset("https://publisher.example/data.csv", time.monotonic() + 5,
                                         allowed_host="publisher.example"):
            pytest.fail("unsafe redirect")
    assert connector.call_count == 1

    monkeypatch.setattr(sources.socket, "getaddrinfo", lambda *_, **kw: _dns("8.8.8.8"))
    connector.reset_mock()

    def jump(*args):
        return Mock(), SimpleNamespace(status=302, headers={"Location": f"/{connector.call_count}.csv"}, close=Mock())

    connector.side_effect = jump
    with pytest.raises(ValueError, match="次数"):
        with sources.open_public_dataset("https://publisher.example/data.csv", time.monotonic() + 5,
                                         allowed_host="publisher.example"):
            pytest.fail("unbounded redirect")
    assert connector.call_count == 5

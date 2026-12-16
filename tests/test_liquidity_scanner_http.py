from unittest.mock import Mock, patch

import pytest
import requests

import liquidity_scanner


def _response(status, payload=None, headers=None):
    response = Mock(status_code=status, headers=headers or {})
    response.json.return_value = payload
    if status >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}")
    return response


def test_explorer_429_honors_retry_after_and_recovers(monkeypatch):
    get = Mock(side_effect=[
        _response(429, headers={"Retry-After": "2"}),
        _response(200, {"items": []}),
    ])
    monkeypatch.setattr(liquidity_scanner.session, "get", get)
    with patch.object(liquidity_scanner, "uniform", return_value=0.0), \
            patch.object(liquidity_scanner.time, "sleep") as sleep:
        assert liquidity_scanner.get_json("https://ledger.example/api") == {"items": []}

    assert get.call_count == 2
    sleep.assert_called_once_with(2.0)


def test_explorer_521_uses_bounded_exponential_backoff(monkeypatch):
    get = Mock(side_effect=[_response(521), _response(200, {"items": []})])
    monkeypatch.setattr(liquidity_scanner.session, "get", get)
    with patch.object(liquidity_scanner, "uniform", return_value=0.0), \
            patch.object(liquidity_scanner.time, "sleep") as sleep:
        assert liquidity_scanner.get_json("https://ledger.example/api") == {"items": []}

    sleep.assert_called_once_with(liquidity_scanner.HTTP_RETRY_BASE_SECONDS)


def test_explorer_does_not_retry_nontransient_or_excessive_retry_after(monkeypatch):
    nontransient = Mock(return_value=_response(400))
    monkeypatch.setattr(liquidity_scanner.session, "get", nontransient)
    with pytest.raises(requests.HTTPError):
        liquidity_scanner.get_json("https://ledger.example/api")
    nontransient.assert_called_once()

    deferred = Mock(return_value=_response(429, headers={"Retry-After": "60"}))
    monkeypatch.setattr(liquidity_scanner.session, "get", deferred)
    with patch.object(liquidity_scanner.time, "sleep") as sleep:
        with pytest.raises(requests.HTTPError):
            liquidity_scanner.get_json("https://ledger.example/api")
    deferred.assert_called_once()
    sleep.assert_not_called()


def test_explorer_network_failures_have_bounded_retries(monkeypatch):
    get = Mock(side_effect=requests.Timeout("read timeout"))
    monkeypatch.setattr(liquidity_scanner.session, "get", get)
    with patch.object(liquidity_scanner, "uniform", return_value=0.0), \
            patch.object(liquidity_scanner.time, "sleep") as sleep:
        with pytest.raises(requests.Timeout):
            liquidity_scanner.get_json("https://ledger.example/api")

    assert get.call_count == liquidity_scanner.HTTP_MAX_ATTEMPTS
    assert [call.args[0] for call in sleep.call_args_list] == [0.5, 1.0]

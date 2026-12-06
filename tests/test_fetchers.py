import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import Mock

import pytest
import requests

from cashflow.fetchers import ExchangeRateUnavailableError, fetch_exchange_rate, resolve_exchange_rate
from cashflow.ledger import ExchangeRate, Ledger


AS_OF = date(2026, 11, 21)


def _respond(monkeypatch, body, status=200):
    response = requests.Response()
    response.status_code = status
    response.url = "https://api.frankfurter.dev/v2/providers/ecb/rates"
    response._content = body.encode("utf-8")
    response._content_consumed = True
    close = Mock(wraps=response.close)
    response.close = close
    get = Mock(return_value=response)
    monkeypatch.setattr("cashflow.fetchers.requests.get", get)
    return get, response, close


@pytest.mark.parametrize("source", ["EUR", "GBP"])
def test_fetch_preserves_quote_precision_and_selects_latest_eligible_date(
    monkeypatch, ledger, source,
):
    get, _, close = _respond(monkeypatch, f"""[
        {{"base":"{source}","quote":"USD","date":"2026-11-20","rate":1.0991234567890123456789}},
        {{"base":"{source}","quote":"USD","date":"2026-11-13","rate":2}},
        {{"base":"{source}","quote":"USD","date":"2026-11-22","rate":3}},
        {{"base":"{source}","quote":"USD","date":"2026-11-19","rate":1.098}}
    ]""")
    before = datetime.now(timezone.utc)

    result = fetch_exchange_rate(source.lower(), AS_OF)

    assert isinstance(result, ExchangeRate)
    assert result.source_currency == source
    assert result.target_currency == "USD"
    assert result.effective_date == date(2026, 11, 20)
    assert result.rate_to_usd == Decimal("1.0991234567890123456789")
    assert result.provider == "Frankfurter v2 / ECB"
    assert before <= result.retrieved_at <= datetime.now(timezone.utc)
    assert result.retrieved_at.tzinfo is timezone.utc
    get.assert_called_once_with(
        "https://api.frankfurter.dev/v2/providers/ecb/rates",
        params={
            "from": "2026-11-14", "to": "2026-11-21",
            "base": source.lower(), "quotes": "usd",
        },
        timeout=(5, 10),
    )
    close.assert_called_once()
    assert ledger.read_exchange_rates(source, "USD", result.provider, AS_OF, AS_OF) == []
    ledger.save_exchange_rates([result])
    assert ledger.read_exchange_rates(
        source, "USD", result.provider, result.effective_date, AS_OF,
    ) == [result]


def test_seven_day_boundary_and_integer_rate_are_accepted(monkeypatch):
    _respond(monkeypatch, """[
        {"base":"EUR","quote":"USD","date":"2026-11-14","rate":1}
    ]""")

    result = fetch_exchange_rate("EUR", AS_OF)

    assert result.effective_date == date(2026, 11, 14)
    assert result.rate_to_usd == Decimal("1")


@pytest.mark.parametrize(
    "body",
    [
        "not JSON",
        '{"status":200,"message":"no data"}',
        "[]",
        "[null]",
        '[{"base":"GBP","quote":"USD","date":"2026-11-20","rate":1.1}]',
        '[{"base":"EUR","quote":"GBP","date":"2026-11-20","rate":1.1}]',
        '[{"base":"EUR","quote":"USD","date":"2026-11-20"}]',
        '[{"base":"EUR","quote":"USD","rate":1.1}]',
        '[{"base":"EUR","quote":"USD","date":20261120,"rate":1.1}]',
        '[{"base":"EUR","quote":"USD","date":"2026-02-30","rate":1.1}]',
        '[{"base":"EUR","quote":"USD","date":"20261120","rate":1.1}]',
        '[{"base":"EUR","quote":"USD","date":"2026-11-13","rate":1.1}]',
        '[{"base":"EUR","quote":"USD","date":"2026-11-22","rate":1.1}]',
        """[
            {"base":"EUR","quote":"USD","date":"2026-11-20","rate":1.1},
            {"base":"EUR","quote":"USD","date":"2026-11-20","rate":1.2}
        ]""",
    ],
)
def test_invalid_responses_raise_and_leave_saved_cache_unchanged(monkeypatch, ledger, body):
    saved = ExchangeRate(
        "EUR", "USD", date(2026, 11, 20), Decimal("1.10"),
        "Frankfurter v2 / ECB", datetime(2026, 11, 21, tzinfo=timezone.utc),
    )
    ledger.save_exchange_rates([saved])
    _, _, close = _respond(monkeypatch, body)

    with pytest.raises(ValueError):
        fetched = fetch_exchange_rate("EUR", AS_OF)
        ledger.save_exchange_rates([fetched])

    close.assert_called_once()
    assert ledger.read_exchange_rates(
        "EUR", "USD", saved.provider, saved.effective_date, AS_OF,
    ) == [saved]


@pytest.mark.parametrize(
    "rate_json", ["null", "true", "false", '"1.10"', "0", "-1", "NaN", "Infinity", "-Infinity"],
)
def test_non_numeric_or_nonpositive_rates_are_rejected(monkeypatch, rate_json):
    _respond(monkeypatch, f"""[
        {{"base":"EUR","quote":"USD","date":"2026-11-20","rate":{rate_json}}}
    ]""")

    with pytest.raises(ValueError, match="finite positive numeric rate"):
        fetch_exchange_rate("EUR", AS_OF)


@pytest.mark.parametrize("status", [302, 404, 422, 500])
def test_http_failure_is_checked_before_parsing_and_not_retried(monkeypatch, status):
    get, response, close = _respond(monkeypatch, "not JSON", status)
    parse = Mock(side_effect=AssertionError("must not parse an HTTP failure"))
    response.json = parse

    with pytest.raises(requests.HTTPError):
        fetch_exchange_rate("EUR", AS_OF)

    get.assert_called_once()
    parse.assert_not_called()
    close.assert_called_once()


@pytest.mark.parametrize("error", [requests.Timeout, requests.ConnectionError])
def test_transport_failures_propagate_without_retry(monkeypatch, error):
    get = Mock(side_effect=error("forced request failure"))
    monkeypatch.setattr("cashflow.fetchers.requests.get", get)

    with pytest.raises(error, match="forced request failure"):
        fetch_exchange_rate("EUR", AS_OF)

    get.assert_called_once()


def test_usd_identity_and_invalid_inputs_never_request_http(monkeypatch):
    get = Mock(side_effect=AssertionError("HTTP must not be requested"))
    monkeypatch.setattr("cashflow.fetchers.requests.get", get)

    identity = fetch_exchange_rate("USD", AS_OF)
    assert identity.rate_to_usd == Decimal("1")
    assert identity.effective_date == AS_OF
    assert identity.provider == "USD identity"
    with pytest.raises(ValueError, match="source_currency"):
        fetch_exchange_rate("JPY", AS_OF)
    with pytest.raises(ValueError, match="Python date"):
        fetch_exchange_rate("EUR", datetime(2026, 11, 21))
    get.assert_not_called()


@pytest.fixture
def cached_rate():
    return ExchangeRate(
        "EUR", "USD", date(2026, 11, 20), Decimal("1.10"),
        "Frankfurter v2 / ECB", datetime(2026, 11, 21, tzinfo=timezone.utc),
    )


@pytest.mark.parametrize("offline", [False, True])
def test_resolution_reuses_latest_eligible_pair_provider_without_http(
    monkeypatch, ledger, cached_rate, offline,
):
    ledger.save_exchange_rates([
        cached_rate,
        replace(cached_rate, effective_date=date(2026, 11, 14)),
        replace(cached_rate, effective_date=date(2026, 11, 22)),
        replace(cached_rate, provider="Other provider", effective_date=AS_OF),
        replace(cached_rate, source_currency="GBP", effective_date=AS_OF),
    ])
    get = Mock(side_effect=AssertionError("cache hits must not request HTTP"))
    monkeypatch.setattr("cashflow.fetchers.requests.get", get)

    result = resolve_exchange_rate(ledger, "eur", AS_OF, offline=offline)

    assert result.rate == cached_rate
    assert result.as_of == AS_OF
    assert result.origin == "cache"
    assert result.warning is None
    get.assert_not_called()


def test_fetched_resolution_is_persisted_and_reused_offline_after_restart(
    monkeypatch, tmp_path,
):
    get, _, _ = _respond(monkeypatch, """[
        {"base":"EUR","quote":"USD","date":"2026-11-20","rate":1.0991234567890123456789}
    ]""")
    path = tmp_path / "rate-cache.db"
    with closing(Ledger(path)) as ledger:
        online = resolve_exchange_rate(ledger, "EUR", AS_OF)
        assert online.origin == "network"
        assert online.warning is None
    get.assert_called_once()
    get.reset_mock()
    get.side_effect = AssertionError("offline must not request HTTP, even with refresh")

    with closing(Ledger(path)) as reopened:
        offline = resolve_exchange_rate(reopened, "EUR", AS_OF, offline=True, refresh=True)

    assert offline.rate == online.rate
    assert offline.rate.rate_to_usd == Decimal("1.0991234567890123456789")
    assert offline.origin == "cache"
    assert offline.warning is None
    get.assert_not_called()


@pytest.mark.parametrize("failure", ["timeout", "bad_json", "server_error", "redirect_error", "body_error"])
def test_refresh_failure_logs_error_and_discloses_seven_day_cached_fallback(
    monkeypatch, ledger, cached_rate, caplog, failure,
):
    cached_rate = replace(cached_rate, effective_date=date(2026, 11, 14))
    ledger.save_exchange_rates([cached_rate])
    transport_errors = {
        "timeout": requests.Timeout("forced timeout"),
        "redirect_error": requests.TooManyRedirects("forced redirect loop"),
        "body_error": requests.exceptions.ChunkedEncodingError("forced incomplete response"),
    }
    if failure in transport_errors:
        get = Mock(side_effect=transport_errors[failure])
        monkeypatch.setattr("cashflow.fetchers.requests.get", get)
    else:
        get, _, _ = _respond(monkeypatch, "not JSON", 500 if failure == "server_error" else 200)

    with caplog.at_level(logging.INFO, logger="cashflow.fetchers"):
        result = resolve_exchange_rate(ledger, "EUR", AS_OF, refresh=True)

    assert result.origin == "cache"
    assert result.rate == cached_rate
    assert result.warning is not None
    assert "2026-11-14" in result.warning
    assert "Frankfurter v2 / ECB" in result.warning
    assert "age 7 calendar days" in result.warning
    records = [record for record in caplog.records if record.name == "cashflow.fetchers"]
    assert [record.levelno for record in records] == [logging.ERROR, logging.WARNING]
    assert records[-1].getMessage() == result.warning
    get.assert_called_once()
    assert ledger.read_exchange_rates(
        "EUR", "USD", cached_rate.provider, cached_rate.effective_date, AS_OF,
    ) == [cached_rate]


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("cache_date", [None, date(2026, 11, 13), date(2026, 11, 22)])
def test_resolution_fails_explicitly_without_eligible_cache(
    monkeypatch, ledger, cached_rate, offline, cache_date, caplog,
):
    if cache_date is not None:
        ledger.save_exchange_rates([replace(cached_rate, effective_date=cache_date)])
    get = Mock(side_effect=requests.ConnectionError("forced connection failure"))
    monkeypatch.setattr("cashflow.fetchers.requests.get", get)

    with caplog.at_level(logging.ERROR, logger="cashflow.fetchers"):
        with pytest.raises(ExchangeRateUnavailableError) as error:
            resolve_exchange_rate(ledger, "EUR", AS_OF, offline=offline)

    assert "EUR/USD" in str(error.value)
    assert "2026-11-21" in str(error.value)
    assert "7 calendar days" in str(error.value)
    assert caplog.records
    if offline:
        assert "Offline mode" in str(error.value)
        get.assert_not_called()
    else:
        assert "fetch failed" in str(error.value)
        assert isinstance(error.value.__cause__, requests.ConnectionError)
        get.assert_called_once()


@pytest.mark.parametrize("offline", [False, True])
def test_resolution_usd_never_reads_cache_or_requests_http(monkeypatch, offline):
    ledger = Mock(spec=Ledger)
    get = Mock(side_effect=AssertionError("USD must not request HTTP"))
    monkeypatch.setattr("cashflow.fetchers.requests.get", get)

    result = resolve_exchange_rate(ledger, "USD", AS_OF, offline=offline, refresh=True)

    assert result.rate.rate_to_usd == Decimal("1")
    assert result.origin == "identity"
    assert result.warning is None
    ledger.read_exchange_rates.assert_not_called()
    ledger.save_exchange_rates.assert_not_called()
    get.assert_not_called()


@pytest.mark.parametrize("status", [400, 422])
def test_invalid_http_request_is_not_hidden_by_cached_fallback(
    monkeypatch, ledger, cached_rate, caplog, status,
):
    ledger.save_exchange_rates([cached_rate])
    _respond(monkeypatch, '{"message":"invalid request"}', status)

    with caplog.at_level(logging.INFO, logger="cashflow.fetchers"):
        with pytest.raises(requests.HTTPError):
            resolve_exchange_rate(ledger, "EUR", AS_OF, refresh=True)

    assert [record.levelno for record in caplog.records] == [logging.ERROR]


def test_invalid_request_configuration_is_not_hidden_by_cache(
    monkeypatch, ledger, cached_rate, caplog,
):
    ledger.save_exchange_rates([cached_rate])
    get = Mock(side_effect=requests.exceptions.InvalidURL("forced invalid URL"))
    monkeypatch.setattr("cashflow.fetchers.requests.get", get)

    with caplog.at_level(logging.INFO, logger="cashflow.fetchers"):
        with pytest.raises(requests.exceptions.InvalidURL, match="forced invalid URL"):
            resolve_exchange_rate(ledger, "EUR", AS_OF, refresh=True)

    assert [record.levelno for record in caplog.records] == [logging.ERROR]


def test_cache_write_failure_is_not_disguised_as_successful_fallback(
    monkeypatch, ledger, cached_rate, caplog,
):
    ledger.save_exchange_rates([cached_rate])
    get, _, _ = _respond(monkeypatch, """[
        {"base":"EUR","quote":"USD","date":"2026-11-20","rate":1.099}
    ]""")
    save = Mock(side_effect=sqlite3.OperationalError("forced cache write failure"))
    monkeypatch.setattr(ledger, "save_exchange_rates", save)

    with pytest.raises(sqlite3.OperationalError, match="forced cache write failure"):
        resolve_exchange_rate(ledger, "EUR", AS_OF, refresh=True)

    get.assert_called_once()
    save.assert_called_once()
    assert not caplog.records
    assert ledger.read_exchange_rates(
        "EUR", "USD", cached_rate.provider, cached_rate.effective_date, AS_OF,
    ) == [cached_rate]


def test_refresh_never_downgrades_to_an_older_observation(monkeypatch, ledger, cached_rate):
    ledger.save_exchange_rates([cached_rate])
    _respond(monkeypatch, """[
        {"base":"EUR","quote":"USD","date":"2026-11-19","rate":1.09}
    ]""")

    result = resolve_exchange_rate(ledger, "EUR", AS_OF, refresh=True)

    assert result.rate == cached_rate
    assert result.origin == "cache"
    assert result.warning is not None
    assert "using newer cached" in result.warning
    assert len(ledger.read_exchange_rates(
        "EUR", "USD", cached_rate.provider, date(2026, 11, 19), AS_OF,
    )) == 2

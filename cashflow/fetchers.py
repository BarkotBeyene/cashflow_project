"""ECB rate fetching and explicit persistent-cache resolution."""

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

import requests

from cashflow.ledger import SUPPORTED_CURRENCIES, ExchangeRate, Ledger


logger = logging.getLogger(__name__)

RATES_URL = "https://api.frankfurter.dev/v2/providers/ecb/rates"
PROVIDER = "Frankfurter v2 / ECB"
MAX_RATE_AGE_DAYS = 7


@dataclass(frozen=True)
class RateResolution:
    """Rate provenance and a display-ready warning, if fallback was necessary."""

    rate: ExchangeRate
    as_of: date
    origin: Literal["identity", "cache", "network"]
    warning: str | None = None


class ExchangeRateUnavailableError(ValueError):
    """No eligible rate can be resolved; the caller must stop its report."""


def _validate_request(source_currency: str, as_of: date) -> str:
    if not isinstance(source_currency, str):
        raise ValueError("source_currency must be USD, EUR, or GBP")
    source_currency = source_currency.strip().upper()
    if source_currency not in SUPPORTED_CURRENCIES:
        raise ValueError("source_currency must be USD, EUR, or GBP")
    if not isinstance(as_of, date) or isinstance(as_of, datetime):
        raise ValueError("as_of must be a Python date")
    return source_currency


def _lookback_start(as_of: date) -> date:
    try:
        return as_of - timedelta(days=MAX_RATE_AGE_DAYS)
    except OverflowError as exc:
        raise ValueError("as_of must allow a seven-day lookback") from exc


def fetch_exchange_rate(source_currency: str, as_of: date) -> ExchangeRate:
    """Return the latest eligible USD-per-source-unit reference rate.

    Query the inclusive seven-calendar-day lookback, never today's/latest
    endpoint. USD uses an identity observation without HTTP. Rates retain JSON
    decimal precision. HTTP, connection, timeout, JSON, and validation errors
    propagate to the caller; this adapter never retries or touches the cache.
    """
    source_currency = _validate_request(source_currency, as_of)
    if source_currency == "USD":
        return ExchangeRate(
            "USD", "USD", as_of, Decimal("1"), "USD identity",
            datetime.now(timezone.utc),
        )
    start_date = _lookback_start(as_of)

    with requests.get(
        RATES_URL,
        params={
            "from": start_date.isoformat(),
            "to": as_of.isoformat(),
            "base": source_currency.lower(),
            "quotes": "usd",
        },
        timeout=(5, 10),
    ) as response:
        response.raise_for_status()
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(
                f"unexpected exchange-rate HTTP status {response.status_code}",
                response=response,
            )
        payload: object = response.json(
            parse_float=Decimal, parse_int=Decimal, parse_constant=Decimal,
        )
    retrieved_at = datetime.now(timezone.utc)
    if not isinstance(payload, list):
        raise ValueError("exchange-rate response must be a list of observations")

    eligible: dict[date, ExchangeRate] = {}
    for row in payload:
        if not isinstance(row, dict):
            raise ValueError("each exchange-rate observation must be an object")
        if row.get("base") != source_currency or row.get("quote") != "USD":
            raise ValueError("exchange-rate response has an unexpected currency pair")
        date_text = row.get("date")
        if not isinstance(date_text, str):
            raise ValueError("exchange-rate observation needs a YYYY-MM-DD date")
        try:
            effective_date = date.fromisoformat(date_text)
        except ValueError as exc:
            raise ValueError("exchange-rate observation needs a valid YYYY-MM-DD date") from exc
        if effective_date.isoformat() != date_text:
            raise ValueError("exchange-rate observation needs a YYYY-MM-DD date")
        rate = row.get("rate")
        if not isinstance(rate, Decimal) or not rate.is_finite() or rate <= 0:
            raise ValueError("exchange-rate observation needs a finite positive numeric rate")
        observation = ExchangeRate(
            source_currency, "USD", effective_date, rate, PROVIDER, retrieved_at,
        )
        if start_date <= effective_date <= as_of:
            previous = eligible.get(effective_date)
            if previous is not None and previous.rate_to_usd != rate:
                raise ValueError("exchange-rate response has conflicting rates for one date")
            eligible[effective_date] = observation

    if not eligible:
        raise ValueError(
            f"no eligible {source_currency}/USD rate within seven days of {as_of.isoformat()}"
        )
    return eligible[max(eligible)]


def resolve_exchange_rate(
    ledger: Ledger,
    source_currency: str,
    as_of: date,
    *,
    offline: bool = False,
    refresh: bool = False,
) -> RateResolution:
    """Resolve a rate cache-first, with explicit refresh and offline behavior.

    Eligible rates are at most seven calendar days old and never future-dated.
    Offline overrides refresh. Only fetching failures allow cached fallback;
    ledger failures and HTTP 400/422 errors propagate without a success result.
    The caller owns the ledger and must display any returned warning.
    """
    source_currency = _validate_request(source_currency, as_of)
    if not isinstance(offline, bool) or not isinstance(refresh, bool):
        raise ValueError("offline and refresh must be booleans")
    if source_currency == "USD":
        return RateResolution(fetch_exchange_rate("USD", as_of), as_of, "identity")

    cached = ledger.read_exchange_rates(
        source_currency, "USD", PROVIDER, _lookback_start(as_of), as_of,
    )
    latest_cached = cached[0] if cached else None
    if latest_cached is not None and (offline or not refresh):
        return RateResolution(latest_cached, as_of, "cache")
    if offline:
        message = (
            f"Offline mode: no eligible {source_currency}/USD rate in cache for "
            f"{as_of.isoformat()} (maximum age {MAX_RATE_AGE_DAYS} calendar days)"
        )
        logger.error("%s", message)
        raise ExchangeRateUnavailableError(message)

    try:
        fetched = fetch_exchange_rate(source_currency, as_of)
    except (requests.RequestException, ValueError) as exc:
        logger.error(
            "Exchange-rate fetch failed for %s/USD as of %s: %s",
            source_currency, as_of.isoformat(), exc,
        )
        if isinstance(exc, (
            requests.exceptions.InvalidURL, requests.exceptions.InvalidSchema,
            requests.exceptions.MissingSchema, requests.exceptions.InvalidHeader,
            requests.exceptions.URLRequired,
        )) or (
            isinstance(exc, requests.HTTPError)
            and exc.response is not None
            and exc.response.status_code in (400, 422)
        ):
            raise
        if latest_cached is None:
            raise ExchangeRateUnavailableError(
                f"Unable to resolve {source_currency}/USD for {as_of.isoformat()}: "
                f"fetch failed and no eligible cached rate exists "
                f"(maximum age {MAX_RATE_AGE_DAYS} calendar days): {exc}"
            ) from exc
        warning = (
            f"Exchange-rate fetch failed; using cached {source_currency}/USD rate "
            f"effective {latest_cached.effective_date.isoformat()} from "
            f"{latest_cached.provider}, age {(as_of - latest_cached.effective_date).days} "
            f"calendar days, for as-of {as_of.isoformat()}: {exc}"
        )
        logger.warning("%s", warning)
        return RateResolution(latest_cached, as_of, "cache", warning)

    ledger.save_exchange_rates([fetched])
    if latest_cached is not None and latest_cached.effective_date > fetched.effective_date:
        warning = (
            f"Provider returned an older observation effective {fetched.effective_date.isoformat()}; "
            f"using newer cached {source_currency}/USD rate effective "
            f"{latest_cached.effective_date.isoformat()} from {latest_cached.provider} "
            f"for as-of {as_of.isoformat()}"
        )
        logger.warning("%s", warning)
        return RateResolution(latest_cached, as_of, "cache", warning)
    return RateResolution(fetched, as_of, "network")
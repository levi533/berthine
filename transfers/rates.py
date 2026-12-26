from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime, timezone
import json
import logging
from urllib.error import URLError, HTTPError
from urllib.request import Request, urlopen

from django.core.cache import cache

logger = logging.getLogger(__name__)

CURRENCIES = {
    "EUR": "Euro", "XAF": "Franc CFA (BEAC)", "XOF": "Franc CFA (BCEAO)",
    "CHF": "Franc suisse", "CDF": "Franc congolais", "AOA": "Kwanza",
    "GHS": "Cedi", "NGN": "Naira", "CNY": "Yuan", "INR": "Roupie",
}

# Taux de repli indicatifs uniquement : jamais des taux de règlement.
BASE_CORRIDORS = (
    ("EUR", "XAF", "655.957", "1.50"), ("EUR", "XOF", "655.957", "1.50"),
    ("EUR", "CDF", "2500.0", "1.50"), ("EUR", "AOA", "920.5", "1.50"),
    ("EUR", "GHS", "14.2", "1.50"), ("EUR", "NGN", "1650.0", "1.50"),
    ("EUR", "CHF", "0.96", "1.50"), ("EUR", "CNY", "7.65", "1.50"),
    ("EUR", "INR", "90.5", "1.50"), ("XAF", "EUR", "0.00153", "2000"),
    ("XOF", "EUR", "0.00153", "2000"), ("CDF", "EUR", "0.0004", "5000"),
    ("AOA", "EUR", "0.00109", "2000"), ("GHS", "EUR", "0.0704", "50"),
    ("NGN", "EUR", "0.000606", "2500"), ("CHF", "EUR", "1.042", "1.50"),
    ("CHF", "XAF", "682.8", "1.50"), ("CHF", "XOF", "682.8", "1.50"),
    ("CNY", "EUR", "0.1307", "1.50"), ("INR", "EUR", "0.01105", "1.50"),
)

WHOLE_UNIT_CURRENCIES = {"XAF", "XOF", "CDF", "NGN"}
CENT = Decimal("0.01")
RATE_PRECISION = Decimal("0.000001")
WHOLE_UNIT = Decimal("1")
RATE_CACHE_SECONDS = 6 * 60 * 60
RATE_API_URL = "https://open.er-api.com/v6/latest/{}"

def build_corridors():
    corridors = {(source, destination): {"rate": Decimal(rate), "fee": Decimal(fee)}
                 for source, destination, rate, fee in BASE_CORRIDORS}
    for source in CURRENCIES:
        for destination in CURRENCIES:
            if source == destination or (source, destination) in corridors:
                continue
            to_euro = corridors.get((source, "EUR"))
            from_euro = corridors.get(("EUR", destination))
            if to_euro and from_euro:
                corridors[(source, destination)] = {"rate": (to_euro["rate"] * from_euro["rate"]).quantize(RATE_PRECISION, rounding=ROUND_HALF_UP),
                    "fee": (to_euro["fee"] + from_euro["fee"] / to_euro["rate"]).quantize(CENT, rounding=ROUND_HALF_UP)}
    return corridors

CORRIDORS = build_corridors()

def fetch_rates(source):
    """Fetch daily reference rates and cache them for six hours."""
    cached = cache.get("berthine_fx_" + source)
    if cached:
        return cached
    request = Request(RATE_API_URL.format(source), headers={
        "User-Agent": "Berthine-FX/1.0", "Accept": "application/json"})
    try:
        with urlopen(request, timeout=3) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("result") != "success" or payload.get("base_code") != source:
            raise ValueError("Invalid FX response")
        raw_rates = payload.get("rates")
        if not isinstance(raw_rates, dict):
            raise ValueError("Invalid FX rates")
        rates = {}
        for code, value in raw_rates.items():
            if code in CURRENCIES and value is not None:
                parsed = Decimal(str(value))
                if parsed.is_finite() and parsed > 0:
                    rates[code] = parsed
        rates[source] = Decimal("1")
        if len(rates) < 2:
            raise ValueError("No usable FX rates")
        data = {"rates": rates, "updated_at": payload.get("time_last_update_utc"), "source": "open.er-api.com"}
        cache.set("berthine_fx_" + source, data, RATE_CACHE_SECONDS)
        return data
    except (URLError, HTTPError, TimeoutError, ValueError, KeyError, InvalidOperation, json.JSONDecodeError):
        logger.warning("FX service unavailable for %s; using indicative fallback.", source)
        return None

def quote(source, destination, amount):
    if source not in CURRENCIES or destination not in CURRENCIES or source == destination:
        return None
    fallback = CORRIDORS.get((source, destination))
    if fallback is None:
        return None
    live = fetch_rates(source)
    rate = live["rates"].get(destination) if live else None
    if rate is None or rate <= 0:
        rate, rate_source, updated_at = fallback["rate"], "fallback_indicatif", None
    else:
        rate, rate_source, updated_at = rate, live["source"], live["updated_at"]
    fee = fallback["fee"]
    net_amount = max(amount - fee, Decimal("0"))
    precision = WHOLE_UNIT if destination in WHOLE_UNIT_CURRENCIES else CENT
    return {
        "source_currency": source, "destination_currency": destination,
        "source_amount": amount, "fee": fee,
        "exchange_rate": rate.quantize(RATE_PRECISION, rounding=ROUND_HALF_UP),
        "receive_amount": (net_amount * rate).quantize(precision, rounding=ROUND_HALF_UP),
        "indicative": True, "rate_source": rate_source, "rate_updated_at": updated_at,
    }

def available_destinations():
    return {source: sorted(destination for pair_source, destination in CORRIDORS if pair_source == source)
            for source in CURRENCIES if any(pair_source == source for pair_source, _ in CORRIDORS)}
import datetime as dt

UTC8 = dt.timezone(dt.timedelta(hours=8), name="UTC+08:00")


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def now_utc8() -> dt.datetime:
    return dt.datetime.now(UTC8)


def ensure_utc8(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(UTC8)


def parse_datetime_utc8(value: object) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return ensure_utc8(value)
    text = str(value).strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return ensure_utc8(parsed)


def isoformat_utc8(value: dt.datetime | None) -> str | None:
    converted = ensure_utc8(value)
    if converted is None:
        return None
    return converted.isoformat()

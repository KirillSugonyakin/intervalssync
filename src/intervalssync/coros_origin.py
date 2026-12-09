"""Determine the original recorder using metadata and FIT creator messages."""

import re
from enum import StrEnum

from garmin_fit_sdk import Decoder, Stream


class OriginDecision(StrEnum):
    ELIGIBLE = "eligible"
    COROS_ORIGIN = "coros_origin"
    RETURNING_EXPORT = "returning_export"
    UNKNOWN = "unknown_origin"


# These identify recorders. Forwarders and sensor manufacturers alone supply
# insufficient evidence.
RECORDERS = frozenset({
    "apple", "bryton", "concept2", "garmin", "hammerhead", "igpsport",
    "mywhoosh", "polar", "rouvy", "suunto", "trainerroad", "wahoo", "zwift",
    "amazfit", "samsung", "tomtom", "fitbit", "tacx", "peloton", "magicshine",
})


def _normalized(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def is_coros_metadata(activity: dict) -> bool:
    values = [_normalized(activity.get(field)) for field in (
        "source", "oauth_client_name", "device_name",
    )]
    device = values[-1]
    return any("coros" in value for value in values) or bool(re.fullmatch(
        r"(pace(?:[234]|pro)|apex(?:[2-4]|[2-4]?pro)?|vertix(?:2s?)?|dura|nomad)",
        device,
    ))


def classify_origin(
    activity: dict, fit: bytes, *, known_correlation: bool = False
) -> OriginDecision:
    if is_coros_metadata(activity):
        return OriginDecision.COROS_ORIGIN
    if known_correlation:
        return OriginDecision.RETURNING_EXPORT

    try:
        messages, errors = Decoder(Stream.from_byte_array(bytearray(fit))).read()
    except (ValueError, RuntimeError, TypeError, IndexError, KeyError):
        return OriginDecision.UNKNOWN
    if errors:
        return OriginDecision.UNKNOWN
    creators = messages.get("file_id_mesgs", []) + [
        item for item in messages.get("device_info_mesgs", [])
        if item.get("device_index") in (0, "creator")
    ]
    manufacturers = {_normalized(item.get("manufacturer")) for item in creators}
    if manufacturers.intersection({"coros", "294"}):
        return OriginDecision.COROS_ORIGIN
    if manufacturers.intersection(RECORDERS):
        return OriginDecision.ELIGIBLE

    device = _normalized(activity.get("device_name"))
    if device.startswith("applewatch") or re.fullmatch(r"watch[0-9]+", device):
        return OriginDecision.ELIGIBLE
    return OriginDecision.UNKNOWN

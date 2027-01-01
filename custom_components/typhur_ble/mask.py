"""Masking of personal IDs, so logs can be shared and kept as test data.

This module has no Home Assistant dependency.
"""

from __future__ import annotations

from hashlib import sha256
import json
import re
from typing import Any

from .protocol import PLACEHOLDER_USER_ID

# An account ID that turns up in free text before any field has named it.
_LONG_NUMBER = re.compile(r"(?<![0-9A-Za-z])\d{16,}(?![0-9A-Za-z])")
# Shorter values are masked in their own fields only: replacing them inside
# other text would mangle it.
_MIN_LENGTH_IN_TEXT = 8


def _kind(key: str) -> str | None:
    """The kind of ID a message field holds, or None."""
    key = key.lower()
    # By ending, so that variants are caught. Command IDs stay readable: they
    # tie receipts to commands in a log.
    if key.endswith("userid"):
        return "account"
    if key.endswith("uuid") or key == "cookid":
        return "cook"
    if key.endswith(("sn", "serial", "serialnumber")):
        return "serial"
    if key == "deviceid":
        return "device"
    if key in ("ssid", "password"):
        return "wifi"
    return None


def _embedded_json(text: str) -> Any:
    """The object or list in a JSON string (some firmware packs cmdData so)."""
    if not text.startswith(("{", "[")):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


class Masker:
    """Replaces IDs with short hashes: the same ID always gets the same mask.

    IDs are learned from the fields that hold them, and are then masked
    wherever else they turn up.
    """

    def __init__(self) -> None:
        self._known: dict[str, str] = {}

    def learn(self, kind: str, value: Any) -> str:
        """Remember an ID and return its mask."""
        text = str(value)
        if not text or text == PLACEHOLDER_USER_ID:  # nobody's ID
            return text
        if text in self._known:
            return self._known[text]
        mask = f"<{kind}:{sha256(text.encode()).hexdigest()[:6]}>"
        if len(text) >= _MIN_LENGTH_IN_TEXT:
            self._known[text] = mask
            if kind == "address":  # as BlueZ writes it in its errors
                self._known[text.replace(":", "_")] = mask
        return mask

    def mask(self, value: Any) -> Any:
        """A copy of a message or a text with the IDs in it masked."""
        self._learn_fields(value)
        return self._replace(value)

    def _learn_fields(self, value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if (kind := _kind(str(key))) and isinstance(item, str | int):
                    self.learn(kind, item)
                else:
                    self._learn_fields(item)
        elif isinstance(value, list):
            for item in value:
                self._learn_fields(item)
        elif isinstance(value, str) and (inner := _embedded_json(value)) is not None:
            self._learn_fields(inner)

    def _replace(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: self.learn(kind, item)
                if (kind := _kind(str(key))) and isinstance(item, str | int)
                else self._replace(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self._replace(item) for item in value]
        if not isinstance(value, str):
            return value
        if (inner := _embedded_json(value)) is not None:
            return json.dumps(self._replace(inner), separators=(",", ":"))
        for secret in sorted(self._known, key=len, reverse=True):
            value = value.replace(secret, self._known[secret])
        return _LONG_NUMBER.sub(lambda match: self.learn("account", match[0]), value)

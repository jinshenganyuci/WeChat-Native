"""Shared validation and typed errors for one generation of the phone client."""
import re


class PhoneError(Exception):
    """Only stable error names and a numeric HTTP status may reach logs."""

    def __init__(self, status: int, code: str = "phone_error"):
        self.status = status
        self.code = code
        super().__init__(f"{code} ({status})")

    @property
    def retryable_rejection(self):
        """Only documented errors that precede the phone's send transaction."""
        return (self.status, self.code) in {
            (429, "queue_full"), (503, "wechat_not_ready"),
            (507, "insufficient_storage"), (429, "media_cache_full"),
        }

    @property
    def rejected(self):
        # A 2xx response with the wrong binding is a verification failure.
        # Keep probing, as the original action could already have committed.
        return (self.status in {400, 401, 403, 409, 410, 413, 422}
                and self.code not in {"binding_mismatch", "receipt_mismatch"})


def _require(ok, code="invalid_response"):
    if not ok:
        raise PhoneError(0, code)


def _action_id(value):
    return (isinstance(value, str) and value != "by-key"
            and re.fullmatch(r"[a-zA-Z0-9_~-][a-zA-Z0-9._~-]{0,255}", value))

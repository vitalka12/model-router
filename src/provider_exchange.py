"""Production HTTP exchange adapter for the OpenAI-compatible client."""

from __future__ import annotations

import socket

from src.provider_adapters import AdapterConfigurationError
from src.provider_transport import ProviderHTTPError, exchange_pinned


def pinned_exchange(endpoint, *, resolver=None, protocol="openai_compatible"):
    """Return exchange(path, body, headers, stream, timeout) -> (status, headers, body)."""
    resolver = resolver or socket.getaddrinfo

    def exchange(path, body, headers, stream, timeout):
        request = {"method": "POST", "path": path, "body": body}
        try:
            reply = exchange_pinned(protocol, endpoint, request, resolver,
                                    timeout=timeout, stream=stream, headers=headers)
        except ProviderHTTPError as error:
            retry = str(error.retry_after) if error.retry_after is not None else ""
            return error.status, {"retry-after": retry}, b""
        except TimeoutError:
            raise TimeoutError("provider timeout") from None
        except AdapterConfigurationError:
            raise
        return 200, {}, reply

    return exchange

"""Restrict each SDK-owned OTLP HTTP exporter to its own target and credentials."""

from urllib.parse import urlsplit

import requests
from requests.structures import CaseInsensitiveDict


class OtlpSession(requests.Session):
    """Rebuild the final headers after OTel merges the process-wide OTLP headers."""

    def __init__(self, endpoint, headers, *, routed=False, primary=False):
        super().__init__()
        self._endpoint = requests.Request("POST", endpoint).prepare().url
        self._headers = CaseInsensitiveDict(headers)
        self._primary = primary
        if routed:
            self.trust_env = False

    def prepare_request(self, request):
        prepared = super().prepare_request(request)
        if (
            prepared.method != "POST"
            or prepared.url != self._endpoint
            or urlsplit(prepared.url).username is not None
        ):
            raise requests.RequestException("Unexpected OTLP destination")
        # Neither session defaults, cookies, netrc nor another exporter's headers
        # may add credentials. Keep the exporter's actual compression framing.
        encoding = prepared.headers.get("Content-Encoding", "").lower()
        prepared.headers = self._headers.copy()
        for key in ("Content-Encoding", "Content-Length", "Transfer-Encoding", "Host"):
            prepared.headers.pop(key, None)
        prepared.headers["Content-Type"] = "application/x-protobuf"
        if encoding in ("gzip", "deflate"):
            prepared.headers["Content-Encoding"] = encoding
        prepared.prepare_content_length(prepared.body)
        return prepared

    def post(self, url, **kwargs):
        kwargs["allow_redirects"] = False
        if not self._primary:
            kwargs["cert"] = None
        response = super().post(url, **kwargs)
        if 300 <= response.status_code < 400:
            response.close()
            raise requests.RequestException("Observability redirects are not allowed")
        return response

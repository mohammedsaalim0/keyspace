"""Custom security headers and structured request logging middleware for KeySpace."""

from __future__ import annotations

import logging
import re
import time
import uuid
from urllib.parse import urlparse

from django.conf import settings
from django.http import HttpResponseNotFound

logger = logging.getLogger("keyspace.request")

REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{8,64}$")
BOT_PROBE_PREFIXES = (
    "/wp-admin",
    "/wp-login",
    "/wp-content",
    "/wp-includes",
    "/wordpress",
    "/xmlrpc.php",
    "/phpmyadmin",
    "/.env",
    "/.git",
)
BOT_PROBE_EXACT = {
    "/products.json",
    "/meta.json",
    "/api/public/storeinfo",
}


def _livekit_connect_origins() -> str:
    url = str(getattr(settings, "LIVEKIT_URL", "") or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return ""
    http_scheme = "https" if parsed.scheme in ("wss", "https") else "http"
    ws_scheme = "wss" if parsed.scheme in ("wss", "https") else "ws"
    return f" {ws_scheme}://{parsed.netloc} {http_scheme}://{parsed.netloc}"


def _s3_connect_origins() -> str:
    origins = []
    endpoint = str(getattr(settings, "AWS_S3_ENDPOINT_URL", "") or "").strip()
    if endpoint:
        parsed = urlparse(endpoint)
        if parsed.scheme and parsed.netloc:
            origins.append(f"{parsed.scheme}://{parsed.netloc}")
    if getattr(settings, "KEYSPACE_USE_S3", False):
        origins.extend(["https://*.r2.cloudflarestorage.com", "https://*.amazonaws.com"])
    return (" " + " ".join(origins)) if origins else ""


class RequestLoggingMiddleware:
    """Attach X-Request-ID and emit concise operational logs for errors and slow requests."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path_lower = request.path.lower()
        if request.method in ("GET", "HEAD") and (
            path_lower.endswith(".php")
            or path_lower in BOT_PROBE_EXACT
            or path_lower.startswith(BOT_PROBE_PREFIXES)
        ):
            resp = HttpResponseNotFound("Not Found", content_type="text/plain")
            resp["Cache-Control"] = "public, max-age=3600, s-maxage=86400"
            return resp

        raw_req_id = request.META.get("HTTP_X_REQUEST_ID", "")
        request_id = raw_req_id if REQUEST_ID_RE.match(raw_req_id) else uuid.uuid4().hex[:16]
        request.request_id = request_id

        start = time.monotonic()
        response = self.get_response(request)
        duration_ms = round((time.monotonic() - start) * 1000, 1)

        response["X-Request-ID"] = request_id
        status_code = getattr(response, "status_code", 200)
        if status_code >= 500 or duration_ms >= 1500:
            logger.log(
                logging.ERROR if status_code >= 500 else logging.WARNING,
                "request_completed method=%s path=%s status=%s duration_ms=%.1f request_id=%s",
                request.method,
                request.path,
                status_code,
                duration_ms,
                request_id,
            )
        return response


class SecurityHeadersMiddleware:
    """Apply baseline CSP, Referrer-Policy, Permissions-Policy, and COOP headers."""

    def __init__(self, get_response):
        self.get_response = get_response
        self._base_csp = self._build_csp()

    @staticmethod
    def _build_csp() -> str:
        extra_lk = _livekit_connect_origins()
        extra_s3 = _s3_connect_origins()
        return "; ".join(
            [
                "default-src 'self'",
                "base-uri 'self'",
                "form-action 'self'",
                "frame-ancestors 'none'",
                "object-src 'none'",
                "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net",
                "style-src 'self' 'unsafe-inline'",
                "img-src 'self' data: blob:",
                "font-src 'self' data:",
                "media-src 'self' blob:",
                "worker-src 'self'",
                f"connect-src 'self' https://cdn.jsdelivr.net https://*.livekit.cloud wss://*.livekit.cloud https://api.cloudflare.com ws: wss:{extra_lk}{extra_s3}",
            ]
        )

    def __call__(self, request):
        response = self.get_response(request)
        if not response.get("Content-Security-Policy"):
            response["Content-Security-Policy"] = self._base_csp
        response.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.setdefault(
            "Permissions-Policy",
            "camera=(self), microphone=(self), display-capture=(self), geolocation=(), payment=(), usb=()",
        )
        response.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        return response

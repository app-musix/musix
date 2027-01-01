from urllib.parse import urlsplit

from flask import current_app, request


def origin_key(value: str, *, allow_path: bool = False) -> tuple[str, str, int] | None:
    try:
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username
                or url.password or (not allow_path and (url.path not in {"", "/"} or url.query or url.fragment))):
            return None
        port = url.port
        return url.scheme, url.hostname.lower(), port if port is not None else (443 if url.scheme == "https" else 80)
    except ValueError:
        return None


def connect_origin_allowed(*, protect_cookie_write: bool = False) -> bool:
    # A TLS-terminating proxy can forward HTTP while preserving the public Host.
    # Never use X-Forwarded-Host to expand the set of accepted origins.
    public_url = request.host_url
    if request.scheme == "http" and request.headers.get("X-Forwarded-Proto", "").lower() == "https":
        public_url = "https://" + request.host + "/"
    allowed = {origin_key(public_url)}
    allowed.update(origin_key(value) for value in current_app.config.get("CONNECT_ALLOWED_ORIGINS", ()))
    allowed.discard(None)
    origin = request.headers.get("Origin")
    if origin is not None:
        return origin_key(origin) in allowed
    cookie_name = current_app.config.get("JWT_ACCESS_COOKIE_NAME", "access_token_cookie")
    if protect_cookie_write and cookie_name in request.cookies:
        return origin_key(request.headers.get("Referer", ""), allow_path=True) in allowed
    return True

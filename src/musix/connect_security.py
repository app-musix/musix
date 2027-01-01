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


def connect_origin_allowed(*, require_cookie_origin: bool = False) -> bool:
    fetch_site = request.headers.get("Sec-Fetch-Site")
    configured = {origin_key(value) for value in current_app.config.get("CONNECT_ALLOWED_ORIGINS", ())}
    configured.discard(None)
    allowed = set(configured)
    if fetch_site not in {"same-site", "cross-site", "none"}:
        # A proxy may terminate TLS while preserving the public Host. Accept
        # HTTPS for that exact host without trusting forwarded host headers.
        if request.scheme == "http":
            allowed.add(origin_key("https://" + request.host + "/"))
        # A forwarded HTTPS indication only tightens the check. It cannot
        # authorize any additional origin.
        if not (request.scheme == "http" and request.headers.get("X-Forwarded-Proto", "").lower() == "https"):
            allowed.add(origin_key(request.host_url))
    allowed.discard(None)
    origin = request.headers.get("Origin")
    if origin is not None:
        return origin_key(origin) in allowed
    if fetch_site in {"same-site", "cross-site", "none"}:
        return origin_key(request.headers.get("Referer", ""), allow_path=True) in configured
    cookie_name = current_app.config.get("JWT_ACCESS_COOKIE_NAME", "access_token_cookie")
    if require_cookie_origin and cookie_name in request.cookies:
        return origin_key(request.headers.get("Referer", ""), allow_path=True) in allowed
    return True

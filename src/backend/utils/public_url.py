"""The externally reachable origin for a URL Trinity hands to an outside caller
(abilityai/trinity#3215).

Why this is not `str(request.base_url)`. The x402 402 body carries a
`resource.url` that a buyer's token is minted and verified against, and the
facilitator compares origin+path — so an origin that is wrong by one scheme
character mints a token for a URL the client never calls. `request.base_url`
gets the scheme wrong on a standard Trinity deployment for two independent
reasons, and the second is why this helper reads the raw header itself:

1. uvicorn's own forwarded-header processing is OFF in every launcher
   (`--no-proxy-headers`, trinity-enterprise#873), so `request.url.scheme` is
   always the raw hop's `http` behind ANY proxy — whether or not the frontend
   nginx is in the path. That is deliberate: the client ADDRESS is resolved from
   explicitly trusted proxies only, by `utils/client_ip.py`, and turning uvicorn's
   processing back on would let it rewrite that address under a second, broader
   trust rule. The scheme stays this helper's job, from the raw header.
2. The frontend nginx forwards `X-Forwarded-Proto $scheme`, and `$scheme` is
   `http` on that hop because TLS terminates upstream — so it clobbers the
   upstream `https`. Fixed in `nginx.conf` alongside this helper.

The rules, in order:

* **A configured public URL wins, but only for the host the caller actually
  used.** The operator's declared origin (Settings `public_chat_url` →
  `PUBLIC_CHAT_URL` → `FRONTEND_URL`) is the one external consumers reach
  Trinity through. It is applied only when its host equals the request host (or
  there is no request host) because a caller that reached Trinity on a private
  or alternate host must not be sent to a public host whose tunnel may not
  route that path.
* **Otherwise the request's own host, with the scheme upgraded — never
  downgraded — by `X-Forwarded-Proto: https`.** Upgrade-only because the header
  is caller-controlled: a client that forges it changes only the origin of its
  own 402 (and of the verify built from the same helper), and can never change
  the host.

**One exception, `configured_wins=True`: the A2A agent card** (review I3). A
402 is minted FOR the caller that is holding it, so its origin must be the one
that caller used. A card is the opposite kind of document: whoever fetched it
publishes it to buyers elsewhere, so it must advertise the operator's declared
origin whatever host it was read on. The `get_agent_a2a_card` MCP tool proxies
the card route from `backend:8000`, and a card naming that host is unusable to
every external buyer — which is also the behaviour the card had before #3215.
The fallback when nothing is configured is the SAME request-host rule, not a
second copy of it, so the two surfaces can only differ where an origin was
actually declared.
"""

def _says_https(forwarded_proto: str) -> bool:
    """Whether an `X-Forwarded-Proto` value names https. A proxy chain sends a
    comma-separated list; the client-facing hop is first."""
    return (forwarded_proto or "").split(",")[0].strip().lower() == "https"


def _host_of(origin: str) -> str:
    """The netloc of an origin string, lowercased; "" if it has none."""
    if not origin:
        return ""
    rest = origin.split("://", 1)[-1]
    return rest.split("/", 1)[0].strip().lower()


def public_base_url(request, *, configured: str = "",
                    frontend_url: str = "",
                    configured_wins: bool = False) -> str:
    """The origin (`scheme://host[:port]`, no trailing slash) to put in a URL
    handed to an external caller.

    `configured` is the operator's declared public origin (Settings row then
    env); `frontend_url` is the second-best self-hosted fallback. Both are
    passed in rather than read here so `utils/` keeps importing nothing from
    `services/` (Invariant #1) and this stays testable without a DB.

    `configured_wins` is for a DECLARED document rather than a minted one — the
    A2A agent card, and only it (see the module docstring). Default False keeps
    every payment door same-host.

    Returns "" only when there is neither a configured origin nor a usable
    request host — the caller then omits the URL rather than emitting a broken
    one.
    """
    declared = (configured or frontend_url or "").rstrip("/")
    if declared and configured_wins:
        return declared

    request_host = ""
    request_scheme = ""
    url = getattr(request, "url", None) if request is not None else None
    if url is not None:
        request_host = (getattr(url, "netloc", "") or "").strip()
        request_scheme = (getattr(url, "scheme", "") or "").strip().lower()

    if declared and (not request_host
                     or _host_of(declared) == request_host.lower()):
        return declared

    if not request_host:
        return declared

    # Deliberately the RAW header, not `request.url.scheme`: uvicorn's
    # proxy-header trust is off on the prod/hosted compose command, so the
    # parsed scheme is http behind every proxy there.
    https = False
    headers = getattr(request, "headers", None)
    if headers is not None:
        try:
            https = _says_https(headers.get("x-forwarded-proto"))
        except Exception:  # noqa: BLE001 — a header mapping that misbehaves is not fatal
            https = False

    scheme = request_scheme or "http"
    if https:
        scheme = "https"  # upgrade only
    return f"{scheme}://{request_host}"


def _header(scope, name: bytes) -> bytes:
    return next((value for key, value in scope.get("headers") or [] if key == name), b"")


class SlashRedirectScheme:
    """Give the router's trailing-slash redirect the scheme the visitor used (#5546).

    The router answers `/x/` with an absolute redirect to `/x`, built from the
    scheme of the connection it received: http behind every proxy that ends TLS.
    When the request says https, by the rule `public_base_url` uses, that one
    `Location` becomes https. Its host stays the request's own.

    The header is the caller's to write, as it is for `public_base_url`. The
    redirect answers that same caller, and a 307 without cache headers is not
    stored for the next one, so a forged value reaches nobody else.

    Only the router's own redirect: a request that reached a route has an
    `endpoint` in its scope, and the address a route chose is left alone. Pure
    ASGI; a request that does not say https passes through untouched.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        host = _header(scope, b"host")
        if scope["type"] != "http" or not host or not _says_https(
                _header(scope, b"x-forwarded-proto").decode("latin-1")):
            await self.app(scope, receive, send)
            return

        plain = b"http://" + host + b"/"

        async def send_with_scheme(message):
            if (message["type"] == "http.response.start" and message["status"] == 307
                    and "endpoint" not in scope):
                message = {**message, "headers": [
                    (key, b"https" + value[4:]) if key.lower() == b"location" and value.startswith(plain)
                    else (key, value) for key, value in message.get("headers") or []]}
            await send(message)

        await self.app(scope, receive, send_with_scheme)

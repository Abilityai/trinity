"""Google Chat incoming-webhook client (GCHAT-WEBHOOK).

A Google Chat *incoming webhook* is a URL a space member creates in the space
(Apps & integrations > Webhooks). Posting JSON to it puts a message in that one
space as the webhook's name and avatar. It needs no Google Cloud project, no
Chat app and no admin approval, but it is one-way: nothing a person writes in
the space comes back.

The URL itself is the credential: its `key` and `token` query parameters
authorise posting. So this module:

- accepts only `https://chat.googleapis.com/v1/spaces/<id>/messages` with one
  `key` and one `token` (the SSRF guard), and rebuilds the URL from those
  parsed parts, so nothing else a caller typed is ever requested;
- never puts the URL, the key or the token in an exception, a log line or a
  repr; failures carry the HTTP status only (the upstream body can echo
  request detail, so it is dropped);
- does not follow redirects;
- sends a thread key as `thread.threadKey` in the body, with
  `messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD` on the URL (Google's
  documented form: the first post with a key starts the thread, later ones
  reply in it). The request URL is built here as one string. Do NOT hand the
  reply option to httpx as `params=`: httpx 0.28 REPLACES a URL's query with
  `params`, which dropped `key` and `token` and made Google answer every
  threaded post with 403 PERMISSION_DENIED. A threaded post Google still
  refuses with 403 is sent once more with no thread (the message matters more
  than its thread), logged as a warning with Google's reason, and the result
  carries `thread_refused: True` so the caller can say so;
- with a card, sends the short line as `fallbackText` (what Chat shows where
  the card can't render, e.g. a phone notification), not as `text`: Chat
  draws `text` as a separate bubble above the card;
- paces posts to one space at Google's documented one message per second
  (the shared Redis sliding-window limiter, so every worker agrees), and
  retries a 429 with capped backoff. A 5xx is NOT retried: Google may already
  have posted it, and a duplicate alert is worse than a reported failure.

The httpx client used here is not OpenTelemetry-instrumented (see
`_new_client`): instrumentation records the full request URL on its span.
The `httpx` logger itself runs at WARNING (`logging_config.py`), so its
per-request INFO line, which carries the URL, is never emitted.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional
from urllib.parse import urlencode, urlsplit

import httpx

from services import rate_limiter

logger = logging.getLogger(__name__)

CHAT_HOST = "chat.googleapis.com"
URL_MAX = 2048
# Google Chat text messages are capped at 4,096 characters.
TEXT_LIMIT = 4096
API_TIMEOUT_SECONDS = 15
MAX_ATTEMPTS = 3
MAX_BACKOFF_SECONDS = 8
# Google: one message per second per space for webhooks / Chat apps.
PACE_PER_SECOND = 1
PACE_MAX_WAIT_SECONDS = 5
# The thread goes in the body (thread.threadKey); only the reply option rides the URL.
THREAD_PARAMS = {"messageReplyOption": "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"}

_PATH_RE = re.compile(r"^/v1/(spaces/[A-Za-z0-9_-]{1,128})/messages$")
_PARAM_VALUE_RE = re.compile(r"^[A-Za-z0-9._~%-]{1,512}$")
_THREAD_KEY_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")
# Pasted alongside the URL by people who copied a threaded example; dropped.
_IGNORED_PARAMS = frozenset({"threadKey", "messageReplyOption"})

Sleep = Callable[[float], Awaitable[None]]

_SECRET_PARAM_RE = re.compile(r"([?&](?:key|token)=)[^&\s\"']+")


class _RedactWebhookSecrets(logging.Filter):
    """Mask `key=`/`token=` of any Chat URL in a log line on the httpx loggers.

    httpx logs every request URL at INFO. `logging_config.py` holds the httpx
    logger at WARNING, but a log-level change (or a test harness) must not be
    what stands between a webhook secret and the log stream.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - leave a malformed record alone
            return True
        if CHAT_HOST in message:
            record.msg = _SECRET_PARAM_RE.sub(r"\1****", message)
            record.args = None
        return True


def install_log_redaction() -> None:
    for name in ("httpx", "httpcore"):
        lg = logging.getLogger(name)
        if not any(isinstance(f, _RedactWebhookSecrets) for f in lg.filters):
            lg.addFilter(_RedactWebhookSecrets())


install_log_redaction()


class WebhookUrlError(ValueError):
    """The value is not a Google Chat incoming-webhook URL. Never carries it."""


class GoogleChatWebhookError(RuntimeError):
    """A post failed. `status` is the HTTP status when Google answered."""

    def __init__(self, message: str, status: Optional[int] = None, reason: Optional[str] = None):
        super().__init__(message)
        self.status = status
        # Google's machine-readable error status (e.g. PERMISSION_DENIED), for logs.
        self.reason = reason


class GoogleChatWebhookRateLimited(GoogleChatWebhookError):
    def __init__(self, retry_after: int):
        super().__init__(f"Google Chat is rate limiting this space; retry in {retry_after} s", status=429)
        self.retry_after = retry_after


@dataclass(frozen=True)
class ParsedWebhook:
    space: str
    key: str = field(repr=False)
    token: str = field(repr=False)

    @property
    def url(self) -> str:
        return f"https://{CHAT_HOST}/v1/{self.space}/messages?key={self.key}&token={self.token}"

    @property
    def token_hint(self) -> str:
        """The last four characters of the token, to tell two webhooks apart."""
        return self.token[-4:] if len(self.token) > 12 else ""

    @property
    def masked(self) -> str:
        return mask(self.space, self.token_hint)


def mask(space: str, token_hint: Optional[str]) -> str:
    return f"https://{CHAT_HOST}/v1/{space}/messages?key=****&token=****{token_hint or ''}"


def parse_webhook_url(raw: Optional[str]) -> ParsedWebhook:
    """Validate a Google Chat incoming-webhook URL; raise WebhookUrlError otherwise."""
    value = (raw or "").strip()
    if not value or len(value) > URL_MAX:
        raise WebhookUrlError("Paste the webhook URL from the space's Apps & integrations > Webhooks.")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise WebhookUrlError("That is not a valid URL.") from None
    if parts.scheme != "https":
        raise WebhookUrlError("A Google Chat webhook URL starts with https://chat.googleapis.com/.")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise WebhookUrlError("A Google Chat webhook URL has no user name or password part.")
    if (parts.hostname or "") != CHAT_HOST or port not in (None, 443):
        raise WebhookUrlError("Only Google Chat webhook URLs (https://chat.googleapis.com/...) are accepted.")
    if parts.fragment:
        raise WebhookUrlError("A Google Chat webhook URL has no #fragment.")
    m = _PATH_RE.match(parts.path)
    if not m:
        raise WebhookUrlError("The URL must look like https://chat.googleapis.com/v1/spaces/<id>/messages?key=...&token=....")
    found: dict = {}
    for pair in (parts.query or "").split("&"):
        if not pair:
            continue
        name, sep, val = pair.partition("=")
        if name in _IGNORED_PARAMS:
            continue
        if name not in ("key", "token") or not sep:
            raise WebhookUrlError("The URL may carry only the key and token parameters Google generated.")
        if name in found:
            raise WebhookUrlError("The URL carries a parameter twice.")
        if not _PARAM_VALUE_RE.match(val):
            raise WebhookUrlError("The URL's key or token has unexpected characters.")
        found[name] = val
    if set(found) != {"key", "token"}:
        raise WebhookUrlError("The URL is missing its key or token. Copy the whole URL from Google Chat.")
    return ParsedWebhook(space=m.group(1), key=found["key"], token=found["token"])


def is_valid_thread_key(key: Optional[str]) -> bool:
    return bool(key) and bool(_THREAD_KEY_RE.match(key))


def link_card(card_id: str, *, title: str, subtitle: Optional[str], body: Optional[str],
              button_label: str, url: str) -> dict:
    """A cardsV2 payload with one header, an optional text paragraph and ONE
    open-link button. `title`/`body` are shown as text (Chat's card text
    supports a small HTML subset, so they are escaped here)."""
    from html import escape

    widgets = []
    if body:
        widgets.append({"textParagraph": {"text": escape(body[:2000])}})
    widgets.append({"buttonList": {"buttons": [{"text": button_label, "onClick": {"openLink": {"url": url}}}]}})
    header = {"title": title[:200]}
    if subtitle:
        header["subtitle"] = subtitle[:200]
    return {"cardsV2": [{"cardId": card_id[:64], "card": {"header": header, "sections": [{"widgets": widgets}]}}]}


def _new_client() -> httpx.AsyncClient:
    client = httpx.AsyncClient(timeout=API_TIMEOUT_SECONDS, follow_redirects=False)
    try:  # keep the secret-bearing URL off trace spans
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

        HTTPXClientInstrumentor.uninstrument_client(client)
    except Exception:  # noqa: BLE001 - instrumentation absent or not applied
        pass
    return client


async def _pace(space: str, sleep: Sleep) -> None:
    """Wait for this space's one-per-second slot (shared across workers)."""
    waited = 0.0
    while True:
        result = rate_limiter.check(f"gchat_webhook_pace:{space}", PACE_PER_SECOND, 1)
        if result.allowed:
            return
        delay = max(1, int(result.retry_after or 1))
        if waited + delay > PACE_MAX_WAIT_SECONDS:
            raise GoogleChatWebhookRateLimited(delay)
        await sleep(delay)
        waited += delay


def _retry_after(resp: httpx.Response, attempt: int) -> int:
    try:
        value = int(resp.headers.get("Retry-After", ""))
    except ValueError:
        value = 0
    return value if value > 0 else 2 ** attempt


def _reason(resp: httpx.Response) -> Optional[str]:
    try:
        err = resp.json().get("error")
    except Exception:  # noqa: BLE001 - non-JSON body
        return None
    status = err.get("status") if isinstance(err, dict) else None
    return status if isinstance(status, str) and re.fullmatch(r"[A-Z_]{1,64}", status) else None


async def post_message(
    url: str,
    text: str,
    *,
    thread_key: Optional[str] = None,
    card: Optional[dict] = None,
    client: Optional[httpx.AsyncClient] = None,
    sleep: Sleep = asyncio.sleep,
) -> dict:
    """Post `text` through the webhook; with `thread_key`, into that thread.

    `card` is `{"cardsV2": [...]}` (see `link_card`); with a card, `text` is
    sent as `fallbackText` (notification / no-card fallback), never as a
    second visible bubble.
    Returns Google's message resource (`name`, `thread.name`, ...).
    """
    hook = parse_webhook_url(url)
    if thread_key is not None and not is_valid_thread_key(thread_key):
        raise GoogleChatWebhookError("thread key must be 1-128 letters, digits or . _ : @ -")
    if card and card.get("cardsV2"):
        payload: dict = {"fallbackText": text, "cardsV2": card["cardsV2"]}
    else:
        payload = {"text": text}

    owns = client is None
    http = client or _new_client()
    try:
        if not thread_key:
            return await _post(http, hook, payload, None, sleep)
        threaded = {**payload, "thread": {"threadKey": thread_key}}
        try:
            return await _post(http, hook, threaded, THREAD_PARAMS, sleep)
        except GoogleChatWebhookError as e:
            if e.status != 403 or isinstance(e, GoogleChatWebhookRateLimited):
                raise
            reason = e.reason or "no reason given"
        logger.warning("[gchat-webhook] Google Chat refused the threaded post to %s (HTTP 403 %s, thread key %s); "
                       "sending it once more without a thread", hook.space, reason, thread_key)
        resource = await _post(http, hook, payload, None, sleep)
        return {**resource, "thread_refused": True}
    finally:
        if owns:
            await http.aclose()


def _request_url(hook: ParsedWebhook, params: Optional[dict]) -> str:
    """The webhook URL plus any extra query parameters, as ONE string.

    Never pass extra parameters to httpx as `params=`: httpx replaces the URL's
    existing query with them, which drops the webhook's key and token."""
    return f"{hook.url}&{urlencode(params)}" if params else hook.url


async def _post(http: httpx.AsyncClient, hook: ParsedWebhook, payload: dict, params: Optional[dict],
                sleep: Sleep) -> dict:
    """One message: paced, 429 retried with capped backoff, any other failure raised with its status."""
    for attempt in range(MAX_ATTEMPTS):
        await _pace(hook.space, sleep)
        try:
            resp = await http.post(
                _request_url(hook, params), json=payload,
                headers={"Content-Type": "application/json; charset=UTF-8"},
            )
        except httpx.TimeoutException:
            raise GoogleChatWebhookError("Google Chat did not answer in time") from None
        except httpx.HTTPError as e:
            raise GoogleChatWebhookError(f"Could not reach Google Chat ({e.__class__.__name__})") from None
        if resp.status_code == 429:
            wait = _retry_after(resp, attempt)
            if attempt + 1 < MAX_ATTEMPTS:
                logger.info("[gchat-webhook] 429 from %s, retrying in %ss", hook.space, min(wait, MAX_BACKOFF_SECONDS))
                await sleep(min(wait, MAX_BACKOFF_SECONDS))
                continue
            raise GoogleChatWebhookRateLimited(wait)
        if resp.status_code >= 300:
            reason = _reason(resp)
            logger.warning("[gchat-webhook] post to %s failed: HTTP %s %s", hook.space, resp.status_code, reason or "")
            raise GoogleChatWebhookError(f"Google Chat answered HTTP {resp.status_code}",
                                         status=resp.status_code, reason=reason)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        return body if isinstance(body, dict) else {}
    raise GoogleChatWebhookError("Google Chat kept rate limiting this space", status=429)  # pragma: no cover

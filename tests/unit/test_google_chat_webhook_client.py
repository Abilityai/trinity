"""GCHAT-WEBHOOK — the Google Chat incoming-webhook client (no network).

`services/google_chat_webhook.py` is the only code that touches a webhook URL
on the wire. Every HTTP exchange here goes through `httpx.MockTransport`; no
test reaches Google. Proves:

- SSRF guard: only `https://chat.googleapis.com/v1/spaces/<id>/messages` with
  a key and a token is accepted; other hosts, schemes, ports, userinfo, paths,
  fragments and stray query parameters are refused, and the stored URL is
  rebuilt from the parsed parts (nothing the caller typed survives verbatim);
- the masked form names the space and never carries the key or the token;
- a post sends `{"text": ...}` and, with a thread key, `thread.threadKey` in
  the body (the `threadKey` query parameter is deprecated and Google answers
  it with 403 PERMISSION_DENIED) plus `messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD`;
- a threaded post that Google still refuses with 403 is sent once more with no
  thread, and the result says threading was refused;
- 429 is retried with backoff (Retry-After honoured, capped) and, when it
  persists, surfaces as a rate-limit error with a retry hint;
- other failures raise with the HTTP status only: no upstream body and no URL
  in the exception text or in the logs; redirects are not followed;
- sends to one space are paced to Google's one message per second.
"""

import json
import logging

import httpx
import pytest

pytestmark = pytest.mark.unit

SPACE = "spaces/AAAAexample1"
KEY = "AIzaFAKEkey-not-real_0123456789"
TOKEN = "fakeTokenValue-not-real%3D"
URL = f"https://chat.googleapis.com/v1/{SPACE}/messages?key={KEY}&token={TOKEN}"
TOKEN_DECODED = TOKEN.replace("%3D", "=")  # httpx's url.params percent-decodes


@pytest.fixture
def wh(monkeypatch):
    from services import google_chat_webhook as wh
    from services import rate_limiter

    rate_limiter.clear_inprocess()
    monkeypatch.setattr(rate_limiter, "_get_redis", lambda: None)
    return wh


def _time_passes():
    """A fake sleep lets the one-second pacing window pass."""
    from services import rate_limiter
    rate_limiter.clear_inprocess()


async def _fake_sleep(_s):
    _time_passes()


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestParse:
    def test_a_real_shape_parses(self, wh):
        p = wh.parse_webhook_url(URL)
        assert p.space == SPACE
        assert p.url == URL

    def test_surrounding_whitespace_and_explicit_port_443_are_tolerated(self, wh):
        p = wh.parse_webhook_url(f"  https://chat.googleapis.com:443/v1/{SPACE}/messages?key={KEY}&token={TOKEN}\n")
        assert p.url == URL

    def test_thread_params_pasted_with_the_url_are_dropped(self, wh):
        p = wh.parse_webhook_url(URL + "&threadKey=abc&messageReplyOption=REPLY_MESSAGE_OR_FAIL")
        assert p.url == URL

    @pytest.mark.parametrize("bad", [
        "",
        "not a url",
        URL.replace("https://", "http://"),
        URL.replace("chat.googleapis.com", "chat.googleapis.com.evil.example"),
        URL.replace("chat.googleapis.com", "evil.example"),
        URL.replace("chat.googleapis.com", "user:pw@chat.googleapis.com"),
        URL.replace("chat.googleapis.com", "chat.googleapis.com:8443"),
        URL.replace("chat.googleapis.com", "CHAT.googleapis.com@evil.example"),
        URL.replace("/v1/", "/v2/"),
        URL.replace("/messages", "/members"),
        URL.replace(SPACE, "spaces/../x"),
        URL.replace(SPACE, "spaces/a%2F..%2Fb"),
        URL + "#frag",
        URL + "&redirect=https://evil.example",
        f"https://chat.googleapis.com/v1/{SPACE}/messages?key={KEY}",
        f"https://chat.googleapis.com/v1/{SPACE}/messages?token={TOKEN}",
        URL + f"&key={KEY}",
        URL.replace(KEY, "a b"),
        "https://chat.googleapis.com/v1/" + SPACE + "/messages?key=" + KEY + "&token=" + "x" * 3000,
    ])
    def test_anything_else_is_refused(self, wh, bad):
        with pytest.raises(wh.WebhookUrlError) as e:
            wh.parse_webhook_url(bad)
        # The refusal never echoes the secret back.
        assert KEY not in str(e.value) and TOKEN not in str(e.value)

    def test_masked_form_hides_key_and_token(self, wh):
        p = wh.parse_webhook_url(URL)
        masked = p.masked
        assert SPACE in masked
        assert KEY not in masked and TOKEN not in masked
        assert masked.endswith(p.token_hint)
        assert len(p.token_hint) <= 4

    def test_repr_hides_the_secret(self, wh):
        p = wh.parse_webhook_url(URL)
        assert KEY not in repr(p) and TOKEN not in repr(p)

    @pytest.mark.parametrize("key", ["deploy-1", "alerts:db.prod", "a" * 64])
    def test_thread_keys(self, wh, key):
        assert wh.is_valid_thread_key(key)

    @pytest.mark.parametrize("key", ["", "has space", "a/b", "x" * 200, "new\nline"])
    def test_bad_thread_keys(self, wh, key):
        assert not wh.is_valid_thread_key(key)


@pytest.mark.asyncio
class TestPost:
    async def test_plain_post(self, wh):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"name": f"{SPACE}/messages/m1", "thread": {"name": f"{SPACE}/threads/t1"}})

        async with _client(handler) as c:
            out = await wh.post_message(URL, "hello", client=c)
        assert out["name"].endswith("/m1")
        req = seen[0]
        assert req.method == "POST"
        assert req.url.host == "chat.googleapis.com"
        assert req.url.path == f"/v1/{SPACE}/messages"
        assert json.loads(req.content) == {"text": "hello"}
        assert "threadKey" not in req.url.params
        assert req.url.params["key"] == KEY and req.url.params["token"] == TOKEN_DECODED

    async def test_card_post_sends_the_line_as_fallback_text_not_as_a_second_bubble(self, wh):
        # Chat shows a message's `text` as its own bubble above the card; `fallbackText`
        # is the plain-text description Chat uses only where the card can't render
        # (mobile notifications), so nothing is shown twice.
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"name": "m"})

        card = {"cardsV2": [{"cardId": "c1", "card": {"sections": [{"widgets": []}]}}]}
        async with _client(handler) as c:
            await wh.post_message(URL, "fallback text", card=card, client=c)
        body = json.loads(seen[0].content)
        assert "text" not in body
        assert body["fallbackText"] == "fallback text"
        assert body["cardsV2"] == card["cardsV2"]

    async def test_thread_key_post(self, wh):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"name": "m"})

        async with _client(handler) as c:
            out = await wh.post_message(URL, "hi", thread_key="deploy-42", client=c)
        params = seen[0].url.params
        assert "threadKey" not in params  # the thread rides in the body
        assert params["messageReplyOption"] == "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
        # The webhook's own credentials must survive adding the reply option: httpx
        # replaces (does not merge) a URL's query when given `params=`, which sent
        # every threaded post without key/token and got 403 PERMISSION_DENIED.
        assert params["key"] == KEY and params["token"] == TOKEN_DECODED
        assert json.loads(seen[0].content) == {"text": "hi", "thread": {"threadKey": "deploy-42"}}
        assert "thread_refused" not in out

    async def test_a_threaded_card_post_keeps_credentials_card_and_thread(self, wh):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"name": "m", "thread": {"name": f"{SPACE}/threads/t9"}})

        card = {"cardsV2": [{"cardId": "c1", "card": {"sections": [{"widgets": []}]}}]}
        async with _client(handler) as c:
            out = await wh.post_message(URL, "P1 x", thread_key="p1-7", card=card, client=c)
        req = seen[0]
        assert req.url.params["key"] == KEY and req.url.params["token"] == TOKEN_DECODED
        assert req.url.params["messageReplyOption"] == "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
        assert json.loads(req.content) == {"fallbackText": "P1 x", "cardsV2": card["cardsV2"],
                                           "thread": {"threadKey": "p1-7"}}
        assert out["thread"]["name"].endswith("/t9") and "thread_refused" not in out

    async def test_a_refused_thread_is_posted_once_without_it(self, wh, caplog):
        seen = []

        def handler(request):
            seen.append(request)
            if len(seen) == 1:
                return httpx.Response(403, json={"error": {"code": 403, "status": "PERMISSION_DENIED"}})
            return httpx.Response(200, json={"name": f"{SPACE}/messages/m2"})

        caplog.set_level(logging.WARNING)
        async with _client(handler) as c:
            out = await wh.post_message(URL, "hi", thread_key="deploy-42", client=c, sleep=_fake_sleep)
        assert len(seen) == 2
        assert "messageReplyOption" not in seen[1].url.params and "threadKey" not in seen[1].url.params
        assert seen[1].url.params["key"] == KEY and seen[1].url.params["token"] == TOKEN_DECODED
        assert json.loads(seen[1].content) == {"text": "hi"}
        assert out["thread_refused"] is True and out["name"].endswith("/m2")
        # Logged clearly: what was refused, Google's reason, the thread key, and what happened instead.
        refusal = [r for r in caplog.records if "refused the threaded post" in r.getMessage()]
        assert len(refusal) == 1 and refusal[0].levelno == logging.WARNING
        line = refusal[0].getMessage()
        assert "PERMISSION_DENIED" in line and "deploy-42" in line and "without a thread" in line
        assert KEY not in caplog.text and TOKEN not in caplog.text

    async def test_a_refused_thread_that_fails_again_raises_the_second_status(self, wh):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(403 if len(seen) == 1 else 404, json={"error": {"status": "NOT_FOUND"}})

        async with _client(handler) as c:
            with pytest.raises(wh.GoogleChatWebhookError) as e:
                await wh.post_message(URL, "hi", thread_key="deploy-42", client=c, sleep=_fake_sleep)
        assert len(seen) == 2 and e.value.status == 404

    @pytest.mark.parametrize("status", [400, 404, 500])
    async def test_only_a_403_on_a_threaded_post_is_retried(self, wh, status):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(status, json={})

        async with _client(handler) as c:
            with pytest.raises(wh.GoogleChatWebhookError):
                await wh.post_message(URL, "hi", thread_key="deploy-42", client=c, sleep=_fake_sleep)
        assert len(seen) == 1

    async def test_a_bad_thread_key_never_reaches_the_wire(self, wh):
        async with _client(lambda r: pytest.fail("sent")) as c:
            with pytest.raises(wh.GoogleChatWebhookError):
                await wh.post_message(URL, "hi", thread_key="a b", client=c)

    async def test_a_non_chat_url_never_reaches_the_wire(self, wh):
        async with _client(lambda r: pytest.fail("sent")) as c:
            with pytest.raises(wh.WebhookUrlError):
                await wh.post_message("https://evil.example/v1/spaces/x/messages?key=a&token=b", "hi", client=c)

    async def test_429_is_retried_with_capped_backoff(self, wh):
        calls, sleeps = [], []

        def handler(request):
            calls.append(request)
            if len(calls) < 3:
                return httpx.Response(429, headers={"Retry-After": "120"}, json={"error": {"message": "slow"}})
            return httpx.Response(200, json={"name": "m"})

        async def fake_sleep(s):
            sleeps.append(s)
            _time_passes()

        async with _client(handler) as c:
            await wh.post_message(URL, "hi", client=c, sleep=fake_sleep)
        assert len(calls) == 3
        retry_sleeps = [s for s in sleeps if s >= 1]
        assert retry_sleeps and max(retry_sleeps) <= wh.MAX_BACKOFF_SECONDS

    async def test_persistent_429_raises_rate_limited(self, wh):
        async def fake_sleep(s):
            _time_passes()

        async with _client(lambda r: httpx.Response(429, headers={"Retry-After": "7"})) as c:
            with pytest.raises(wh.GoogleChatWebhookRateLimited) as e:
                await wh.post_message(URL, "hi", client=c, sleep=fake_sleep)
        assert e.value.status == 429
        assert e.value.retry_after == 7

    @pytest.mark.parametrize("status", [400, 403, 404, 500, 503])
    async def test_failures_carry_the_status_only(self, wh, status, caplog):
        body = {"error": {"code": status, "message": f"echo {URL} upstream detail", "status": "PERMISSION_DENIED"}}
        caplog.set_level(logging.DEBUG)
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(status, json=body)

        async with _client(handler) as c:
            with pytest.raises(wh.GoogleChatWebhookError) as e:
                await wh.post_message(URL, "hi", client=c)
        assert len(calls) == 1  # never retried: a 5xx may already have posted
        assert e.value.status == status
        text = str(e.value)
        assert "upstream detail" not in text and KEY not in text and TOKEN not in text
        assert KEY not in caplog.text and TOKEN not in caplog.text  # httpx's own INFO line included

    async def test_redirects_are_not_followed(self, wh):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(302, headers={"Location": "https://evil.example/"})

        async with _client(handler) as c:
            with pytest.raises(wh.GoogleChatWebhookError) as e:
                await wh.post_message(URL, "hi", client=c)
        assert len(calls) == 1 and e.value.status == 302

    async def test_transport_errors_do_not_echo_the_url(self, wh):
        def handler(request):
            raise httpx.ConnectError(f"cannot connect to {request.url}")

        async with _client(handler) as c:
            with pytest.raises(wh.GoogleChatWebhookError) as e:
                await wh.post_message(URL, "hi", client=c)
        assert KEY not in str(e.value) and TOKEN not in str(e.value)
        assert e.value.__cause__ is None and e.value.__suppress_context__

    async def test_sends_to_one_space_are_paced(self, wh):
        sleeps = []

        async def fake_sleep(s):
            sleeps.append(s)
            # Let the one-second window pass for the in-process limiter.
            from services import rate_limiter
            rate_limiter.clear_inprocess()

        async with _client(lambda r: httpx.Response(200, json={"name": "m"})) as c:
            await wh.post_message(URL, "one", client=c, sleep=fake_sleep)
            assert sleeps == []
            await wh.post_message(URL, "two", client=c, sleep=fake_sleep)
        assert sleeps and sleeps[0] >= 1

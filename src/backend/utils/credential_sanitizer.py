"""
Backend credential sanitization utility.

Defense-in-depth layer that sanitizes execution logs before database persistence.
This catches any credentials that may have bypassed agent-side sanitization.

Note: The primary sanitization should happen on the agent side. This backend
layer is a safety net for cases where the agent may not have sanitized properly.
"""

import base64
import bisect
import re
import json
import logging
from urllib.parse import parse_qs, urlsplit
from typing import Dict, List, Any, Optional

logger = logging.getLogger(__name__)

# Secret value patterns - values that look like secrets regardless of context
SECRET_VALUE_PATTERNS = [
    # Trinity MCP keys (trinity-enterprise#165): `trinity_mcp_` + `token_urlsafe(32)`
    # (db/mcp_keys.py), 43 base64url characters, so `-` and `_` are part of the
    # key; the alnum-only body missed ~40% of keys or left their tail in clear.
    # The 43-character form must end there (no URL-safe character follows), so a
    # longer `trinity_mcp_<snake_case_name>` identifier is code, not a key; the
    # second branch is the older alnum form, any length. FIRST in the list, so an
    # `sk-` that happens to sit in a key's random body cannot cut the key short.
    r'trinity_mcp_(?:[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])|[a-zA-Z0-9]{16,})',
    # A token or a code of the MCP sign-in (trinity-enterprise#1752,
    # `utils/sign_in_token.py`): the same secret part after the connection's id.
    r'trinity_si[tc]_(?:[ar]_)?[0-9a-f]{32}_[A-Za-z0-9_-]{43}',
    # One rule for the whole `sk-` family (#2208). Three prefix-specific patterns
    # meant every NEW variant shipped unredacted until someone noticed: the
    # generic `sk-[a-zA-Z0-9]{20,}` stops at the first hyphen, so an OpenAI
    # SERVICE-ACCOUNT key (`sk-svcacct-...`) matched none of them and passed
    # through logs and error bodies in clear text. Allowing `-`/`_` after the
    # prefix covers sk-proj-, sk-ant-, sk-svcacct- and whatever comes next.
    r'sk-[A-Za-z0-9][A-Za-z0-9_-]{19,}',
    r'ghp_[a-zA-Z0-9]{36,}',          # GitHub PAT (fine-grained)
    r'github_pat_[a-zA-Z0-9_]{22,}',  # GitHub PAT (classic)
    r'gho_[a-zA-Z0-9]{36,}',          # GitHub OAuth token
    # Installation tokens are `ghs_<appid>_<JWT>`, about 390 chars, and contain
    # `.`, `-` and `_` (trinity-enterprise#1277).
    # Matched by structure: a looser class also matches a word ending in `ghs`
    # plus a long file name (`boroughs_population_2020-2024_final.csv`).
    # Every quantifier is bounded: unbounded segments scan quadratically on
    # `ghs_1_ghs_1_…` input.
    r'ghs_\d{1,20}_[A-Za-z0-9_-]{1,512}\.[A-Za-z0-9_-]{1,2048}\.[A-Za-z0-9_-]{1,512}',
    r'ghs_[a-zA-Z0-9]{36,}',          # GitHub App token
    r'ghr_[a-zA-Z0-9]{36,}',          # GitHub refresh token
    r'xoxb-[a-zA-Z0-9\-]+',           # Slack bot token
    r'xoxp-[a-zA-Z0-9\-]+',           # Slack user token
    r'xoxa-[a-zA-Z0-9\-]+',           # Slack app token
    r'AKIA[A-Z0-9]{16}',              # AWS access key
    # trinity-enterprise#1066: two service-token shapes a person is likely to
    # hand an agent — added to the list the redaction runs, not to a
    # guard-private one, so logs learn them in the same change.
    r'ops_eyJ[A-Za-z0-9_-]{40,}',     # 1Password service-account token (ops_ + base64url JSON)
    r'dop_v1_[a-f0-9]{20,}',          # DigitalOcean API token
    # trinity-enterprise#165 (D9): the Google API key shape the Bash output
    # scanner already matched; here too, so logs learn it in the same change.
    r'AIza[0-9A-Za-z_-]{35}',         # Google API key
    r'Bearer\s+[a-zA-Z0-9\-_.]+',     # Bearer tokens
    r'Basic\s+[a-zA-Z0-9+/=]+',       # Basic auth
]

# Sensitive key patterns (for key=value pairs)
SENSITIVE_KEY_PATTERNS = [
    r'.*API_KEY.*',
    r'.*API_SECRET.*',
    r'.*TOKEN.*',
    r'.*SECRET.*',
    r'.*PASSWORD.*',
    r'.*CREDENTIAL.*',
    r'.*PRIVATE_KEY.*',
    r'.*AUTH.*',
    r'ANTHROPIC_.*',
    r'OPENAI_.*',
    r'GITHUB_.*',
    r'AWS_.*',
    r'TRINITY_MCP.*',
]

# Compiled patterns
_secret_value_re = [re.compile(p) for p in SECRET_VALUE_PATTERNS]

# trinity-enterprise#1597 (E11, backend half): a key shape this repository does
# not know, registered at runtime by a module that issues such keys. Validated,
# so a blank or one-letter prefix cannot redact ordinary text. The agent
# server's copy reads the same list from its baseline (TRINITY_EXTRA_SECRET_PREFIXES).
_EXTRA_PREFIX_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{2,31}")
_extra_secret_re: Dict[str, "re.Pattern[str]"] = {}


def register_extra_secret_prefix(prefix: str) -> bool:
    """Redact ``<prefix><16+ key chars>`` from now on. False when refused."""
    prefix = (prefix or "").strip()
    if not _EXTRA_PREFIX_RE.fullmatch(prefix):
        return False
    _extra_secret_re[prefix] = re.compile(re.escape(prefix) + r"[A-Za-z0-9_-]{16,}")
    return True


def clear_extra_secret_prefixes() -> None:
    """Drop every registered prefix (tests)."""
    _extra_secret_re.clear()

# trinity-enterprise#165: a key that output colouring split. `grep
# --color=always trinity_mcp` prints `trinity_mcp\x1b[m_<rest of the key>`: the
# escape sits INSIDE the key, so no pattern above matches the contiguous text
# and the rest of the key was stored in clear. `_redact_split_keys` runs the
# patterns once more on the text with every escape run removed (what a terminal
# shows), keeps a match only when an escape run sat strictly inside it, and
# replaces the key whole; the escapes it held are kept after the placeholder.
# ONE escape grammar with the Bash output scanner (`credential_escape` in
# docker/base-image/hooks/guardrails-baseline.json), raw ESC or written as
# `\u001b`, `\x1b`, `\033` or `\e`; `_split_keys` is the scanner's function.
ESCAPE_SEQUENCE = r'(?:\x1b|\\(?:u001[bB]|x1[bB]|033|e))(?:\[[0-?]*[ -/]*[@-~]|[ -/]*[0-~])'
_escape_run_re = re.compile(f'(?:{ESCAPE_SEQUENCE})+')


def _split_keys(text, runs, find):
    """Keys that escape runs split, as (start, end, tag) spans of `text`.

    `find` is run on `text` with every escape run removed (what a terminal
    shows) and yields (start, end, tag) there; a match is kept only when an
    escape run sat strictly inside it, and is mapped back onto `text`. The
    same function is in the Bash output scanner (D4)."""
    if "\x1b" not in text and "\\" not in text:
        return []
    at, shift, parts, kept, removed = [], [], [], 0, 0
    for run in runs.finditer(text):
        parts.append(text[kept:run.start()])
        at.append(run.start() - removed)
        removed += run.end() - run.start()
        shift.append(removed)
        kept = run.end()
    if not at:
        return []
    parts.append(text[kept:])
    spans = []
    for start, end, tag in find("".join(parts)):
        first, last = bisect.bisect_right(at, start), bisect.bisect_left(at, end)
        if first < last:
            spans.append((start + (shift[first - 1] if first else 0), end + shift[last - 1], tag))
    return spans


def _redact_split_keys(text: str) -> str:
    """Each key that escape runs split replaced by the placeholder, with the
    escapes it held written back after it, in order. Overlapping spans (an
    `sk-` inside a key's random body) become one."""
    def find(source):
        return [(m.start(), m.end(), None) for pattern in _secret_value_re
                for m in pattern.finditer(source)]

    spans = []
    for start, end, _ in sorted(_split_keys(text, _escape_run_re, find), key=lambda s: (s[0], -s[1])):
        if spans and start < spans[-1][1]:
            spans[-1] = (spans[-1][0], max(end, spans[-1][1]))
        else:
            spans.append((start, end))
    if not spans:
        return text
    out, kept = [], 0
    for start, end in spans:
        out += [text[kept:start], REDACTION_PLACEHOLDER]
        out += [run.group() for run in _escape_run_re.finditer(text, start, end)]
        kept = end
    out.append(text[kept:])
    return "".join(out)
# (#2398) The compiled `_sensitive_key_re` list lived here and is gone with
# the quadratic test it fed — nothing referenced it any more. Leaving it
# would have kept the removed regexes compiled and reachable by name, which
# is exactly the artifact that let this bug survive #1670: something that
# looks like the live check and is not.

# --- #1661: linear KEY=value redaction -------------------------------------
# The patterns above describe KEY NAMES (`.*TOKEN.*` means "a name containing
# TOKEN"). The stage below used to compose each one into a LINE-scanning regex
# — `(.*TOKEN.*)=(["\']?)([^\s"\']+)\2` — i.e. two unbounded `.*` around a
# literal, re-scanned from every offset of the line. Cost was superlinear in
# line length: ~6.8s for `.*TOKEN.*` alone on an 8 KB line, ~10 CPU-minutes on a
# 44 KB line. Agent-side this pegged a core (#1661); here it burns backend CPU
# on the same input, since this layer sanitizes execution logs before DB write.
#
# One linear pass instead: find `key=value` pairs, then test the (short) key.
# The lookbehind stops the engine retrying every offset inside a long unbroken
# token (a 44 KB base64 blob would otherwise reintroduce quadratic cost).
# The lookbehind is load-bearing, not decoration: it is what keeps this LINEAR.
# Without it the engine retries the key at every offset inside a long non-matching
# run, which is exactly the quadratic shape this issue is about. CodeQL reports
# `py/polynomial-redos` here because its model ignores lookbehinds; the adversarial
# cases it names (`!`*n, `!=`+`!=!`*n) are pinned as tests in
# tests/unit/test_1661_sanitizer_linear.py and run in ~1ms at 64 KB. Do not
# "simplify" the lookbehind away.
_KV_LINE_RE = re.compile(r'(?<![^\s"\'=&;,])([^\s"\'=&;,]+)=')

# --- #3311: a harmless pair must not swallow a sensitive one ------------------
# #1670 matched the whole PAIR in one regex — key up to the first `=`, value up
# to whitespace — and `.sub` never re-examines consumed text. So in
# `user=a&password=X` the key was `user` (harmless) and `a&password=X` was
# consumed as its value and returned verbatim: the sensitive pair was never
# looked at. Same for `?client=me&access_token=X` and `--env=GITHUB_TOKEN=X`.
# The pre-#1661 composed regex redacted all of these.
#
# Now `_KV_LINE_RE` above finds only `KEY=` (the key stops at `&`, `;`, `,` as
# well as whitespace/quotes/`=`, and the lookbehind lets a key start after any
# of them), and `_redact_kv_pairs` walks those keys: a harmless key consumes
# NOTHING, so the next key in the chain is still examined; only a sensitive
# key takes its value — and that value keeps the old shape (`_KV_PAIR_RE`, up
# to whitespace), so a secret containing `&`/`;`/`,` is redacted whole, never
# split and partly leaked. The cost of that choice is over-redaction of pairs
# chained AFTER a sensitive one, which is the safe direction (and what keeps
# the Google-consent exemption seeing the whole URL).
#
# Still linear: the key search only ever moves forward, a failed value match
# backtracks at most to the next quote/whitespace, and the lookbehind still
# pins each key to the start of its run. Cases in
# tests/unit/test_1661_sanitizer_linear.py::TestChainedPairs.
_KV_PAIR_RE = re.compile(r'([^\s"\'=&;,]+)=(["\']?)([^\s"\']+)\2')

# A name pattern must match a SUFFIX of the key, not the whole key: the old
# composed regex could start matching mid-token, so `DB_.*` redacted
# `MY_DB_PASS=x`. Anchoring with \Z reproduces exactly that (a `fullmatch`
# rewrite would silently redact LESS — a leak, not a speedup).
#
# --- #2398: the same quadratic shape, one call deeper -----------------------
# #1670 made the LINE scan linear (#1661) and left THIS test quadratic:
# `re.search(r'(?:.*TOKEN.*)\Z', key)` retries the leading `.*` from every
# offset, so cost is O(len(key)^2). Measured on 3.13: 4 KB key = 0.32s,
# 44 KB key = 40s — for ONE key, per match, per line, on a thread holding the
# GIL. A py-spy watchdog caught it 14 times across three agents, every dump on
# this stack:
#
#     <genexpr> (credential_sanitizer.py)      <- the `any(...)` below
#     _is_sensitive_kv_key
#     _redact_kv_match  ->  sanitize_text  ->  sanitize_dict (recursive)
#     sanitize_subprocess_line  ->  read_stdout  (headless_executor)
#
# The old docstring called `key` "a short KEY= name". It is not: the key is
# whatever preceded an `=` in `_KV_LINE_RE`'s `([^\s"\'=&;,]+)`, which is
# UNBOUNDED — and the stack above reaches here from stream-json tool RESULTS
# via recursive `sanitize_dict`, so multi-KB "keys" are the normal case rather
# than an adversarial one. That wrong assumption is what made a quadratic test
# look harmless.
#
# Every pattern is `.*LITERAL.*` or `LITERAL.*`, and under `.search()` with a
# trailing `\Z` both mean exactly "the key CONTAINS this literal". So the test
# is substring containment: linear, C-level, no backtracking, and byte-for-byte
# the same verdicts (pinned against the old implementation as an oracle over
# thousands of keys in tests/unit/test_2398_sanitizer_key_redos.py).
#
# The literals are DERIVED from the patterns rather than restated, and the
# derivation REFUSES anything that is not a plain literal. A future pattern
# needing real regex semantics therefore fails loudly at import instead of
# being silently reduced to a check that redacts less — the guard #1670 should
# have carried.
# Characters that carry no regex meaning, so a body made only of these is a
# literal and containment is exactly equivalent to the old anchored search.
_PLAIN_LITERAL_RE = re.compile(r'[A-Za-z0-9_-]+')


def _literal_from_pattern(pattern: str) -> str:
    body = pattern
    if body.startswith(".*"):
        body = body[2:]
    # The TRAILING `.*` is what makes containment equivalent, so its absence is
    # refused rather than tolerated (self-review, second pass). Under
    # `.search()` the old form was `(?:BODY)\Z` — anchored at the END — so a
    # pattern with no trailing `.*` meant "the key ENDS WITH this", and
    # containment is wider: a bare `TOKEN` would stop matching only `MYTOKEN`
    # and start matching `TOKEN_SUFFIX` too. That direction redacts MORE, so it
    # is not a leak — but this function exists to refuse SILENT changes of
    # meaning, and accepting one would be the same internal inconsistency that
    # produced #2398: a stated contract that no longer described the code
    # beneath it.
    if not body.endswith(".*"):
        raise ValueError(
            f"sensitive-key pattern {pattern!r} has no trailing `.*`, so it "
            f"meant 'the key ENDS WITH {body!r}'. #2398's containment test is "
            f"WIDER than that — it would also match keys carrying {body!r} in "
            f"the middle. Write it as `{body}.*` if containment is what you "
            f"want, or handle the suffix case explicitly."
        )
    body = body[:-2]
    # An explicit safe set, NOT `re.escape(body) != body`. That was the first
    # form and it is wrong in the dangerous direction for a module imported
    # everywhere: `re.escape` also escapes `-`, which is not a metacharacter
    # outside a character class — so adding a perfectly literal `.*API-KEY.*`
    # would have raised at import and taken the whole process down at boot.
    # `.` IS special, so `A.B` is still (correctly) refused.
    if not body or not _PLAIN_LITERAL_RE.fullmatch(body):
        raise ValueError(
            f"sensitive-key pattern {pattern!r} is not a plain `.*LITERAL.*` / "
            f"`LITERAL.*` form. #2398 replaced the quadratic regex test with "
            f"substring containment; a pattern needing real regex semantics "
            f"must be handled explicitly rather than silently reduced to "
            f"{body!r}."
        )
    return body.upper()


_SENSITIVE_KEY_LITERALS = tuple(
    _literal_from_pattern(p) for p in SENSITIVE_KEY_PATTERNS
)


def _is_sensitive_kv_key(key: str) -> bool:
    """True if `key` names a credential.

    `key` is whatever preceded an `=` in the scanned text — NOT necessarily a
    short env-var name (#2398). Containment, not regex: see the note above.
    """
    upper = key.upper()
    return any(lit in upper for lit in _SENSITIVE_KEY_LITERALS)


# --- #3311 (merge-train finding): harmless words in a CHAINED key ------------
# Walking the chain put keys under the containment test above that `dev` never
# examined at all (they sat inside a harmless pair's value). Containment is
# deliberately broad, so everyday query parameters that merely CONTAIN a
# sensitive word were redacted — `&author=bob` (AUTH), `&tokens_used=10`
# (TOKEN), `&passwordless=true` (PASSWORD) — and since a sensitive value runs
# to whitespace, each took the rest of the URL with it. AC1: harmless pairs
# are kept.
#
# The narrowing is a CLOSED LIST OF WORDS, not a word-boundary rule. A boundary
# rule ("the literal must end the word") is the obvious shape and leaks an open
# class: `secretkey`, `authkey`, `tokenvalue`, `passwords`, `credentials`,
# `authorization` are all a literal plus more letters. Here every key keeps the
# containment verdict unless the ONLY thing that made it sensitive is one of
# the words below — they are blanked out and the remainder is tested as before,
# so `author_token` and `max_tokens_secret` still redact. What this can let
# through is exactly what is listed, nothing adjacent to it.
#
#   AUTHOR…      author(s), authored, authority, coauthor — but NOT
#                authoriz…/authoris… (`authorization` carries credentials)
#   PASSWORDLESS, SECRETARY/-IES/-IAT, TOKENIZ…/TOKENIS… (tokenizer, tokenized)
#   token COUNTS  max/total/input/output/prompt/completion_tokens and
#                token(s)_used/_count/_limit/_usage — numbers, never secrets
#
# Applies ONLY to a key that sits inside what #1670 consumed as a harmless
# pair's VALUE: glued after `=`, `&`, `;` or `,`, with nothing but value
# characters back to the previous `KEY=` (`_KV_CHAIN_GAP_RE`, scanned over
# exactly the gap between two keys, so the gaps are disjoint and the walk stays
# linear). Every other key — one that starts its run (`author=bob`,
# `page=2 tokens_used=10`), follows a bare word (`x,author=bob`) or follows a
# redacted pair — was already under plain containment on `dev` and still is:
# this restores AC1 for the keys this fix newly reaches, it does not
# re-litigate the key rule. No quantifier beyond `S?` in the word list.
_KV_CHAIN_SEPARATORS = "=&;,"
_KV_CHAIN_GAP_RE = re.compile(r'["\']?[^\s"\']*')
_CHAINED_HARMLESS_WORD_RE = re.compile(
    r'AUTHOR(?!I[SZ])'
    r'|PASSWORDLESS'
    r'|SECRETAR(?:Y|IES|IAT)'
    r'|TOKENI[SZ]'
    r'|(?<![A-Z0-9])(?:MAX|TOTAL|INPUT|OUTPUT|PROMPT|COMPLETION)_TOKENS(?![A-Z0-9])'
    r'|TOKENS?_(?:USED|COUNT|LIMIT|USAGE)(?![A-Z0-9])'
)


def _is_sensitive_chained_key(key: str) -> bool:
    """`_is_sensitive_kv_key` for a key chained after another pair (#3311).

    Same containment test, with the known-harmless words blanked out first.
    """
    upper = _CHAINED_HARMLESS_WORD_RE.sub(" ", key.upper())
    return any(lit in upper for lit in _SENSITIVE_KEY_LITERALS)


def _is_public_google_consent_match(match: "re.Match", credential_values=()) -> bool:
    """Recognize supported consent links, never OAuth callbacks or tokens.

    Shape validation is not recipient authorization. Opaque OAuth state still
    belongs only in the intended recipient's consent flow, not a public feed.

    A URL's `/auth` path can be misread as a sensitive KEY before its first
    query `=`. Only exempt that shape, after exact-value and secret-pattern
    redaction. A genuine `AUTH_SECRET=<url>` assignment must still redact.
    """
    start = match.group(1).find("https://accounts.google.com/")
    if start < 0:
        return False
    candidate = match.group(0)[start:].rstrip(")>`")
    if len(candidate) > 8192:
        return False
    try:
        url = urlsplit(candidate)
        if (url.scheme != "https" or url.netloc != "accounts.google.com" or
                url.path not in ("/o/oauth2/auth", "/o/oauth2/v2/auth") or url.fragment):
            return False
        fields = parse_qs(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
        allowed = {"access_type", "client_id", "include_granted_scopes", "prompt",
                   "redirect_uri", "response_type", "scope", "state"}
        required = {"client_id", "redirect_uri", "response_type", "scope", "state"}
        if not required <= fields.keys() <= allowed or any(len(values) != 1 for values in fields.values()):
            return False
        query = {key: values[0] for key, values in fields.items()}
        # URL encoding must not hide secrets from the earlier raw-text passes.
        if any(pattern.search(value) for value in query.values() for pattern in _secret_value_re):
            return False
        if any(secret in value for value in query.values() for secret in credential_values):
            return False
        if (query["response_type"] != "code" or
                not re.fullmatch(r"^[A-Za-z0-9_-]+\.apps\.googleusercontent\.com", query["client_id"]) or
                not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", query["state"]) or
                query.get("access_type", "offline") not in ("offline", "online") or
                query.get("include_granted_scopes", "true") not in ("true", "false") or
                query.get("prompt", "consent") not in ("consent", "select_account", "consent select_account", "none")):
            return False
        scope_pattern = r"(?:openid|email|profile|https://www\.googleapis\.com/auth/[A-Za-z0-9._/-]+|https://mail\.google\.com/)"
        if not re.fullmatch(scope_pattern + r"(?: " + scope_pattern + r")*", query["scope"]):
            return False
        redirect = urlsplit(query["redirect_uri"])
        return (redirect.scheme == "http" and redirect.hostname == "127.0.0.1" and
                redirect.port is not None and redirect.port > 0 and
                redirect.username is None and redirect.password is None and
                redirect.path == "/oauth2/callback" and not redirect.query and not redirect.fragment)
    except (ValueError, TypeError):
        return False


def _redact_kv_match(match: "re.Match") -> str:
    """Redact the value of a sensitive `key=value` pair, keep everything else.

    Mirrors the old replacement byte-for-byte: the value (and its quotes, which
    the old `\1=` replacement also dropped) becomes the placeholder; text
    around the pair is untouched.
    """
    key = match.group(1)
    if _is_public_google_consent_match(match):
        return match.group(0)
    if _is_sensitive_kv_key(key):
        return f"{key}={REDACTION_PLACEHOLDER}"
    return match.group(0)


def _redact_kv_pairs(text: str) -> str:
    """Redact every sensitive `key=value` in `text`, wherever it sits in a chain.

    A harmless key consumes nothing, so a sensitive key glued after it
    (`a=1&token=X`, `--env=GH_TOKEN=X`) is still found (#3311). See the note
    at `_KV_PAIR_RE`.
    """
    out = []
    kept = 0  # end of the text already copied to `out`
    pos = 0   # where the next key search starts; only ever moves forward
    prev = -1  # end of the previous harmless `KEY=`; -1 = none in this chain
    while True:
        key = _KV_LINE_RE.search(text, pos)
        if key is None:
            break
        pos = key.end()
        start = key.start()
        # Chained = inside the value of the harmless pair before it (see
        # `_CHAINED_HARMLESS_WORD_RE`). Anything else keeps the full rule.
        chained = (
            prev >= 0
            and text[start - 1] in _KV_CHAIN_SEPARATORS
            and _KV_CHAIN_GAP_RE.match(text, prev, start).end() == start
        )
        prev = pos
        is_sensitive = _is_sensitive_chained_key if chained else _is_sensitive_kv_key
        if not is_sensitive(key.group(1)):
            continue
        pair = _KV_PAIR_RE.match(text, key.start())
        if pair is None:
            continue
        out.append(text[kept:pair.start()])
        out.append(_redact_kv_match(pair))
        kept = pos = pair.end()
        prev = -1
    out.append(text[kept:])
    return "".join(out)



REDACTION_PLACEHOLDER = "***REDACTED***"

# URL userinfo (e.g. a PAT baked into a git remote: https://x-access-token:ghp_…@github.com/…).
# Git prints the full remote URL in common error lines, so any surface that persists
# raw git output needs this redaction at the exit point (learnings 2026-07-14, #1595).
# Mirrors the agent-side `_redact_url_userinfo` in docker/base-image/agent_server/routers/git.py.
# The userinfo span also stops at `"`, `<`, `>` and an escaped quote `\"` — none can
# appear unencoded in userinfo, and they delimit JSON strings (nested ones too) and HTML
# attributes; a bare `\` still matches (`CORP\user:pw@proxy`). Without this a compact
# body like `{"iss":"https://h","sub":"a@h"}` was swallowed up to the next `@` (#3769).
_URL_USERINFO_RE = re.compile(r'://(?:[^/@\s"\\<>]|\\(?!"))+@')


def redact_url_userinfo(text: str) -> str:
    """Redact the userinfo component of any URL in `text` (`://user:pat@host` → `://***@host`)."""
    if not text:
        return text
    return _URL_USERINFO_RE.sub('://***@', text)


def scrub_secret(text: str, secret: str) -> str:
    """Replace every occurrence of ``secret`` (and its b64 form) in ``text``.

    Home for the primitive fork-to-own introduced (trinity-enterprise#93); it
    lives here rather than in a service so the post-creation repo binding
    (ent#109) and any future caller share ONE implementation. ``fork_to_own``
    re-exports it for its existing importers.
    """
    if not text:
        return text or ""
    if secret:
        text = text.replace(secret, "***")
        b64 = base64.b64encode(f"x-access-token:{secret}".encode()).decode()
        text = text.replace(b64, "***")
    return text


def scrub_secret_and_urls(text: str, secret: str) -> str:
    """Both passes, because they cover DIFFERENT secrets (ent#109).

    ``scrub_secret`` removes the token the caller is holding right now.
    ``redact_url_userinfo`` removes whatever userinfo is embedded in a remote
    URL the text happens to echo — which on a rebind can be a *stale baked*
    token that is not the caller's at all (learnings 2026-07-14). Dropping
    either pass leaks a real credential into an HTTP error body, the audit
    trail, or the Vector-captured platform log.

    Every path that builds a message out of FOREIGN text — git output, a docker
    exception, GitHub's own error string, an httpx header-validation error that
    echoes the ``Authorization`` value verbatim — goes through this, and there
    is exactly one implementation so a new call site cannot get half of it.
    """
    return redact_url_userinfo(scrub_secret(text or "", secret))


def sanitize_text(text: str) -> str:
    """
    Sanitize sensitive values from text.

    Args:
        text: Text that may contain sensitive values

    Returns:
        Sanitized text with credentials replaced
    """
    if not text:
        return text

    result = text

    # A key that colour codes split, before the pass below cuts it short
    result = _redact_split_keys(result)

    # Replace values matching secret patterns
    for pattern in _secret_value_re:
        result = pattern.sub(REDACTION_PLACEHOLDER, result)
    for pattern in tuple(_extra_secret_re.values()):
        result = pattern.sub(REDACTION_PLACEHOLDER, result)

    # Redact key=value pairs where key is sensitive.
    # #1661: ONE linear pass (see _KV_LINE_RE) — this used to compile a
    # line-scanning regex per key pattern, costing CPU-minutes on a large line.
    result = _redact_kv_pairs(result)

    return result


# --- trinity-enterprise#1066: does this message LOOK like a credential? ---------
# The Workspace composer refuses a message that is a secret before admission
# (422 `secret_in_message`, `client_portal/router.py`); the secret field is
# where a credential goes. The shapes are the list above — one source — with
# two deliberate differences from redaction:
#
#   * `Bearer` / `Basic` are EXCLUDED. In a log line they are a header being
#     echoed; in a chat message they are a person writing prose about an API
#     ("add a Bearer token header"), and a false refusal there teaches people
#     to route around the guard.
#   * a `KEY=value` pair counts only when the value is at least
#     `_GUARD_MIN_PAIR_VALUE` characters (the identity scrub's own floor — a
#     shorter value could not be staged as a secret anyway), and the key is
#     tested with the harmless-word blanking of #3311 (`author=…` is not a
#     credential). Redaction may over-redact safely; a refusal may not.
#
# Every pattern in `SECRET_VALUE_PATTERNS` is either NAMED here or EXCLUDED
# here — `tests/unit/test_ent1066_secret_paste_guard.py` pins the partition,
# so a shape added to the list cannot silently escape the guard.
_GUARD_SHAPES = {
    r'sk-[A-Za-z0-9][A-Za-z0-9_-]{19,}': "sk",
    r'ghp_[a-zA-Z0-9]{36,}': "github",
    r'github_pat_[a-zA-Z0-9_]{22,}': "github",
    r'gho_[a-zA-Z0-9]{36,}': "github",
    r'ghs_\d{1,20}_[A-Za-z0-9_-]{1,512}\.[A-Za-z0-9_-]{1,2048}\.[A-Za-z0-9_-]{1,512}': "github",
    r'ghs_[a-zA-Z0-9]{36,}': "github",
    r'ghr_[a-zA-Z0-9]{36,}': "github",
    r'xoxb-[a-zA-Z0-9\-]+': "slack",
    r'xoxp-[a-zA-Z0-9\-]+': "slack",
    r'xoxa-[a-zA-Z0-9\-]+': "slack",
    r'AKIA[A-Z0-9]{16}': "aws",
    r'trinity_mcp_(?:[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])|[a-zA-Z0-9]{16,})': "trinity_mcp",
    r'trinity_si[tc]_(?:[ar]_)?[0-9a-f]{32}_[A-Za-z0-9_-]{43}': "trinity_mcp",
    r'ops_eyJ[A-Za-z0-9_-]{40,}': "ops",
    r'dop_v1_[a-f0-9]{20,}': "dop",
    r'AIza[0-9A-Za-z_-]{35}': "google",
}
_GUARD_EXCLUDED = frozenset({
    r'Bearer\s+[a-zA-Z0-9\-_.]+',
    r'Basic\s+[a-zA-Z0-9+/=]+',
})
_guard_shape_re = [(re.compile(p), name) for p, name in _GUARD_SHAPES.items()]
_GUARD_MIN_PAIR_VALUE = 8
# The guard's own `KEY=value` walk (CodeQL `py/polynomial-redos` on the chat
# message): no unbounded regex. Each `=` is found with `str.find`, the key is
# walked back to the character `_KV_LINE_RE` would stop at, and the value is one
# FIXED-WIDTH match — an optional opening quote, then eight characters that are
# neither whitespace nor a quote. Unlike `_KV_PAIR_RE` it does not need the
# closing quote: a truncated paste is still the secret.
_GUARD_KEY_STOP = frozenset('"\'=&;,')
_GUARD_VALUE_RE = re.compile(r'["\']?[^\s"\']{%d}' % _GUARD_MIN_PAIR_VALUE)


def secret_shape(text: Optional[str]) -> Optional[str]:
    """The name of the credential shape ``text`` carries, or None.

    The name is a short label for the client (`sk`, `github`, `slack`, `aws`,
    `trinity_mcp`, `ops`, `dop`, `google`, `env_pair`) — never the matched text, which is
    the thing the caller is refusing to repeat.
    """
    if not text:
        return None
    for pattern, name in _guard_shape_re:
        if pattern.search(text):
            return name
    # A `KEY=value` whose key names a credential: the same keys as
    # `_redact_kv_pairs` walks, with the harmless-word blanking applied to every
    # key. Linear: the walk back never passes the previous `=`, so no character
    # is visited by two keys.
    pos = 0
    while True:
        eq = text.find("=", pos)
        if eq < 0:
            return None
        start = eq
        while start > pos and not (
                text[start - 1] in _GUARD_KEY_STOP or text[start - 1].isspace()):
            start -= 1
        pos = eq + 1
        if start == eq or not _is_sensitive_chained_key(text[start:eq]):
            continue
        if _GUARD_VALUE_RE.match(text, pos):
            return "env_pair"


def sanitize_dict(data: Dict[str, Any], depth: int = 0, max_depth: int = 10) -> Dict[str, Any]:
    """Recursively sanitize sensitive values in a dictionary.

    Past ``max_depth`` the subtree is replaced with ``REDACTION_PLACEHOLDER``,
    not walked (fail closed, #3312) — the root itself is never cut.
    """
    if depth > max_depth:
        return REDACTION_PLACEHOLDER

    result = {}
    for key, value in data.items():
        if isinstance(value, str):
            result[key] = sanitize_text(value)
        elif isinstance(value, dict):
            result[key] = sanitize_dict(value, depth + 1, max_depth)
        elif isinstance(value, list):
            result[key] = sanitize_list(value, depth + 1, max_depth)
        else:
            result[key] = value
    return result


def sanitize_list(data: List[Any], depth: int = 0, max_depth: int = 10) -> List[Any]:
    """Recursively sanitize sensitive values in a list.

    Past ``max_depth`` the subtree is replaced with ``REDACTION_PLACEHOLDER``,
    not walked (fail closed, #3312) — the root itself is never cut.
    """
    if depth > max_depth:
        return REDACTION_PLACEHOLDER

    result = []
    for item in data:
        if isinstance(item, str):
            result.append(sanitize_text(item))
        elif isinstance(item, dict):
            result.append(sanitize_dict(item, depth + 1, max_depth))
        elif isinstance(item, list):
            result.append(sanitize_list(item, depth + 1, max_depth))
        else:
            result.append(item)
    return result


def sanitize_json_string(json_str: str) -> str:
    """
    Sanitize a JSON string by parsing, sanitizing, and re-serializing.

    Args:
        json_str: JSON string that may contain sensitive values

    Returns:
        Sanitized JSON string
    """
    if not json_str:
        return json_str

    try:
        data = json.loads(json_str)
        if isinstance(data, dict):
            sanitized = sanitize_dict(data)
        elif isinstance(data, list):
            sanitized = sanitize_list(data)
        else:
            return sanitize_text(json_str)
        return json.dumps(sanitized)
    except (json.JSONDecodeError, RecursionError):
        # Not valid JSON, or nested too deep for json.loads (#3312):
        # sanitize as plain text
        return sanitize_text(json_str)


def sanitize_execution_log(execution_log_json: Optional[str]) -> Optional[str]:
    """
    Sanitize an execution log JSON string before database persistence.

    This is the main entry point for sanitizing execution logs in the backend.

    Args:
        execution_log_json: JSON string containing execution log

    Returns:
        Sanitized JSON string
    """
    if not execution_log_json:
        return execution_log_json

    return sanitize_json_string(execution_log_json)


def sanitize_response(response: Optional[str]) -> Optional[str]:
    """
    Sanitize an agent response before database persistence.

    Args:
        response: Agent response text

    Returns:
        Sanitized response
    """
    if not response:
        return response

    return sanitize_text(response)

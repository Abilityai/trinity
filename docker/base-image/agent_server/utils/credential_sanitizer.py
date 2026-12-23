"""
Credential sanitization utility.

Redacts sensitive values from text output to prevent credential leakage
via execution logs, subprocess output, and agent responses.

Security: This module is critical for preventing credential exposure.
All subprocess output and agent responses should be filtered through this.
"""

import os
import bisect
import re
import json
import logging
from urllib.parse import parse_qs, urlsplit
from pathlib import Path
from typing import Dict, List, Optional, Set, Any

def _unquote_env_value(value: str) -> str:
    """The `.env` decoder, borrowed rather than re-implemented (#2023).

    This module builds the REDACTION set, so a decoder that disagrees with the
    one executions use means a credential is delivered in one form and searched
    for in another — i.e. silently not redacted from logs. It was a fourth copy
    of `.strip('"').strip("'")`; before the encoding became reversible the two
    agreed (both corrupted identically) and redaction happened to work.

    Resolved by PATH rather than by import name because this file is loaded in
    three shapes — as `agent_server.utils.credential_sanitizer` (package),
    flat, and standalone by path in the tests — and only the path is the same
    in all three. `services.execution_env` in particular resolves to the
    BACKEND package in a test process, which is a different module entirely.
    Falls back to the old positional strip only if the sibling cannot be
    loaded at all, so log redaction degrades rather than disappearing.
    """
    global _unquote_impl
    if _unquote_impl is None:
        try:
            import importlib.util as _ilu

            _target = Path(__file__).resolve().parents[1] / "services" / "execution_env.py"
            _spec = _ilu.spec_from_file_location("_agent_execution_env", _target)
            _mod = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            _unquote_impl = _mod.unquote_env_value
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "Could not load the shared .env decoder (%s); falling back to "
                "positional stripping — quote-bearing credentials may not be "
                "redacted from logs", exc,
            )
            _unquote_impl = lambda v: v.strip().strip('"').strip("'")  # noqa: E731
    return _unquote_impl(value)


_unquote_impl = None

logger = logging.getLogger(__name__)

# Known sensitive environment variable patterns (case-insensitive)
SENSITIVE_VAR_PATTERNS = [
    r'.*API_KEY.*',
    r'.*API_SECRET.*',
    r'.*TOKEN.*',
    r'.*SECRET.*',
    r'.*PASSWORD.*',
    r'.*CREDENTIAL.*',
    r'.*PRIVATE_KEY.*',
    r'.*AUTH.*',
    r'.*BEARER.*',
    r'ANTHROPIC_.*',
    r'OPENAI_.*',
    r'GITHUB_.*',
    r'GH_.*',
    r'AWS_.*',
    r'AZURE_.*',
    r'GCP_.*',
    r'GOOGLE_.*',
    r'STRIPE_.*',
    r'TWILIO_.*',
    r'SENDGRID_.*',
    r'SLACK_.*',
    r'DISCORD_.*',
    r'TRINITY_MCP.*',
    r'FIBERY_.*',
    r'DATABASE_.*',
    r'DB_.*',
    r'REDIS_.*',
    r'MONGO_.*',
    r'POSTGRES_.*',
    r'MYSQL_.*',
]

# Credential value patterns (values that look like secrets regardless of variable name)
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
    # the backend's `utils/sign_in_token.py`): the same secret part after the connection's id.
    r'trinity_si[tc]_(?:[ar]_)?[0-9a-f]{32}_[A-Za-z0-9_-]{43}',
    # One rule for the whole `sk-` family (#2208). Three prefix-specific patterns
    # meant every NEW variant shipped unredacted until someone noticed: the
    # generic `sk-[a-zA-Z0-9]{20,}` stops at the first hyphen, so an OpenAI
    # SERVICE-ACCOUNT key (`sk-svcacct-...`) matched none of them and passed
    # through logs and error bodies in clear text. Allowing `-`/`_` after the
    # prefix covers sk-proj-, sk-ant-, sk-svcacct- and whatever comes next.
    r'sk-[A-Za-z0-9][A-Za-z0-9_-]{19,}',
    r'ghp_[a-zA-Z0-9]{36,}',          # GitHub PAT (classic, ~40 chars)
    r'github_pat_[a-zA-Z0-9_]{22,}',  # GitHub PAT (fine-grained, ~93 chars)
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

# Compiled patterns for performance
_sensitive_var_re = [re.compile(p, re.IGNORECASE) for p in SENSITIVE_VAR_PATTERNS]

# --- #1661: linear KEY=value redaction -------------------------------------
# The patterns above describe VARIABLE NAMES (`.*TOKEN.*` means "a name
# containing TOKEN"). Stage 3 below used to compose each one into a
# LINE-scanning regex — `(.*TOKEN.*)=(["\']?)([^\s"\']+)\2` — i.e. two
# unbounded `.*` around a literal, re-scanned from every offset of the line.
# Cost was superlinear in line length: ~6.8s for `.*TOKEN.*` alone on an 8 KB
# line, ~10 CPU-minutes on the 44 KB tool-result lines that triggered #1661.
# That is what pegged a core: the agent-server reader thread was not blocked on
# a pipe, it was *computing* — which is why the #728/#1502 pipe fixes never
# helped, and why it "self-cleared" (the regex eventually finished).
#
# One linear pass instead: find `key=value` pairs, then test the (short) key.
# The key is bounded by delimiters, and the lookbehind stops the engine from
# retrying every offset inside a long unbroken token (a 44 KB base64 blob would
# otherwise reintroduce quadratic cost).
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
    _literal_from_pattern(p) for p in SENSITIVE_VAR_PATTERNS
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
    if _is_public_google_consent_match(match, get_credential_values()):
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


_secret_value_re = [re.compile(p) for p in SECRET_VALUE_PATTERNS]

# trinity-enterprise#1597 (E11): a key shape this image does not know, supplied
# by the platform in the container baseline (a comma-separated list of
# prefixes). Read from the process env at import — before any `.env` mirror —
# and validated, so a blank or one-letter prefix cannot redact ordinary text.
EXTRA_SECRET_PREFIXES_ENV = "TRINITY_EXTRA_SECRET_PREFIXES"
_EXTRA_PREFIX_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{2,31}")


def _extra_prefix_patterns(raw: Optional[str]) -> List["re.Pattern[str]"]:
    patterns = []
    for prefix in (raw or "").split(","):
        prefix = prefix.strip()
        if _EXTRA_PREFIX_RE.fullmatch(prefix):
            patterns.append(re.compile(re.escape(prefix) + r"[A-Za-z0-9_-]{16,}"))
    return patterns


_secret_value_re.extend(_extra_prefix_patterns(os.environ.get(EXTRA_SECRET_PREFIXES_ENV)))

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

# Cache for known credential values (loaded from environment)
_credential_values: Optional[Set[str]] = None

REDACTION_PLACEHOLDER = "***REDACTED***"

# --- #3840: config values that share a vendor prefix are not secrets ----------
# The vendor prefixes in SENSITIVE_VAR_PATTERNS (`FIBERY_.*`, `GITHUB_.*`,
# `TRINITY_MCP.*`, …) also put the VALUE of every matching variable into the
# exact-value set, and step 1 of `sanitize_text` erases that value wherever it
# appears. So `FIBERY_HOST=acme.fibery.io` erased the hostname from every link
# an agent handed out: `https://***REDACTED***/Client_Ops/Client_Tasks/3103`.
#
# A name ending in a non-secret suffix stays out of the VALUE set, unless the
# name also carries a secret word: `SLACK_WEBHOOK_URL` and `FIBERY_TOKEN_URL`
# still redact, because a webhook URL IS the credential. Only the value set
# narrows: the `KEY=value` pass keeps every vendor prefix, so `FIBERY_HOST=…`
# in a dump still redacts.
#
# The URL suffixes are exempted on the name AND the value (#3876 review). A URL
# can carry its credential where neither `redact_url_userinfo` nor the
# `KEY=value` pass looks: a capability path (`SLACK_RESPONSE_URL`, a private
# iCal feed), a SAS `&sig=`, a fragment, `;PWD=` connection-string pairs, or
# userinfo the #3770 regex stops short of (`app:ab"cd@db`). So a `_URL/_URI/
# _ENDPOINT` value leaves the set only when it is a plain URL; anything else —
# including anything that fails to parse — stays in (fail-closed).
#
# The other non-secret suffixes are exempted on the value too (second #3876
# review): `DB_HOST=Server=x;Pwd=…`, `MONGO_HOST=mongodb://app:ab"cd@db/app` and
# `DATABASE_PROJECT=Host=db;Password=…` carry a credential no other pass sees.
# A `_HOST/_REPO/_PROJECT/…` value leaves the set only when it is a plain
# config value — no `;@?#%"'`, whitespace, backslash or `://` — which a
# hostname, `org/repo`, a region or a project id never needs.
_NON_SECRET_NAME_SUFFIXES = (
    "_HOST", "_HOSTNAME", "_DOMAIN", "_PORT",
    "_REPO", "_REPOSITORY", "_BRANCH", "_ORG", "_OWNER", "_TEAM_ID",
    "_WORKSPACE", "_REGION", "_PROJECT", "_PROJECT_ID",
)
_URL_NAME_SUFFIXES = ("_URL", "_URI", "_ENDPOINT")
# `PAT` matches `secret_settings._CREDENTIAL_SUFFIXES` (`_pat`).
_SECRET_NAME_WORDS = (
    "KEY", "TOKEN", "SECRET", "PASS", "PWD", "CREDENTIAL", "AUTH", "BEARER",
    "HOOK", "SIGN", "DSN", "PAT",
)
_PLAIN_URL_SCHEMES = frozenset({"http", "https", "ws", "wss"})
# What a plain `_HOST/_REPO/…` value never contains (second #3876 review).
_NOT_PLAIN_CONFIG_CHARS = frozenset(";@?#%\"' \t\r\n\\")
# A path segment of a plain URL: short, unencoded, and not token-shaped.
_PLAIN_SEGMENT_RE = re.compile(r"[A-Za-z0-9._~-]{0,32}\Z")
_SECRET_SEGMENT_WORDS = (
    "KEY", "TOKEN", "SECRET", "PRIVATE", "SIG", "PASS", "PWD", "AUTH",
    "CRED", "HOOK",
)


def _is_token_shaped(segment: str) -> bool:
    """16+ characters: what an opaque credential looks like.

    Whatever the alphabet (second #3876 review) — a capability URL's last
    segment can be letters only, a private feed id digits only. A real path
    word that long is rare enough that keeping it redacted is the cheap side."""
    return len(segment) >= 16


def _is_plain_config_value(value: str) -> bool:
    """True only for a `_HOST/_REPO/_PROJECT/…` value that can carry no
    credential: none of `;@?#%"'`, whitespace, backslash or `://` (#3876)."""
    return "://" not in value and not any(c in _NOT_PLAIN_CONFIG_CHARS for c in value)


def _is_plain_url(value: str) -> bool:
    """True only for a URL that can carry no credential (#3876 review).

    `scheme://host[:port][/path]` with an http(s)/ws(s) scheme, no userinfo,
    no query, no fragment, no `;` pairs, no percent-encoding, and only short
    path segments that are neither token-shaped nor named like a secret.
    Every other value — including one that does not parse — is not plain.
    """
    if any(c in value for c in ";@?#%\"' \t\r\n\\"):
        return False
    try:
        parts = urlsplit(value)
        parts.port  # raises on a malformed port
    except ValueError:
        return False
    if parts.scheme.lower() not in _PLAIN_URL_SCHEMES or not parts.hostname:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if parts.query or parts.fragment:
        return False
    for segment in parts.path.split("/"):
        if not _PLAIN_SEGMENT_RE.match(segment) or _is_token_shaped(segment):
            return False
        upper = segment.upper()
        if any(word in upper for word in _SECRET_SEGMENT_WORDS):
            return False
    return True


def _is_credential_value(var_name: str, var_value: str) -> bool:
    """True if the VALUE of `var_name` belongs in the exact-value set (#3840)."""
    if not any(pattern.match(var_name) for pattern in _sensitive_var_re):
        return False
    upper = var_name.upper()
    if any(word in upper for word in _SECRET_NAME_WORDS):
        return True
    if upper.endswith(_URL_NAME_SUFFIXES):
        return not _is_plain_url(var_value)
    if upper.endswith(_NON_SECRET_NAME_SUFFIXES):
        return not _is_plain_config_value(var_value)
    return True


def _load_credential_values() -> Set[str]:
    """
    Load actual credential values from environment and .env file.
    These are the exact values we need to redact.
    """
    values = set()

    # Get values from environment variables matching sensitive patterns
    for var_name, var_value in os.environ.items():
        if var_value and len(var_value) >= 8:  # Skip short values
            if _is_credential_value(var_name, var_value):
                values.add(var_value)

    # Also read from .env file if it exists
    env_file = os.path.expanduser("~/.env")
    if os.path.exists(env_file):
        try:
            with open(env_file, 'r') as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith('#') and '=' in line:
                        var_name, _, var_value = line.partition('=')
                        var_name = var_name.strip()
                        # #2023: the SAME decoder the execution env uses. This
                        # was a fourth copy of `.strip('"').strip("'")`, and it
                        # is the one that builds the REDACTION set — so once the
                        # writer/reader pair became reversible, a credential
                        # containing a quote was held here in its escaped form
                        # while executions received the unescaped one, and
                        # `sanitize_text()` stopped redacting it from logs.
                        # Before that fix the two agreed (both corrupted
                        # identically), so redaction happened to work.
                        var_value = _unquote_env_value(var_value.strip())
                        if var_value and len(var_value) >= 8:
                            if _is_credential_value(var_name, var_value):
                                values.add(var_value)
        except Exception as e:
            logger.warning(f"Failed to read .env file for credential values: {e}")

    return values


def get_credential_values() -> Set[str]:
    """Get cached set of known credential values."""
    global _credential_values
    if _credential_values is None:
        _credential_values = _load_credential_values()
        logger.debug(f"Loaded {len(_credential_values)} credential values for sanitization")
    return _credential_values


def refresh_credential_values():
    """Refresh the credential values cache (call after credential injection)."""
    global _credential_values
    _credential_values = _load_credential_values()
    logger.info(f"Refreshed credential cache with {len(_credential_values)} values")


def add_credential_value(value: Optional[str]) -> None:
    """Stage ONE value for redaction without a full reload (#3470).

    A per-spawn `auth_override` credential lives in neither `.env` nor
    `os.environ` — it is a layer of one subprocess's env — so the loaders above
    can never see it. Register it here before the spawn so a stray echo in
    stdout/stderr is masked like every other credential. Survives a later
    `refresh_credential_values()` only if the loader finds it, which it will
    not; that is acceptable because the value is gone from the process the
    moment the spawn exits.
    """
    if not value or len(value) < 8:
        return
    get_credential_values().add(value)


# URL userinfo: `scheme://user:secret@host/...` → `scheme://***@host/...`
#
# Shape-INDEPENDENT, and that is the point. The value patterns above only catch
# tokens whose prefix we already know; this catches any credential embedded in a
# URL, including formats that do not exist yet. Trinity writes git remotes as
# `https://oauth2:<PAT>@github.com/...` (and `x-access-token:` in the field), so
# every git subprocess carries a live PAT in its argv.
#
# Anchored on `://` and stopping at the first `@` before any `/`, so a path or
# query containing `@` is untouched. The span also stops at `"`, `<`, `>` and an
# escaped quote `\"`: none can appear unencoded in userinfo, and they delimit JSON
# strings (nested ones too) and HTML attributes, so compact JSON pairing a URL with
# a later email is left intact (#3769); a bare `\` still matches (`CORP\user:pw@`).
# Same pattern as the backend copy.
_URL_USERINFO_RE = re.compile(r"(://)(?:[^/@\s\"\\<>]|\\(?!\"))+@")


def redact_url_userinfo(text: str) -> str:
    """Strip credentials from URLs. Promoted from `routers/git.py` (#1595) so
    every log exit can use it, not just the two git-stderr sinks it was written
    for."""
    if not text:
        return text
    return _URL_USERINFO_RE.sub(r"\1***@", text)


def sanitize_cmdline(cmd: str) -> str:
    """Sanitize a process command line before it reaches a log sink.

    THE entry point for anything read out of `/proc/<pid>/cmdline` or otherwise
    derived from argv. A reaped `git remote-https` carries the PAT in argv, and
    logging it verbatim wrote a live credential into the container log, into
    Vector's persisted archives, and into any snapshot of the log volume.

    Log level is not a mitigation: agent logs are routed by container class with
    no level filter, so INFO and WARNING persist identically.
    """
    return sanitize_text(redact_url_userinfo(cmd))


def sanitize_text(text: str) -> str:
    """
    Sanitize sensitive values from text.

    This function:
    1. Replaces known credential values with REDACTED
    2. Replaces values matching secret patterns (API keys, tokens)
    3. Redacts values in key=value format where key matches sensitive patterns

    Args:
        text: Text that may contain sensitive values

    Returns:
        Sanitized text with credentials replaced by ***REDACTED***
    """
    if not text:
        return text

    result = text

    # 0. Redact URL userinfo FIRST. It is shape-independent, so it covers
    #    credentials the value patterns below would miss entirely — including a
    #    PAT format that does not exist yet.
    result = redact_url_userinfo(result)

    # 1. Replace known credential values (exact match)
    for value in get_credential_values():
        if value in result:
            result = result.replace(value, REDACTION_PLACEHOLDER)

    # 2. Replace values matching secret patterns. A key that colour codes
    #    split first, before the per-pattern pass cuts it short.
    result = _redact_split_keys(result)
    for pattern in _secret_value_re:
        result = pattern.sub(REDACTION_PLACEHOLDER, result)

    # 3. Redact key=value pairs where key is sensitive
    # Handle: KEY=value, KEY="value", KEY='value'
    # #1661: ONE linear pass (see _KV_LINE_RE) — this used to compile a
    # line-scanning regex per name pattern, which cost CPU-minutes on a large
    # line and pegged a core.
    result = _redact_kv_pairs(result)

    return result


def sanitize_dict(data: Dict[str, Any], depth: int = 0, max_depth: int = 10) -> Dict[str, Any]:
    """
    Recursively sanitize sensitive values in a dictionary.

    Args:
        data: Dictionary that may contain sensitive values
        depth: Current recursion depth
        max_depth: Maximum recursion depth to prevent infinite loops

    Returns:
        Sanitized dictionary with credentials replaced. Past ``max_depth`` the
        subtree is replaced with ``REDACTION_PLACEHOLDER``, not walked (fail
        closed, #3312) — the root itself is never cut.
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
    """
    Recursively sanitize sensitive values in a list.

    Args:
        data: List that may contain sensitive values
        depth: Current recursion depth
        max_depth: Maximum recursion depth

    Returns:
        Sanitized list with credentials replaced. Past ``max_depth`` the
        subtree is replaced with ``REDACTION_PLACEHOLDER``, not walked (fail
        closed, #3312) — the root itself is never cut.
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


def sanitize_execution_log(log_entries: List[Dict]) -> List[Dict]:
    """
    Sanitize an execution log (list of Claude Code JSON messages).

    This specifically handles the Claude Code stream-json format,
    sanitizing tool outputs, responses, and any embedded content.

    Args:
        log_entries: List of Claude Code JSON messages

    Returns:
        Sanitized log entries
    """
    if not log_entries:
        return log_entries

    return sanitize_list(log_entries)


def sanitize_subprocess_line(line: str) -> str:
    """
    Sanitize a single line of subprocess output.

    Optimized for line-by-line processing of Claude Code stream output.

    Args:
        line: Single line of subprocess output (may be JSON)

    Returns:
        Sanitized line
    """
    if not line:
        return line

    # Try to parse as JSON for structured sanitization
    line_stripped = line.strip()
    if line_stripped.startswith('{') or line_stripped.startswith('['):
        try:
            data = json.loads(line_stripped)
            if isinstance(data, dict):
                sanitized = sanitize_dict(data)
            elif isinstance(data, list):
                sanitized = sanitize_list(data)
            else:
                return sanitize_text(line)
            return json.dumps(sanitized)
        except (json.JSONDecodeError, RecursionError):
            # RecursionError: too deep for json.loads (#3312) — text pass below
            pass

    # Fall back to text sanitization
    return sanitize_text(line)

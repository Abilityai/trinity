"""abilityai/trinity-enterprise#1597: no private product term in this public repository.

The managed model source seam is generic: this repository says only "a managed
model source". The hosted service's level ids, its refusal codes, its route,
its header, its key prefix and the private module's table names belong to the
private module, which supplies them at runtime (the codes into the agent's
baseline, the key prefix to both sanitizers, the words to the platform).

The terms are held here as SHA-256 digests, so this guard does not itself
publish them. Every tracked text file outside the private submodules is cut
into words (``[A-Za-z0-9_-]+``, lower-cased); a word whose digest is listed — or
whose first seven characters' digest is the key prefix's — fails the test with
the file and line. Adding a term: put its digest here, never the term.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]

# sha256 of each private term (lower-case).
_TERM_DIGESTS = frozenset({
    "e678a7e5f89ce70e7ffb361099a01eb66224e9272b87ed95341b43af689fa14a",
    "d922c7434e9513779147840a13b63a40440e0fd971741ab15f2808d4f6da9dd6",
    "1f736d94985b1c5f8c4c75d507e73de81a50dc4bf58f6eeff1f2ce33bf0fec84",
    "10064f9732e988a96d483c11ed5778665c3ed1e06aed6df8447bca30ecd5cddf",
    "eff2230040202486ae5524304b313bdbc58eefe9a301f08ff4e7e5cc1024d380",
    "4905b75b4329d8057aa8a02b2e5fb858b51db39ed166c8392464c1451f614c62",
    "6d2d88eaa52d58e2b13dc78480be3a592e6701f4932f40f14857da6bfe709581",
    "b4c78552c6cfd793973940af88837c6b32f44e56ee5ec91800af32b91101f414",
    "5ecfd2ec634b4702470fdf1fcd26cefd6ce07470e7977f0cf3cc5206eab89526",
    "17fdf8a3e57621b58c95abbac24e115348466ef2835e88ec6e3233fc9b107a73",
    "b85e973c918566a4b25c7d5a23e3ab57d6c6ad8a959969c1f7a79eab27099e7f",
    "e886fed973c6e0b7aff2fcf2c7df0aa82fb5b2076677d64074bb7d90d94485fb",
    "869874a32fd32c00636f52dc8032f557f97427d0724e756fefc599c8a77fe742",
    "d23848af667c74b45a16810f2faa7f2b6bb91820a808942e3c2e5a2cbc34ce81",
    "3e3c6eea3961d0a58119b1de337c78928689e9e27bb863c8b2ec14bae182ed02",
    "b8a8869e8b4c878c204e25ddd427e7adbddbaed1f5199e01c2b4bdccacbb64c8",
    "334cc806d70c48b4348b797a7affe806641d84e54651be870b2203b54c64aa31",
    "2e1cb01aa786ee278effda4fb4bc9e092e2302ec4007b05fcfb3608b6b972974",
})
# sha256 of the seven-character key prefix.
_PREFIX_DIGEST = "f90595527a0c8a46a522a8b377a753ca01c020b6ad47e638cbb52a504b38deba"
_PREFIX_LEN = 7
# The shortest listed term is nine characters; a shorter word cannot hold one.
_MIN_TERM = 9

_WORD = re.compile(r"[A-Za-z0-9_-]+")
_SKIP_PREFIXES = (".claude/", "src/backend/enterprise/")
_MAX_BYTES = 4 * 1024 * 1024


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _hits(text: str, terms=_TERM_DIGESTS, prefix=_PREFIX_DIGEST):
    seen = {}
    for lineno, line in enumerate(text.splitlines(), 1):
        for word in _WORD.findall(line):
            word = word.lower()
            if word in seen:
                hit = seen[word]
            else:
                # A word may carry the term inside it: "/route" splits clean, but
                # "x-term" or "term-suffix" do not, so every hyphen/underscore
                # boundary is tried too.
                hit = _digest(word) in terms or (
                    len(word) > _PREFIX_LEN and _digest(word[:_PREFIX_LEN]) == prefix)
                if not hit and len(word) > _MIN_TERM and ("-" in word or "_" in word):
                    parts = re.split(r"(?=[-_])|(?<=[-_])", word)
                    for i in range(len(parts)):
                        for j in range(i + 1, len(parts) + 1):
                            if _digest("".join(parts[i:j])) in terms:
                                hit = True
                                break
                        if hit:
                            break
                seen[word] = hit
            if hit:
                yield lineno


def _tracked_files():
    out = subprocess.run(["git", "ls-files", "-z"], cwd=_REPO, capture_output=True, check=True)
    for name in out.stdout.decode().split("\0"):
        if name and not name.startswith(_SKIP_PREFIXES):
            yield name


def test_the_guard_finds_a_planted_term():
    """The guard bites, through the same matcher, on terms invented here: a
    made-up term and prefix are planted as digests, so no real one is written
    or rebuilt in this file."""
    term, key_prefix = "quorbel-vantix", "zqxv_k_"
    terms, prefix = frozenset({_digest(term)}), _digest(key_prefix)
    assert list(_hits("see " + term + " here", terms, prefix)) == [1]
    assert list(_hits("x-" + term + "-suffix", terms, prefix)) == [1]
    assert list(_hits("prefix " + key_prefix + "A" * 20, terms, prefix)) == [1]
    assert list(_hits("a managed model source refused the call", terms, prefix)) == []


def test_no_private_term_in_the_public_repository():
    if not (_REPO / ".git").exists():
        pytest.skip("not a git checkout")
    found = []
    for name in _tracked_files():
        path = _REPO / name
        try:
            if not path.is_file() or path.stat().st_size > _MAX_BYTES:
                continue
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\0" in raw[:8192]:
            continue
        text = raw.decode("utf-8", errors="ignore")
        for lineno in _hits(text):
            found.append(f"{name}:{lineno}")
    assert not found, "private product term in the public repository:\n" + "\n".join(found[:50])

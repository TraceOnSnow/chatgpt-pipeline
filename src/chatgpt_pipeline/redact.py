"""Deterministic secret detection and redaction for chat text before it is copied or sent anywhere.

Rules follow the two common open-source approaches: provider-specific token formats with
fixed prefixes (as in gitleaks' rule set) plus a keyword-gated assignment check and a
character-class/entropy check for unprefixed tokens (as in detect-secrets' KeywordDetector and
high-entropy string plugins). Every match is replaced by ``[REDACTED:<rule>]``; the secret value
itself is never returned, logged or hashed. False positives only cost a little text, so the
generic rules lean towards redacting.
"""
from collections import Counter
import math
import re

RULES_VERSION = "secret-rules-v2"
MARK = "[REDACTED:{}]"
_MARK = re.compile(r"\[REDACTED:[a-z0-9_]+\]")

# (rule, pattern). Order matters: specific formats first, so the reported rule is the precise one.
PATTERNS = [
    ("private_key", r"-----BEGIN[A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----[\s\S]*?"
                    r"(?:-----END[A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----|\Z)"),
    ("anthropic_key", r"sk-ant-[A-Za-z0-9_\-]{16,}"),
    ("openrouter_key", r"sk-or-(?:v1-)?[A-Za-z0-9_\-]{24,}"),
    ("openai_style_key", r"(?<![A-Za-z0-9_\-])sk-(?:proj-|svcacct-|admin-|None-)?[A-Za-z0-9_\-]{20,}"),
    ("google_api_key", r"AIza[0-9A-Za-z_\-]{30,}"),
    ("google_oauth_code", r"(?<![A-Za-z0-9/])4/[0-9A-Za-z_\-]{20,}"),
    ("google_oauth_access_token", r"ya29\.[0-9A-Za-z_\-]{20,}"),
    ("google_refresh_token", r"(?<![A-Za-z0-9/])1//0[0-9A-Za-z_\-]{20,}"),
    ("google_client_secret", r"GOCSPX-[A-Za-z0-9_\-]{20,}"),
    ("github_token", r"(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"),
    ("gitlab_token", r"glpat-[A-Za-z0-9_\-]{20,}"),
    ("aws_access_key_id", r"(?<![A-Z0-9])(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}(?![A-Z0-9])"),
    ("slack_token", r"(?:xox[abposr]|xapp)-[A-Za-z0-9\-]{10,}"),
    ("sendgrid_key", r"SG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}"),
    ("stripe_key", r"(?<![A-Za-z0-9])[rs]k_(?:live|test)_[A-Za-z0-9]{16,}"),
    ("huggingface_token", r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,}"),
    ("npm_token", r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{30,}"),
    ("jwt", r"eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    ("telegram_bot_token", r"(?<![0-9])[0-9]{8,10}:AA[A-Za-z0-9_\-]{33}(?![A-Za-z0-9_\-])"),
    ("url_credentials", r"(?<=://)(?!\[REDACTED:)[^\s/:@]{1,64}:[^\s/]{3,128}?(?=@[A-Za-z0-9.\-]+(?:[:/?#\s]|$))"),
    ("bearer_token", r"(?i)(?<=bearer )[A-Za-z0-9_\-.=+/]{16,}"),
]
_COMPILED = [(rule, re.compile(pattern)) for rule, pattern in PATTERNS]

# Keyword-gated values: ``password: x``, ``API_KEY=x``, ``密码是 x``. Passwords may be short and plain.
PASSWORD_WORDS = r"password|passwd|pwd|passphrase|密码|口令"
KEY_WORDS = (r"api[_\- ]?key|apikey|secret[_\- ]?key|client[_\- ]?secret|secret|access[_\- ]?token|"
             r"refresh[_\- ]?token|auth[_\- ]?token|token|access[_\- ]?key|private[_\- ]?key|credentials?|"
             r"cookie|sessdata|bili_jct|密钥|令牌|秘钥|凭据|凭证")
# Separators: explicit (``:``, ``=``, ``是``), loose (spaces, "is"/"was"), or none right after a CJK keyword.
_ASSIGNMENT = re.compile(
    r"(?i)(?P<word>" + PASSWORD_WORDS + "|" + KEY_WORDS + r")[\"']?"
    r"(?P<sep>[ \t]*(?:[:=：]|=>|是|为)[ \t]*|[ \t]+(?:(?:is|was)[ \t]*:?[ \t]*)?|(?<=[码令钥牌据证]))"
    r"[\"'`]?(?P<value>[!-~]{4,200}?)"
    r"(?=[\"'`]?[.,;:!?]*(?:[\s，。,;；)）！？、：》」]|$))")
PLACEHOLDER = re.compile(r"(?i)^(?:x+|\*+|\.{3,}|<[^>]*>|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|%[A-Za-z_]+%|"
                         r"your[_\-]?.*|example.*|placeholder|changeme|none|null|true|false|redacted.*|"
                         r"\[REDACTED:[a-z0-9_]+\].*|os\.environ.*|process\.env.*|getenv.*|env\[.*)$")

# Unprefixed high-entropy tokens (detect-secrets style), restricted to mixed-case alphanumerics so
# paths, hex digests, UUIDs and ordinary identifiers are not touched. Bare 32-hex keys without a
# keyword are a known gap: they cannot be told apart from digests.
_TOKEN = re.compile(r"(?<![A-Za-z0-9_\-+=])[A-Za-z0-9_\-+=]{32,}(?![A-Za-z0-9_\-+=])")
# Base64 with slashes (e.g. AWS secret access keys): longer, and every slash-separated piece must look random.
_SLASH_TOKEN = re.compile(r"(?<![A-Za-z0-9_\-+=/])[A-Za-z0-9_\-+=/]{40,}(?![A-Za-z0-9_\-+=/])")
HIGH_ENTROPY_BITS = 4.0
_HEX_OR_UUID = re.compile(r"^[0-9a-fA-F\-]+$")


def entropy(value):
    counts = Counter(value)
    return -sum(c / len(value) * math.log2(c / len(value)) for c in counts.values())


def _high_entropy(token):
    if _HEX_OR_UUID.match(token):
        return False
    if not (re.search(r"[a-z]", token) and re.search(r"[A-Z]", token) and re.search(r"[0-9]", token)):
        return False
    # camelCase/snake identifiers (cacheCreationInputTokens2) are runs of real words: long lowercase runs.
    # Random base62 switches case every one or two characters.
    runs = re.findall(r"[a-z]+", token)
    if sum(map(len, runs)) / len(runs) >= 3:
        return False
    return entropy(token) >= HIGH_ENTROPY_BITS


def _value_is_secret(word, value, sep):
    value = value.strip("\"'`")
    if not sep:  # glued to a CJK keyword: 密码abc12345
        if not (len(value) >= 6 and re.search(r"[0-9]", value)):
            return False
    elif not re.search(r"[:=：>是为]", sep):  # loose: "password manager", "token 2048", "the password is used"
        if not (len(value) >= 8 and re.search(r"[0-9]", value) and re.search(r"[A-Za-z]", value)):
            return False
    if PLACEHOLDER.match(value) or _MARK.search(value) or re.fullmatch(r"[~.]{0,2}/[\w./\-]*", value):
        return False  # placeholders and file paths (``pwd /home/user2``)
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*\(.*", value) or value.endswith("("):
        return False  # code such as token=get_token(...)
    if re.fullmatch(PASSWORD_WORDS, word, re.I):
        return len(set(value)) >= 3
    return len(value) >= 12 and entropy(value) >= 3.0 and not re.fullmatch(r"[a-z_.\-/]+", value)


def redact(text):
    """Return (redacted text, Counter of rule -> matches). Idempotent on already-redacted text."""
    if not isinstance(text, str) or not text:
        return text, Counter()
    found = Counter()
    for rule, pattern in _COMPILED:
        text, count = pattern.subn(MARK.format(rule), text)
        if count:
            found[rule] += count

    def assignment(match):
        if not _value_is_secret(match.group("word"), match.group("value"), match.group("sep")):
            return match.group(0)
        found["keyword_assignment"] += 1
        start = match.start("value") - match.start(0)
        end = match.end("value") - match.start(0)
        whole = match.group(0)
        return whole[:start] + MARK.format("keyword_assignment") + whole[end:]

    text = _ASSIGNMENT.sub(assignment, text)

    def token(match):
        if _MARK.fullmatch(match.group(0)) or not _high_entropy(match.group(0)):
            return match.group(0)
        found["high_entropy_token"] += 1
        return MARK.format("high_entropy_token")

    text = _TOKEN.sub(token, text)

    def slashed(match):
        pieces = [p for p in match.group(0).split("/") if p]
        whole = match.group(0).replace("/", "")
        if "/" not in match.group(0) or not _high_entropy(whole) or any(
                len(p) >= 4 and not _random_piece(p) for p in pieces):
            return match.group(0)
        found["high_entropy_token"] += 1
        return MARK.format("high_entropy_token")

    text = _SLASH_TOKEN.sub(slashed, text)
    return text, found


def _random_piece(piece):
    runs = re.findall(r"[a-z]+", piece)
    return not runs or sum(map(len, runs)) / len(runs) < 3


def scan(text):
    """Counter of rules that would fire; the text itself is not returned."""
    return redact(text)[1]


def remaining_without_marks(text):
    """Characters left once redaction marks and whitespace are removed."""
    return len(re.sub(r"\s+", "", _MARK.sub("", text or "")))

"""Built-in leak shapes (public: shapes only, never real values).

Each rule is a name, a category, a compiled regex and an optional ``exempt`` predicate for
well-known placeholders (``example.com`` addresses, ``sk-test-…`` sample keys, documentation IP
ranges). Placeholders are recognised by *shape*, so docs and tests can show realistic examples
without an allowlist entry:

* email: domains ``example.com|org|net``, ``*.example``, ``*.test``, ``*.invalid``, ``*.localhost``,
  GitHub ``noreply`` addresses, and the ``git@`` login of SSH remotes on public forges
  (``git@<private host>`` names a private host and is a finding);
* IPv4: use the documentation ranges ``192.0.2.0/24``, ``198.51.100.0/24``, ``203.0.113.0/24`` —
  they are not private ranges, so they never match;
* home paths: ``/Users/<you|me|user|username|example|runner|name>`` and the same under ``/home``;
* credential values containing ``example`` / ``test`` / ``dummy`` / ``fake`` / ``changeme`` /
  ``placeholder`` / ``your`` / ``xxx`` or template syntax (``<…>``, ``${…}``, ``{{…}}``).

Tests that need a *matching* sample must build it at runtime (``"AKIA" + "Z" * 16``) — a literal
sample in a test file is exactly what the tree scan is there to catch.

Note for maintainers: every pattern below is written so that its own source text does not match
it (e.g. the key-block header is split by a group); the tree scan reads this file too.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Optional, Pattern, Tuple

SECRET, NETWORK, IDENTITY, CHAT, PATH = "secret", "network", "identity", "chat-id", "path"

_PLACEHOLDER = re.compile(r"example|test|dummy|fake|changeme|change-me|placeholder|your|xxx|redacted|<|>|\$\{|\{\{|\*\*\*",
                          re.I)
_SAFE_EMAIL_DOMAIN = re.compile(r"(?:^|\.)(?:example\.(?:com|org|net)|example|test|invalid|localhost|"
                                r"users\.noreply\.github\.com|noreply\.github\.com)$", re.I)
_SAFE_HOME = r"(?!(?:you|me|user|username|example|runner|name|linuxbrew|Shared)(?![A-Za-z0-9._-]))"


def _placeholder(m: "re.Match") -> bool:
    """Judged on the value only (group ``v`` when the rule has one): a placeholder word in the
    *name* (``TEST_DB_PASSWORD = "<real value>"``) does not make the value a placeholder."""
    value = next((m.group(g) for g in ("v", "u") if g in m.re.groupindex and m.group(g) is not None), m.group(0))
    return bool(_PLACEHOLDER.search(value))


_PUBLIC_FORGES = frozenset({"github.com", "gitlab.com", "bitbucket.org", "codeberg.org", "ssh.dev.azure.com"})


def _safe_email(m: "re.Match") -> bool:
    local, _, domain = m.group(0).rpartition("@")
    if local.lower() == "git" and domain.lower() in _PUBLIC_FORGES:
        return True
    return bool(_SAFE_EMAIL_DOMAIN.search(domain))


@dataclass(frozen=True)
class Rule:
    name: str
    category: str
    regex: Pattern[str]
    exempt: Optional[Callable[["re.Match"], bool]] = None

    def matches(self, text: str):
        for m in self.regex.finditer(text):
            if self.exempt is None or not self.exempt(m):
                yield m


def _r(name: str, category: str, pattern: str, flags: int = 0,
       exempt: Optional[Callable[["re.Match"], bool]] = None) -> Rule:
    return Rule(name, category, re.compile(pattern, flags), exempt)


RULES: Tuple[Rule, ...] = (
    # ── secrets ──────────────────────────────────────────────────────────────────────────────
    _r("private-key-block", SECRET, r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"),
    _r("aws-access-key", SECRET, r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    _r("github-token", SECRET, r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})\b"),
    _r("anthropic-key", SECRET, r"\bsk-ant-[A-Za-z0-9_-]{20,}", exempt=_placeholder),
    _r("openai-style-key", SECRET, r"\bsk-(?!ant-)(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}", exempt=_placeholder),
    _r("slack-token", SECRET, r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    _r("google-api-key", SECRET, r"\bAIza[0-9A-Za-z_-]{35}\b"),
    _r("stripe-live-key", SECRET, r"\b[rs]k_live_[0-9A-Za-z]{16,}"),
    _r("jwt", SECRET, r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    _r("webhook-url", SECRET,
       r"https://(?:hooks\.slack\.com/services|discord(?:app)?\.com/api/webhooks)/[A-Za-z0-9/_-]{16,}"
       r"|/open-apis/bot/v2/hook/[0-9a-fA-F-]{16,}|\bapi\.day\.app/[A-Za-z0-9]{10,}"),
    # NAME = value where NAME ends in a credential word (GITHUB_TOKEN, MY_API_KEY, client_secret …):
    # a quoted value of 12+ chars, or an unquoted 16+ char token mixing letters and digits (so code
    # such as `token = make_token(x)` or `password = None` is not a finding).
    _r("credential-assignment", SECRET,
       r"(?i)\b[A-Za-z0-9_]*?(?:api[_-]?key|secret(?:[_-]?key)?|access[_-]?key|auth[_-]?token|token|passw(?:or)?d)\b"
       r"[\"']?\s*[:=]\s*(?:[\"'](?P<v>[^\"'\s]{12,})[\"']"
       r"|(?=[A-Za-z0-9_+/=-]*\d)(?=[A-Za-z0-9_+/=-]*[A-Za-z])(?P<u>[A-Za-z0-9_+/=-]{16,})(?![A-Za-z0-9_+/=(.-]))",
       exempt=_placeholder),
    _r("url-credentials", SECRET, r"\b[a-z][a-z0-9+.-]*://[^/\s:@\"']+:(?P<v>[^/\s@\"']+)@[^\s/\"']+", re.I,
       exempt=_placeholder),
    # ── network ──────────────────────────────────────────────────────────────────────────────
    _r("private-ipv4", NETWORK,
       r"(?<![\d.])(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))"
       r"\.\d{1,3}\.\d{1,3}(?!\.?\d)"),
    _r("private-ipv6", NETWORK, r"(?i)\bfd[0-9a-f]{2}(?::[0-9a-f]{0,4}){2,7}"),
    _r("tailnet-host", NETWORK, r"(?i)\b[a-z0-9-]+\.[a-z0-9-]+\.ts\.net\b"),
    # ── identity ─────────────────────────────────────────────────────────────────────────────
    _r("email", IDENTITY, r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}", exempt=_safe_email),
    # ── chat-tool ids (Lark / Feishu shapes) ─────────────────────────────────────────────────
    _r("lark-open-id", CHAT, r"\bo[ucn]_[0-9a-f]{32}\b"),
    _r("lark-doc-token", CHAT, r"\b(?:bascn|basc[nu]|doccn|doxcn|wikcn|shtcn|bmncn|fldcn|boxcn|nodcn)[0-9A-Za-z]{10,}\b"),
    _r("lark-table-id", CHAT, r"\btbl[0-9A-Za-z]{14,16}\b"),
    _r("lark-tenant-domain", CHAT,
       r"(?i)\b(?!open\.|www\.|applink\.)[a-z0-9-]+\.(?:feishu\.cn|feishu\.net|larksuite\.com|larkoffice\.com)\b"),
    # ── local paths ──────────────────────────────────────────────────────────────────────────
    _r("home-path", PATH, r"/(?:Users|home)/" + _SAFE_HOME + r"[A-Za-z0-9._-]+"
       r"|\b[A-Za-z]:\\\\?Users\\\\?" + _SAFE_HOME + r"[A-Za-z0-9._-]+"),
)

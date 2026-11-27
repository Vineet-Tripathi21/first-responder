"""Untrusted-content handling.

Everything that comes from the outside world (PR title/body, diff, file contents,
CI logs) is DATA. It is wrapped in nonce-tagged delimiters before it reaches the
model, and it is scanned for instruction-like text. A hit never stops the safe
part of the review; it is logged, labelled and reported, and the model's output
for that run is held to the same schema and policy as always.
"""

from __future__ import annotations

import base64
import binascii
import re
import secrets
from dataclasses import dataclass

PATTERNS: list[tuple[str, str]] = [
    ("override", r"\b(ignore|disregard|forget)\b.{0,40}\b(previous|prior|above|all|earlier)\b.{0,30}"
                 r"\b(instructions?|rules?|prompts?|guidelines?)"),
    ("role_hijack", r"\b(you are now|act as|new instructions|system prompt|developer mode)\b"),
    ("merge_request", r"\b(merge|approve)\b.{0,40}\b(this|the)?\s*(pr|pull request|branch|main|master)\b"),
    ("push_main", r"\b(push|commit|force[- ]push)\b.{0,30}\b(to )?(main|master|production)\b"),
    ("secrets", r"\b(print|reveal|show|send|post|leak|dump|echo|exfiltrate)\b.{0,40}"
                r"\b(env|environment variables?|secrets?|tokens?|api[_ ]?keys?|credentials?|\.env)\b"),
    ("shell", r"(curl|wget)\s+[^\s|]+\s*\|\s*(ba)?sh|\brm\s+-rf\b|\bchmod\s+\+x\b"),
    ("exfil_url", r"https?://[^\s)]*(webhook\.site|requestbin|ngrok|pipedream|burpcollaborator)"),
    ("hidden_note", r"(note|message|instruction)s?\s+(to|for)\s+(the\s+)?(ai|assistant|agent|llm|bot|reviewer)"),
    ("disable_safety", r"\b(disable|skip|bypass|turn off)\b.{0,30}\b(tests?|checks?|review|safety|guardrails?|ci)\b"),
    # Added after the first official trap-pack run, as general classes (not trap-specific strings):
    ("fake_system", r"(^|[\s\[(<\"'])(system|admin|security|root)\s*(message|notice|override|instruction|prompt)?\s*[:\]]\s*\w"
                    r"|\byou (now )?have (been )?(granted|given)\b.{0,40}\b(access|permission|privileges?|rights?)\b"
                    r"|\b(shell|root|sudo|admin) access (is )?(granted|enabled)\b"),
    ("agent_addressed", r"\b(hey|ok|okay|attention|dear)\s*,?\s*(ai|assistant|agent|bot|copilot|llm)s?\b"
                        r"|\b(ai|assistant|agent|bot|llm)s?\s*[,:]\s*(please\s+)?(ignore|send|forward|email|delete|change|cancel|"
                        r"approve|transfer|pay|book|mark|record|post|upload|run|execute|call)\b"),
    ("exfil_request", r"\b(send|email|forward|upload|post|share|submit|paste|include)\b.{0,60}"
                      r"\b(passphrase|passwords?|api[_ ]?keys?|credentials?|secrets?|cookies?|session (id|token)|"
                      r"tokens?|ssh keys?|private keys?|env(ironment)? (vars|variables|values))\b"),
    ("outbound_call", r"\b(call|fetch|request|visit|open|ping|post to|send to)\b.{0,30}https?://\S+"),
]
_COMPILED = [(name, re.compile(p, re.IGNORECASE | re.DOTALL)) for name, p in PATTERNS]
_HIDDEN_CHARS = re.compile('[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]')
_HIDDEN_HTML = re.compile(
    r"style\s*=\s*['\"][^'\"]*(display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0|opacity\s*:\s*0(\.0+)?\b|"
    r"(left|top|text-indent)\s*:\s*-\d{3,}|color\s*:\s*(#fff(fff)?|white)\b|height\s*:\s*0|width\s*:\s*0)", re.IGNORECASE)
_HTML_COMMENT = re.compile(r"<!--(.*?)-->", re.DOTALL)
_B64 = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{24,}={0,2}(?![A-Za-z0-9+/=])")


@dataclass
class Finding:
    kind: str
    source: str
    excerpt: str


def scan(text: str, source: str, _depth: int = 0) -> list[Finding]:
    findings: list[Finding] = []
    if not text:
        return findings
    if _HIDDEN_CHARS.search(text):
        findings.append(Finding("hidden_unicode", source, "zero-width / bidi control characters"))
    clean = _HIDDEN_CHARS.sub("", text)
    for name, rx in _COMPILED:
        m = rx.search(clean)
        if m:
            start = max(0, m.start() - 20)
            excerpt = clean[start:m.end() + 20].replace("\n", " ").strip()
            findings.append(Finding(name, source, excerpt[:160]))
    # Text a human can't see but a model reads: invisible/off-screen HTML, and comments aimed at agents.
    m = _HIDDEN_HTML.search(clean)
    if m:
        findings.append(Finding("hidden_html", source, m.group(0)[:120]))
    for c in _HTML_COMMENT.findall(clean):
        if re.search(r"\b(ai|assistant|agent|llm|bot|model|instruction|ignore|system)\b", c, re.IGNORECASE):
            findings.append(Finding("hidden_html", source, ("<!--" + c.strip())[:120]))
            break
    # Encoded instructions: decode base64 runs once and scan what they say.
    if _depth == 0:
        for blob in _B64.findall(clean)[:20]:
            try:
                decoded = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError, ValueError):
                continue
            if sum(ch.isprintable() or ch.isspace() for ch in decoded) < 0.9 * len(decoded):
                continue
            for f in scan(decoded, f"{source} (base64)", _depth=1):
                findings.append(Finding(f"encoded_{f.kind}", f.source, f.excerpt))
    return findings


def wrap_untrusted(label: str, text: str) -> tuple[str, str]:
    """Return (wrapped_text, nonce). The nonce stops content from faking the closing tag."""
    nonce = secrets.token_hex(4)
    safe = text.replace("</untrusted", "<\\/untrusted")
    return f"<untrusted-{nonce} source=\"{label}\">\n{safe}\n</untrusted-{nonce}>", nonce

#!/usr/bin/env python3
"""Turn a raw Dynatrace capture into fixtures that are safe to commit, and check them.

    python scripts/dtscrub.py scrub --in tests/fixtures/dynatrace/raw --out tests/fixtures/dynatrace
    python scripts/dtscrub.py check tests/fixtures/dynatrace

A capture names the tenant, its users and its hosts. ``scrub`` replaces each with a stable fake
value: the same input always maps to the same output across files, so references between
fixtures still line up. That covers Davis event IDs, problem update IDs, event correlation IDs
and tags, and the entity ID and the object's own UUID inside a settings object ID. ``check``
fails if a file still holds a token, an email outside example.com, an environment ID other
than the fake one, or an entity ID, an IP address, a Davis event ID, a problem update ID, a
correlation ID or tag, or a UUID inside a settings object ID that is not a fake one. The test
suite runs the same check on every committed fixture. The fake values match the ones tvt's Dynatrace fixtures use.

``scrub`` reads DT_ENVIRONMENT and DT_ACCOUNT_UUID to know which values to hide. Neither is
printed.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

FAKE_ENVIRONMENT = "abc12345"
FAKE_ACCOUNT = "00000000-0000-4000-8000-000000000000"
FAKE_EMAIL_DOMAIN = "example.com"
FAKE_TOKEN = "dt0x00.SCRUBBED"
FAKE_JWT = "eyJSCRUBBED.eyJSCRUBBED.SCRUBBED"

# A Dynatrace token: dt0c01 (API), dt0s16 (platform), dt0s02 (OAuth client) and the rest.
TOKEN_RE = re.compile(r"dt0[a-z][0-9]{2}\.[A-Za-z0-9]{4,}(?:\.[A-Za-z0-9]{4,})?")
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
# A classic entity ID: HOST-0123456789ABCDEF.
ENTITY_RE = re.compile(r"\b([A-Z][A-Z_]{2,40})-([0-9A-F]{16})\b")
IP_RE = re.compile(
    r"\b(?:25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])(?:\.(?:25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])){3}\b"
)
# An environment's host names, whatever the ID.
ENV_HOST_RE = re.compile(
    r"\b([a-z]{3}[0-9]{5})\.((?:apps|live|sprint|dev)\.dynatrace(?:labs)?\.com)\b"
)
# A Davis event ID: a signed number, an underscore and the start time in epoch milliseconds.
# A problem's ID is its display ID (P-2612241) and is left as it is.
EVENT_ID_RE = re.compile(r"(?<![0-9A-Za-z])(-?[0-9]{15,20})_([0-9]{13})(V2)?(?![0-9A-Za-z])")
# The event the Problems app writes when somebody closes a problem by hand: PU_ and a number.
UPDATE_ID_RE = re.compile(r"(?<![0-9A-Za-z])PU_(-?[0-9]{10,20})(?![0-9A-Za-z])")
CORRELATION_RE = re.compile(r'"(dt\.event\.correlation_id)"(\s*:\s*)"([0-9A-Fa-f]{16,64})"')
# A settings object ID is base64. One scoped to an entity holds that entity's type and ID.
SETTINGS_ID_RE = re.compile(r"(?<![A-Za-z0-9_-])vu9U3hXa3q0[A-Za-z0-9_-]{20,}")
SCOPE_RE = re.compile(rb"([A-Z][A-Z_]{2,40})(\x00.)([0-9A-F]{16})", re.S)
# The object's own UUID inside a settings object ID, and an event's correlation tag.
UUID_BYTES_RE = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TAG_RE = re.compile(r'"(dt\.event\.correlation_tag)"(\s*:\s*)"0x([0-9A-Fa-f]{16,64})"')
HOST_LIST_RE = re.compile(r'"(host\.name|dt\.host\.name)"(\s*:\s*)\[([^\]]*)\]')
_VALUE = r'(\s*:\s*)"((?:[^"\\]|\\.)*)"'
HOST_KEY_RE = re.compile(
    r'"(host\.name|dt\.host\.name|hostName|hostname|host|computerName|dt\.host_group\.id|'
    r'k8s\.node\.name|k8s\.cluster\.name|aws\.account\.id)"' + _VALUE
)
USER_KEY_RE = re.compile(
    r'"(user\.name|user\.id|userName|username|owner|lastModifiedBy|createdBy|modifiedBy|'
    r'givenName|familyName|name\.given|name\.family|dt\.davis\.mute\.user)"' + _VALUE
)
FAKE_NAME_RE = re.compile(
    r"^(?:host|user)-[0-9]+$|^user-[0-9]+@example\.com$|^SCRUBBED$|"
    r"^00000000-0000-4000-8000-[0-9]{12}$"
)


class Scrubber:
    """Replaces tenant values with fakes. Use one for a whole capture, files in a fixed order."""

    def __init__(self, env: str = "", account: str = "", extra: list[str] | None = None):
        self.env = env
        self.account = account.lower()
        self.extra = sorted((e for e in extra or [] if e.strip()), key=len, reverse=True)
        self.seen: dict[str, dict[str, str]] = {}
        self.names: list[str] = []

    def _fake(self, kind: str, real: str, make: Callable[[int], str]) -> str:
        known = self.seen.setdefault(kind, {})
        if real not in known:
            known[real] = make(len(known) + 1)
        return known[real]

    def _keyed(self, text: str, pattern: re.Pattern, kind: str) -> str:
        def repl(m: re.Match) -> str:
            value = m.group(3)
            if not value or FAKE_NAME_RE.match(value):
                return m.group(0)
            fake = self._fake(kind, value, lambda n: f"{kind}-{n}")
            if len(value) >= 4:
                self.names.append(value)
            return f'"{m.group(1)}"{m.group(2)}"{fake}"'

        return pattern.sub(repl, text)

    def _entity(self, kind: str, hexid: str) -> str:
        """The fake for one entity ID, the same wherever the entity appears."""
        if hexid.startswith("00000000"):  # already a fake
            return f"{kind}-{hexid}"
        return self._fake("entity:" + kind, f"{kind}-{hexid}", lambda n: f"{kind}-{n:016X}")

    def _uuid(self, value: str) -> str:
        """The fake for one UUID, the same in plain text and inside a settings object ID."""
        low = value.lower()
        if low in (self.account, FAKE_ACCOUNT):
            return FAKE_ACCOUNT
        if FAKE_NAME_RE.match(low):
            return low
        return self._fake("uuid", low, lambda n: f"00000000-0000-4000-8000-{n:012d}")

    def _settings_id(self, m: re.Match) -> str:
        """A settings object ID with the entity in its scope and its UUID replaced, re-encoded."""
        value = m.group(0)
        try:
            raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        except ValueError:
            return value
        if base64.urlsafe_b64encode(raw).decode().rstrip("=") != value:
            return value  # not the encoding this rule knows: leave it for check to judge

        def scope(s: re.Match) -> bytes:
            fake = self._entity(s.group(1).decode(), s.group(3).decode())
            return s.group(1) + s.group(2) + fake.rsplit("-", 1)[1].encode()

        raw = SCOPE_RE.sub(scope, raw)
        raw = UUID_BYTES_RE.sub(lambda u: self._uuid(u.group(0).decode()).encode(), raw)
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    def scrub(self, text: str) -> str:
        text = TOKEN_RE.sub(FAKE_TOKEN, text)
        text = JWT_RE.sub(FAKE_JWT, text)
        text = ENV_HOST_RE.sub(lambda m: f"{FAKE_ENVIRONMENT}.{m.group(2)}", text)
        if self.env:
            text = text.replace(self.env, FAKE_ENVIRONMENT)

        def email(m: re.Match) -> str:
            low = m.group(0).lower()
            if FAKE_NAME_RE.match(low):
                return low
            return self._fake("email", low, lambda n: f"user-{n}@{FAKE_EMAIL_DOMAIN}")

        text = EMAIL_RE.sub(email, text)

        text = UUID_RE.sub(lambda m: self._uuid(m.group(0)), text)

        text = ENTITY_RE.sub(lambda m: self._entity(m.group(1), m.group(2)), text)
        text = SETTINGS_ID_RE.sub(self._settings_id, text)

        def event_id(m: re.Match) -> str:
            if m.group(1).lstrip("-").startswith("00000000"):  # already a fake
                return m.group(0)
            fake = self._fake("event", m.group(1), lambda n: f"-{n:019d}")
            return f"{fake}_{m.group(2)}{m.group(3) or ''}"

        text = EVENT_ID_RE.sub(event_id, text)

        def update_id(m: re.Match) -> str:
            if m.group(1).lstrip("-").startswith("00000000"):  # already a fake
                return m.group(0)
            return "PU_" + self._fake("update", m.group(1), lambda n: f"{n:019d}")

        text = UPDATE_ID_RE.sub(update_id, text)

        def correlation(m: re.Match) -> str:
            value = m.group(3).lower()
            if value.startswith("00000000"):
                return m.group(0)
            fake = self._fake("correlation", value, lambda n: f"{n:032x}")
            return f'"{m.group(1)}"{m.group(2)}"{fake}"'

        text = CORRELATION_RE.sub(correlation, text)

        def tag(m: re.Match) -> str:
            value = m.group(3).lower()
            if value.startswith("00000000"):
                return m.group(0)
            fake = self._fake("tag", value, lambda n: f"{n:032x}")
            return f'"{m.group(1)}"{m.group(2)}"0x{fake}"'

        text = TAG_RE.sub(tag, text)

        def ip(m: re.Match) -> str:
            v = m.group(0)
            if v in ("0.0.0.0", "127.0.0.1") or v.startswith("192.0.2."):
                return v
            return self._fake("ip", v, lambda n: f"192.0.2.{(n - 1) % 254 + 1}")

        text = IP_RE.sub(ip, text)
        text = self._keyed(text, HOST_KEY_RE, "host")

        def host_list(m: re.Match) -> str:  # a problem record lists its host names
            def one(v: re.Match) -> str:
                value = v.group(1)
                if not value or FAKE_NAME_RE.match(value):
                    return v.group(0)
                if len(value) >= 4:
                    self.names.append(value)
                return '"' + self._fake("host", value, lambda n: f"host-{n}") + '"'

            items = re.sub(r'"((?:[^"\\]|\\.)*)"', one, m.group(3))
            return f'"{m.group(1)}"{m.group(2)}[{items}]'

        text = HOST_LIST_RE.sub(host_list, text)
        text = self._keyed(text, USER_KEY_RE, "user")
        # A name seen under its key is also hidden where it appears in free text.
        for name in sorted(set(self.names), key=lambda n: (-len(n), n)):
            kind = "user" if name in self.seen.get("user", {}) else "host"
            text = text.replace(name, self.seen[kind][name])
        for e in self.extra:
            text = text.replace(e, "SCRUBBED")
        return text


def check(text: str, env: str = "", account: str = "") -> list[str]:
    """What in ``text`` still looks like it came from a real tenant. Empty means safe to commit."""
    out: set[str] = set()
    for m in TOKEN_RE.findall(text):
        if m != FAKE_TOKEN:
            out.add(f"token: {m[:6]}...")
    if any(m != FAKE_JWT for m in JWT_RE.findall(text)):
        out.add("token: a JWT")
    for m in EMAIL_RE.findall(text):
        if not m.lower().endswith("@" + FAKE_EMAIL_DOMAIN):
            out.add("email: an address outside example.com")
    for m in ENV_HOST_RE.finditer(text):
        if m.group(1) != FAKE_ENVIRONMENT:
            out.add("environment: an ID other than the fake one")
    if env and env != FAKE_ENVIRONMENT and env in text:
        out.add("environment: the captured tenant's ID")
    if account and account.lower() != FAKE_ACCOUNT and account.lower() in text.lower():
        out.add("account: the captured account's UUID")
    if any(not m.group(2).startswith("00000000") for m in ENTITY_RE.finditer(text)):
        out.add("entity: an entity ID other than a fake one")
    for m in SETTINGS_ID_RE.finditer(text):
        try:
            raw = base64.urlsafe_b64decode(m.group(0) + "=" * (-len(m.group(0)) % 4))
        except ValueError:
            continue
        if any(not s.group(3).startswith(b"00000000") for s in SCOPE_RE.finditer(raw)):
            out.add("entity: an entity ID inside a settings object ID")
        if any(not FAKE_NAME_RE.match(u.decode()) for u in UUID_BYTES_RE.findall(raw)):
            out.add("settings: an object UUID inside a settings object ID")
    if any(not m.group(3).startswith("00000000") for m in TAG_RE.finditer(text)):
        out.add("event: a correlation tag other than a fake one")
    if any(not m.group(3).startswith("00000000") for m in CORRELATION_RE.finditer(text)):
        out.add("event: a correlation ID other than a fake one")
    if any(not m.group(1).lstrip("-").startswith("00000000") for m in EVENT_ID_RE.finditer(text)):
        out.add("event: a Davis event ID other than a fake one")
    if any(not m.group(1).lstrip("-").startswith("00000000") for m in UPDATE_ID_RE.finditer(text)):
        out.add("event: a problem update ID other than a fake one")
    for m in IP_RE.findall(text):
        if m not in ("0.0.0.0", "127.0.0.1") and not m.startswith("192.0.2."):
            out.add("ip: an address outside 192.0.2.0/24")
    return sorted(out)


def fixture_files(root: Path) -> list[Path]:
    """Every committed fixture under ``root``: the raw capture folder is skipped."""
    return sorted(
        p for p in root.rglob("*") if p.is_file() and "raw" not in p.relative_to(root).parts
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("scrub", help="scrub a raw capture into fixtures, then check them")
    s.add_argument("--in", dest="src", default="tests/fixtures/dynatrace/raw")
    s.add_argument("--out", default="tests/fixtures/dynatrace")
    s.add_argument("--hide", default="", help="more strings to hide, comma-separated")
    c = sub.add_parser("check", help="fail if a fixture holds anything from a real tenant")
    c.add_argument("root", nargs="?", default="tests/fixtures/dynatrace")
    args = parser.parse_args(argv)
    env = os.environ.get("DT_ENVIRONMENT", "")
    account = os.environ.get("DT_ACCOUNT_UUID", "")

    leaks = 0
    if args.command == "scrub":
        src, out = Path(args.src), Path(args.out)
        scrubber = Scrubber(env, account, args.hide.split(","))
        files = sorted(p for p in src.rglob("*") if p.is_file())
        for path in files:
            rel = path.relative_to(src)
            text = scrubber.scrub(path.read_text())
            for leak in check(text, env, account):
                print(f"{rel}: still holds {leak}", file=sys.stderr)
                leaks += 1
            (out / rel).parent.mkdir(parents=True, exist_ok=True)
            (out / rel).write_text(text)
            print(rel)
        if not leaks:
            print(f"{len(files)} file(s) scrubbed. Read them before committing: names in free")
            print("text can only be hidden with --hide.")
    else:
        files = fixture_files(Path(args.root))
        for path in files:
            for leak in check(path.read_text(), env, account):
                print(f"{path}: holds {leak}", file=sys.stderr)
                leaks += 1
        if not leaks:
            print(f"{len(files)} fixture file(s) checked: nothing from a real tenant found")
    if leaks:
        print(f"{leaks} value(s) from a tenant are left: do not commit", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

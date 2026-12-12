"""Session persistence, login preferences, and interactive authentication."""

import codecs
import getpass
import json
import logging
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

try:
    import termios
except ImportError:  # pragma: no cover - non-POSIX platforms
    termios = None

from personalcapital.personalcapital import (
    LoginFailedException,
    PersonalCapital,
    RequireTwoFactorException,
    TwoFactorVerificationModeEnum,
)

logger = logging.getLogger(__name__)

AUTH_DIR = Path.home() / ".config" / "personal-capital-connector"
SESSION_FILE = AUTH_DIR / "session.json"
PREFS_FILE = AUTH_DIR / "prefs.json"

# Delivery methods Empower can send a 2FA code through, in prompt order.
TWO_FACTOR_MODES = ("sms", "email")

# Typed at any prompt to forget the saved answer behind it.
FORGET = "-"

# Shown when Empower refuses the login with no reason. The personalcapital
# library raises a bare LoginFailedException when the identifyUser step gets a
# non-200 reply, which happens before the password is sent. In practice that
# reply is a Cloudflare 403, not a wrong password.
LOGIN_BLOCKED_MESSAGE = (
    "Empower refused the login before checking your password. "
    "This is most likely Empower's Cloudflare firewall blocking scripted logins "
    "(HTTP 403), not a wrong password. Sign in at empower.com in a browser and "
    "run: personal-capital-connector auth --paste"
)

# Cookies Cloudflare sets for its own bot checks. A pasted browser session
# never carries these over: the connector uses only Empower's session cookies.
CLOUDFLARE_COOKIE_PREFIXES = ("cf_", "__cf", "_cf")


def _write_private(path: Path, payload: str) -> None:
    """Write payload to path, readable only by the owner."""
    AUTH_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Create the file already restricted rather than widening then narrowing it:
    # write_text() would leave live session cookies world-readable until the
    # chmod landed. O_CREAT's mode is ignored when the file already exists, so
    # the chmod still has to run for the overwrite case.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(payload)
    path.chmod(0o600)


def load_session() -> Optional[tuple[dict, str]]:
    """Load saved session from disk. Returns (cookies, csrf) or None."""
    if not SESSION_FILE.exists():
        return None
    try:
        data = json.loads(SESSION_FILE.read_text())
        return data["session"], data["csrf"]
    except Exception as e:
        logger.warning("Failed to load session: %s", e)
        return None


def save_session(session: dict, csrf: str) -> None:
    """Persist session cookies and CSRF token to disk (mode 600)."""
    _write_private(SESSION_FILE, json.dumps({"session": session, "csrf": csrf}, indent=2))


def clear_session() -> None:
    """Remove the saved session file."""
    if SESSION_FILE.exists():
        SESSION_FILE.unlink()


# ---------------------------------------------------------------------------
# Login preferences
# ---------------------------------------------------------------------------

def load_prefs() -> dict:
    """Load saved login preferences. Unknown or invalid fields are dropped."""
    if not PREFS_FILE.exists():
        return {}
    try:
        data = json.loads(PREFS_FILE.read_text())
    except Exception as e:
        logger.warning("Failed to load preferences: %s", e)
        return {}
    if not isinstance(data, dict):
        return {}

    prefs = {}
    email = data.get("email")
    if isinstance(email, str) and email.strip():
        prefs["email"] = email.strip()
    mode = data.get("two_factor_mode")
    if isinstance(mode, str) and mode.strip().lower() in TWO_FACTOR_MODES:
        prefs["two_factor_mode"] = mode.strip().lower()
    return prefs


def save_prefs(prefs: dict) -> None:
    """Persist login preferences (mode 600). An empty dict removes the file."""
    if not prefs:
        clear_prefs()
        return
    _write_private(PREFS_FILE, json.dumps(prefs, indent=2))


def update_prefs(**changes) -> dict:
    """Merge changes into the saved preferences. A None value forgets a field."""
    prefs = load_prefs()
    for field, value in changes.items():
        if value is None:
            prefs.pop(field, None)
        else:
            prefs[field] = value
    save_prefs(prefs)
    return prefs


def clear_prefs() -> None:
    """Remove the saved preferences file. Leaves the session alone."""
    if PREFS_FILE.exists():
        PREFS_FILE.unlink()


def format_prefs(prefs: dict) -> str:
    """Render preferences for the `prefs` command, with how to change them."""
    if not prefs:
        return (
            "No saved login preferences.\n"
            "They are saved when you run: personal-capital-connector auth"
        )
    lines = [
        f"Saved login preferences ({PREFS_FILE}):",
        f"  email      {prefs.get('email', '—')}",
        f"  2FA code   {prefs.get('two_factor_mode', '—')}",
        "",
        "Change:  personal-capital-connector prefs --email you@example.com --2fa sms",
        "Forget:  personal-capital-connector prefs --clear",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

def prompt_with_default(label: str, saved: Optional[str]) -> tuple[str, bool]:
    """
    Ask for a value, offering `saved` as the default.

    Enter keeps the default. Typing FORGET drops it and asks again, and the
    answer given after that is used but not saved. Returns (value, remember).
    """
    remember = True
    while True:
        answer = input(f"{label}{f' [{saved}]' if saved else ''}: ").strip()
        if answer == FORGET:
            if saved:
                print(f"  Forgot the saved {label.lower()}.")
            saved = None
            remember = False
            continue
        if not answer:
            if saved:
                return saved, remember
            print(f"  {label} is required.")
            continue
        return answer, remember


def prompt_two_factor_mode(saved: Optional[str]) -> tuple[str, bool]:
    """Ask how to receive the 2FA code. Returns (mode, remember)."""
    print("\n2FA required. How do you want to receive the code?")
    print("  1) SMS")
    print("  2) Email")
    numbers = {"sms": "1", "email": "2"}
    remember = True
    while True:
        default = numbers.get(saved, "1")
        hint = f"[{default}, saved]" if saved else f"[{default}]"
        answer = input(f"Choice {hint}: ").strip().lower() or default
        if answer == FORGET:
            if saved:
                print("  Forgot the saved 2FA choice.")
            saved = None
            remember = False
            continue
        if answer in ("1", "sms"):
            return "sms", remember
        if answer in ("2", "email"):
            return "email", remember
        print("  Enter 1 or 2.")


def create_authenticated_client() -> Optional[PersonalCapital]:
    """
    Load the saved session and return a validated PersonalCapital client.
    Returns None if no session exists or the session has expired.
    """
    saved = load_session()
    if not saved:
        return None

    session, csrf = saved
    pc = PersonalCapital()
    pc.set_session(session)
    pc.set_csrf(csrf)

    try:
        response = pc.fetch("/newaccount/getAccounts")
        data = response.json()
        if data.get("spHeader", {}).get("success"):
            return pc
        auth_level = data.get("spHeader", {}).get("authLevel", "")
        logger.warning("Session invalid. authLevel=%s", auth_level)
        return None
    except Exception as e:
        logger.warning("Session validation failed: %s", e)
        return None


def interactive_auth(
    email: str = "",
    two_factor_mode: str = "",
    remember: bool = True,
    accept_defaults: bool = False,
) -> PersonalCapital:
    """
    Run the interactive authentication flow including 2FA.

    Prompts for whatever is not passed in, defaulting to the saved preferences.
    Saves the session, and the answers used, on success. With remember=False the
    saved preferences are neither read nor written. With accept_defaults=True
    every saved answer is taken without asking; anything with no saved answer is
    still prompted for, and the password and 2FA code always are.
    """
    prefs = load_prefs() if remember else {}
    if prefs and not accept_defaults:
        print(f"Using saved preferences from {PREFS_FILE}.")
        print(f"Press Enter to accept a default, or type '{FORGET}' to forget it.\n")
    if accept_defaults and not prefs:
        print("Nothing saved to accept yet — asking for everything this time.\n")

    remember_email = remember
    if not email:
        saved_email = prefs.get("email")
        if accept_defaults and saved_email:
            email = saved_email
            print(f"Empower email: {email} (saved)")
        else:
            email, remember_email = prompt_with_default("Empower email", saved_email)
    password = getpass.getpass("Empower password: ")

    if not email or not password:
        raise ValueError("Email and password are required.")

    pc = PersonalCapital()
    # Stays None when 2FA never happens, so an unused preference is left alone.
    used_mode = None
    remember_mode = remember

    try:
        pc.login(email, password)
        print("✓ Logged in (no 2FA required)")
    except LoginFailedException as e:
        if str(e).strip():
            raise RuntimeError(f"Empower rejected the login: {e}") from e
        raise RuntimeError(LOGIN_BLOCKED_MESSAGE) from e
    except RequireTwoFactorException:
        saved_mode = prefs.get("two_factor_mode")
        if two_factor_mode:
            used_mode = two_factor_mode
        elif accept_defaults and saved_mode:
            used_mode = saved_mode
            print(f"\n2FA required. Using your saved choice: {used_mode}.")
        else:
            used_mode, remember_mode = prompt_two_factor_mode(saved_mode)

        if used_mode == "email":
            mode = TwoFactorVerificationModeEnum.EMAIL
            label = "email"
        else:
            mode = TwoFactorVerificationModeEnum.SMS
            label = "SMS"

        print(f"Sending 2FA code via {label}...")
        pc.two_factor_challenge(mode)

        code = input("Enter the 2FA code: ").strip()
        if not code:
            raise ValueError("2FA code is required.")

        pc.two_factor_authenticate(mode, code)
        resp = pc.authenticate_password(password)
        data = resp.json()
        if not data.get("spHeader", {}).get("success"):
            err = data.get("spHeader", {}).get("errors") or data.get("spHeader", {}).get("SP_HEADER_KEY")
            raise RuntimeError(f"authenticate_password failed: {err}")
        print("✓ 2FA complete")

    save_session(pc.get_session(), pc.get_csrf())
    print(f"✓ Session saved to {SESSION_FILE}")

    # Validate the saved session is actually usable
    validated = create_authenticated_client()
    if validated is None:
        clear_session()
        raise RuntimeError("Session was saved but validation failed — please try again.")
    print("✓ Session validated successfully")

    if remember:
        changes = {"email": email if remember_email else None}
        if used_mode is not None:
            changes["two_factor_mode"] = used_mode if remember_mode else None
        if update_prefs(**changes):
            print(f"✓ Preferences saved to {PREFS_FILE}")
        else:
            print("✓ No preferences kept.")
    return pc


# ---------------------------------------------------------------------------
# Browser session import
# ---------------------------------------------------------------------------

def parse_cookie_header(header: str) -> dict:
    """
    Turn a pasted Cookie request header into a cookie dict.

    Accepts the value with or without a leading "Cookie:". Drops Cloudflare's
    own cookies, so only Empower's session cookies are saved.
    """
    text = header.strip()
    if text.lower().startswith("cookie:"):
        text = text[len("cookie:"):]
    cookies = {}
    for part in text.split(";"):
        name, sep, value = part.strip().partition("=")
        name = name.strip()
        if not sep or not name:
            continue
        if name.lower().startswith(CLOUDFLARE_COOKIE_PREFIXES):
            continue
        cookies[name] = value.strip()
    return cookies


def parse_csrf(value: str) -> str:
    """Accept a pasted CSRF token, with or without a leading "csrf=" or "csrf:"."""
    text = value.strip().strip("'\"")
    for prefix in ("csrf=", "csrf:"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):].strip().strip("'\"")
    return text


_BRACKETED_PASTE_MARKERS = ("\x1b[200~", "\x1b[201~")
_CURL_DATA_FLAGS = (
    "-d",
    "--data",
    "--data-raw",
    "--data-binary",
    "--data-ascii",
    "--data-urlencode",
)
_CURL_COOKIE_FLAGS = ("-b", "--cookie")
_CURL_HEADER_FLAGS = ("-H", "--header")
_CURL_SKIP_VALUE_FLAGS = ("-e", "--referer")
_ANSI_C_SIMPLE_ESCAPES = {
    "'": "'",
    '"': '"',
    "\\": "\\",
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}


def is_curl_command(text: str) -> bool:
    """Return True if text looks like a pasted cURL command."""
    stripped = text.lstrip()
    for marker in _BRACKETED_PASTE_MARKERS:
        stripped = stripped.replace(marker, "")
    return bool(re.match(r"(?i)^curl(?:\.exe)?(?:\s|$)", stripped.lstrip()))


def _decode_ansi_c_string(text: str, start: int) -> tuple[str, int]:
    """Decode a bash $'...' string starting just after $'. Returns (decoded, next_index)."""
    out: list[str] = []
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "'":
            return "".join(out), i + 1
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt in _ANSI_C_SIMPLE_ESCAPES:
                out.append(_ANSI_C_SIMPLE_ESCAPES[nxt])
                i += 2
                continue
            if nxt == "x" and i + 3 < n and all(c in "0123456789abcdefABCDEF" for c in text[i + 2:i + 4]):
                out.append(chr(int(text[i + 2:i + 4], 16)))
                i += 4
                continue
            if nxt == "u" and i + 5 < n and all(c in "0123456789abcdefABCDEF" for c in text[i + 2:i + 6]):
                out.append(chr(int(text[i + 2:i + 6], 16)))
                i += 6
                continue
            if nxt == "U" and i + 9 < n and all(c in "0123456789abcdefABCDEF" for c in text[i + 2:i + 10]):
                out.append(chr(int(text[i + 2:i + 10], 16)))
                i += 10
                continue
            out.append("\\")
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    raise ValueError("Unterminated $'...' string in cURL command.")


def _normalize_posix_curl(text: str) -> str:
    """Convert POSIX line continuations and bash $'...' quoting for shlex.split."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_single = False
    in_double = False
    while i < n:
        ch = text[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
        elif in_double:
            if ch == "\\" and i + 1 < n:
                if text[i + 1] == "\n":
                    i += 2
                    continue
                if text[i + 1:i + 3] == "\r\n":
                    i += 3
                    continue
                out.append(ch)
                out.append(text[i + 1])
                i += 2
                continue
            out.append(ch)
            if ch == '"':
                in_double = False
            i += 1
        else:
            if ch == "\\" and i + 1 < n:
                if text[i + 1] == "\n":
                    i += 2
                    continue
                if text[i + 1:i + 3] == "\r\n":
                    i += 3
                    continue
                out.append(ch)
                out.append(text[i + 1])
                i += 2
                continue
            if ch == "$" and i + 1 < n and text[i + 1] == "'":
                decoded, i = _decode_ansi_c_string(text, i + 2)
                out.append("'" + decoded.replace("'", "'\"'\"'") + "'")
                continue
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            out.append(ch)
            i += 1
    return "".join(out)


def _tokenize_curl(text: str) -> list[str]:
    """Split a POSIX or Windows cmd 'Copy as cURL' command into argv tokens."""
    cleaned = text
    for marker in _BRACKETED_PASTE_MARKERS:
        cleaned = cleaned.replace(marker, "")
    cleaned = cleaned.strip()

    # Windows DevTools "Copy as cURL (cmd)" uses ^ for line continuations and escapes.
    if re.search(r"\^[ \t]*\r?\n", cleaned) or re.match(r'(?i)^curl(?:\.exe)?\s+\^"', cleaned):
        cleaned = re.sub(r"\^[ \t]*\r?\n", " ", cleaned)
        cleaned = re.sub(r"\^(.)", r"\1", cleaned)
    else:
        cleaned = _normalize_posix_curl(cleaned)

    try:
        return shlex.split(cleaned, posix=True)
    except ValueError as e:
        raise ValueError(f"Could not parse cURL command: {e}") from e


def _match_flag_value(
    tokens: list[str], index: int, flags: tuple[str, ...]
) -> tuple[Optional[str], int]:
    """Match a curl option and return (value, next_index), or (None, index) if unmatched."""
    tok = tokens[index]
    for flag in flags:
        if tok == flag:
            if index + 1 >= len(tokens):
                return "", index + 1
            return tokens[index + 1], index + 2
        if flag.startswith("--") and tok.startswith(flag + "="):
            return tok[len(flag) + 1:], index + 1
        if len(flag) == 2 and flag.startswith("-") and tok.startswith(flag) and len(tok) > 2:
            return tok[2:], index + 1
    return None, index


def _extract_csrf_from_data(data_parts: list[str]) -> str:
    """Pull the csrf field from form-encoded or JSON cURL data payloads."""
    form_parts: list[str] = []
    for part in data_parts:
        stripped = part.strip()
        if stripped.startswith("{"):
            try:
                body = json.loads(stripped)
            except Exception:
                body = None
            if isinstance(body, dict):
                val = body.get("csrf")
                if isinstance(val, str) and val.strip():
                    return parse_csrf(val)
            continue
        form_parts.append(part)

    if form_parts:
        parsed = parse_qs("&".join(form_parts), keep_blank_values=False)
        for key in ("csrf", "CSRF"):
            values = parsed.get(key)
            if values and values[-1].strip():
                return parse_csrf(values[-1])
    return ""


def parse_curl_command(text: str) -> tuple[dict, str]:
    """
    Extract Empower session cookies and CSRF token from a browser "Copy as cURL" command.

    Supports POSIX (Chrome, Firefox, Safari) and Windows cmd cURL formats.
    Drops Cloudflare cookies via parse_cookie_header.
    """
    tokens = _tokenize_curl(text)
    if not tokens or tokens[0].lower() not in ("curl", "curl.exe"):
        raise ValueError("Input does not look like a cURL command.")

    cookies: dict[str, str] = {}
    data_parts: list[str] = []
    urls: list[str] = []

    i = 1
    while i < len(tokens):
        header_val, next_i = _match_flag_value(tokens, i, _CURL_HEADER_FLAGS)
        if header_val is not None:
            name, sep, value = header_val.partition(":")
            if sep and name.strip().lower() == "cookie":
                cookies.update(parse_cookie_header(value))
            i = next_i
            continue

        cookie_val, next_i = _match_flag_value(tokens, i, _CURL_COOKIE_FLAGS)
        if cookie_val is not None:
            cookies.update(parse_cookie_header(cookie_val))
            i = next_i
            continue

        data_val, next_i = _match_flag_value(tokens, i, _CURL_DATA_FLAGS)
        if data_val is not None:
            data_parts.append(data_val)
            i = next_i
            continue

        url_val, next_i = _match_flag_value(tokens, i, ("--url",))
        if url_val is not None:
            urls.append(url_val)
            i = next_i
            continue

        skip_val, next_i = _match_flag_value(tokens, i, _CURL_SKIP_VALUE_FLAGS)
        if skip_val is not None:
            i = next_i
            continue

        tok = tokens[i]
        if tok.startswith(("http://", "https://")):
            urls.append(tok)
        i += 1

    if not cookies:
        raise ValueError(
            "No Empower cookies found in the cURL command. "
            "Copy a /api/ request (for example getAccounts2) made while signed in."
        )

    csrf = _extract_csrf_from_data(data_parts)
    if not csrf:
        for url in urls:
            query = parse_qs(urlparse(url).query, keep_blank_values=False)
            values = query.get("csrf")
            if values and values[-1].strip():
                csrf = parse_csrf(values[-1])
                break

    if not csrf:
        raise ValueError(
            "No csrf token found in the cURL command. "
            "Copy a POST /api/ request (for example getAccounts2 or getAccounts) that includes form data."
        )

    return cookies, csrf


def _read_hidden_block() -> str:
    """
    Read pasted input without echoing it to the terminal.

    When stdin is piped, reads all of stdin. When stdin is a TTY, reads with
    echo disabled and canonical mode off (so long Cookie headers are not
    truncated at the OS line-buffer limit) until a blank line or Ctrl-D.
    """
    if not sys.stdin.isatty():
        return sys.stdin.read()

    if termios is None:  # pragma: no cover - non-POSIX fallback
        lines: list[str] = []
        while True:
            line = sys.stdin.readline()
            if not line or not line.strip():
                break
            lines.append(line)
        return "".join(lines)

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    new_settings = termios.tcgetattr(fd)
    # Disable ICRNL (so pasted \r\n is not doubled into \n\n by the kernel),
    # ECHO (keep secrets off screen), and ICANON (avoid 1024/4096-byte kernel
    # line truncation on long Cookie headers). Keep ISIG so Ctrl-C works.
    new_settings[0] &= ~termios.ICRNL
    new_settings[3] &= ~(termios.ECHO | termios.ICANON)
    new_settings[6][termios.VMIN] = 1
    new_settings[6][termios.VTIME] = 0

    buf: list[str] = []
    prev_cr = False
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    termios.tcsetattr(fd, termios.TCSADRAIN, new_settings)
    try:
        while True:
            raw = os.read(fd, 4096)
            if not raw:
                text = decoder.decode(b"", final=True)
            else:
                text = decoder.decode(raw, final=False)
            done = False
            for ch in text:
                if ch == "\x04":  # Ctrl-D
                    done = True
                    break
                if ch == "\n" and prev_cr:
                    prev_cr = False
                    continue
                prev_cr = ch == "\r"
                if ch in ("\r", "\n"):
                    if not buf or buf[-1] == "\n":
                        done = True
                        break
                    buf.append("\n")
                elif ch in ("\x7f", "\x08"):
                    if buf and buf[-1] != "\n":
                        buf.pop()
                else:
                    buf.append(ch)
            if done or not raw:
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
    print()
    return "".join(buf)


def paste_auth() -> None:
    """
    Save a session copied from a browser where you signed in to Empower.

    Accepts a "Copy as cURL" command (pasted interactively or piped on stdin)
    so cookies and CSRF token are imported in one step. Also accepts a raw
    Cookie header followed by a CSRF prompt. Validates the session before
    keeping it.
    """
    interactive = sys.stdin.isatty()
    if interactive:
        print("Sign in at empower.com in a browser and complete 2FA.")
        print("Open developer tools → Network, right-click any /api/ request (for")
        print('example getAccounts2), and choose "Copy as cURL".')
        print("Paste it below, then press Enter on a blank line (or Ctrl-D).")
        print("Tip: you can also pipe it: pbpaste | personal-capital-connector auth --paste")
        print("Input is hidden.\n")

    raw = _read_hidden_block()
    if not raw.strip():
        raise ValueError("Nothing was pasted.")

    if is_curl_command(raw):
        cookies, csrf = parse_curl_command(raw)
    else:
        lines = [line for line in raw.splitlines() if line.strip()]
        cookies = parse_cookie_header(lines[0])
        if not cookies:
            raise ValueError("No Empower cookies found in what was pasted.")
        if len(lines) >= 2:
            csrf = parse_csrf(lines[1])
        elif interactive:
            csrf = parse_csrf(getpass.getpass("csrf: "))
        else:
            csrf = ""
        if not csrf:
            raise ValueError("CSRF token is required.")

    save_session(cookies, csrf)
    if create_authenticated_client() is None:
        clear_session()
        raise RuntimeError(
            "Empower did not accept the pasted session. Check that you copied a "
            "recent /api/ request while signed in."
        )
    print(f"✓ Session saved to {SESSION_FILE}")
    print("✓ Session validated successfully")

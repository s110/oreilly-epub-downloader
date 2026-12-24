"""Cookie-based authentication."""

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Session:
    """Authenticated session."""

    cookies: dict[str, str]

    def get_cookie_header(self) -> str:
        """Format cookies for HTTP header."""
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items())


def load_cookies(cookie_file: Path) -> Session:
    """Load session from a JSON cookie file."""
    try:
        data = json.loads(cookie_file.read_text(encoding="utf-8-sig"))
    except ValueError:
        # The usual slip is copying the quotes the browser console adds.
        raise ValueError(
            f"{cookie_file} is not valid JSON. It has to start with {{ and end with }}, "
            "without the quotes the browser console puts around it."
        ) from None

    if isinstance(data, dict):
        cookies = data
    elif isinstance(data, list):
        cookies = {c["name"]: c["value"] for c in data if "name" in c}
    else:
        raise ValueError("Invalid cookie file format")

    # A line break comes along when a value is pasted. httpx would refuse the
    # header with an error that shows every cookie.
    cookies = {name: str(value).strip() for name, value in cookies.items() if value is not None}
    for name, value in cookies.items():
        if not f"{name}{value}".isprintable():
            raise ValueError(f"The cookie {name!r} has a line break or control character in it")

    if not cookies.get("orm-jwt"):
        raise ValueError("Missing orm-jwt cookie - are you logged into O'Reilly?")

    return Session(cookies=cookies)

"""Build Content-Disposition header values for arbitrary stored filenames.

Starlette encodes header values as Latin-1, so a filename can't be put into
the header verbatim: decomposed accents (macOS uploads send ``ñ`` as ``n`` +
U+0303), CJK and emoji have no Latin-1 form and make the response raise.
Following RFC 6266 / RFC 5987, the header carries a quoted ASCII fallback in
``filename`` and the real name, percent-encoded UTF-8, in ``filename*``.
"""

import re
import unicodedata
from urllib.parse import quote

# Characters that can't appear inside the quoted ASCII fallback: quotes and
# backslashes (quoted-string escapes some clients mishandle), path separators,
# and anything outside printable ASCII.
_UNSAFE_FALLBACK_CHARS = re.compile(r'[^\x20-\x7e]|["\\/]')


def _ascii_fallback(filename: str) -> str:
    # NFKD splits accented letters into base letter + combining mark; dropping
    # the non-ASCII marks turns "españa" into "espana" rather than "espa_a".
    decomposed = unicodedata.normalize("NFKD", filename)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    fallback = _UNSAFE_FALLBACK_CHARS.sub("_", stripped).strip()
    return fallback or "download"


def content_disposition(filename: str | None, disposition: str = "inline") -> str:
    """Return a Latin-1-safe Content-Disposition value for ``filename``."""
    if not filename:
        return disposition

    name = unicodedata.normalize("NFC", filename)
    value = f'{disposition}; filename="{_ascii_fallback(name)}"'
    encoded = quote(name, safe="")
    if encoded != name:
        value += f"; filename*=UTF-8''{encoded}"
    return value

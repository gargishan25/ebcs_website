"""Import Lichess studies.

Uses Lichess's public study export (one PGN with every chapter). Only
public and unlisted studies can be read without the owner's login.
"""
import re
import urllib.error
import urllib.request

STUDY_RE = re.compile(r"lichess\.org/study/([A-Za-z0-9]{8})")
HEADER_RE = re.compile(r'^\[(\w+)\s+"((?:[^"\\]|\\.)*)"\]\s*$', re.M)
START_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


class Busy(Exception):
    """Lichess rate-limited us (HTTP 429)."""


class LoadFailed(Exception):
    """Study missing, private, or Lichess unreachable."""


def study_id(link):
    m = STUDY_RE.search(link or "")
    return m.group(1) if m else None


def fetch_study(sid):
    url = (f"https://lichess.org/api/study/{sid}.pgn"
           "?clocks=false&comments=true&variations=false&orientation=true&source=true")
    req = urllib.request.Request(url, headers={"Accept": "application/x-chess-pgn",
                                               "User-Agent": "EBCS-Coaching (study import)"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise Busy() from exc
        raise LoadFailed() from exc
    except Exception as exc:  # timeouts, DNS, etc.
        raise LoadFailed() from exc


def split_chapters(pgn):
    """Split a multi-game PGN into [{"headers": {...}, "pgn": "..."}]."""
    text = (pgn or "").replace("\r\n", "\n").strip()
    if not text:
        return []
    blocks = re.split(r"\n\s*\n(?=\[Event )", text)
    out = []
    for block in blocks:
        block = block.strip()
        if not block.startswith("["):
            continue
        headers = {k: v.replace('\\"', '"') for k, v in HEADER_RE.findall(block)}
        out.append({"headers": headers, "pgn": block + "\n"})
    return out

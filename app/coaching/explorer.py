"""Lichess data for the opening explorer and the lesson analysis panels.

Every request goes through this server, so the Lichess token never reaches
the browser, and the pages that call this are login-only.

Set LICHESS_TOKEN on Render: a personal access token from lichess.org with no
scopes ticked. The masters and all-players explorers need it. Cloud evaluation
and the endgame tablebase are public and work without it.
"""
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

EXPLORER = "https://explorer.lichess.ovh"
CLOUD = "https://lichess.org/api/cloud-eval"
TABLEBASE = "https://tablebase.lichess.ovh/standard"
OPENINGS = "https://raw.githubusercontent.com/lichess-org/chess-openings/master/{}.tsv"

SPEEDS = {"blitz", "rapid", "classical"}
RATINGS = {"1600", "1800", "2000", "2200", "2500"}
TTL = 24 * 3600          # seconds a cached answer is reused
MAX_ENTRIES = 5000

_cache = {}
_lock = threading.Lock()  # Lichess asks for one request at a time
_openings = None


class Busy(Exception):
    """Lichess rate-limited us (HTTP 429)."""


class Unavailable(Exception):
    """Lichess is unreachable, errored, or no token is set for a login-only database."""


def _get(url, token=None):
    headers = {"Accept": "application/json", "User-Agent": "EBCS-Coaching (analysis)"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise Busy() from exc
        if exc.code == 404:       # cloud eval has no entry for this position
            return None
        raise Unavailable() from exc
    except Exception as exc:      # timeouts, DNS, bad JSON
        raise Unavailable() from exc


def _cached(key, fetch):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < TTL:
        return hit[1]
    with _lock:
        value = fetch()           # errors propagate and are not cached
    if len(_cache) >= MAX_ENTRIES:
        _cache.clear()
    _cache[key] = (now, value)
    return value


def _clean_fen(fen):
    fen = (fen or "").strip()
    if not fen or len(fen) > 120 or not re.fullmatch(r"[A-Za-z0-9/ \-]+", fen):
        raise ValueError("bad fen")
    return fen


def _explorer_rows(data):
    """Trim an explorer response to what the page shows."""
    if not data:
        return {"white": 0, "draws": 0, "black": 0, "moves": [], "topGames": []}
    moves = [{"uci": m.get("uci"), "san": m.get("san"), "white": m.get("white", 0),
              "draws": m.get("draws", 0), "black": m.get("black", 0)}
             for m in data.get("moves", [])]
    top = [{"id": g.get("id"), "winner": g.get("winner"), "year": g.get("year"),
            "white": {"name": (g.get("white") or {}).get("name"), "rating": (g.get("white") or {}).get("rating")},
            "black": {"name": (g.get("black") or {}).get("name"), "rating": (g.get("black") or {}).get("rating")}}
           for g in data.get("topGames", [])]
    return {"white": data.get("white", 0), "draws": data.get("draws", 0), "black": data.get("black", 0),
            "moves": moves, "topGames": top}


def position(kind, fen, speeds="blitz,rapid,classical", ratings="1600,1800,2000,2200,2500"):
    """Return Lichess data for one position. kind: masters | lichess | cloud | tablebase."""
    fen = _clean_fen(fen)
    token = os.environ.get("LICHESS_TOKEN")

    if kind == "masters":
        if not token:
            print("LICHESS_TOKEN is not set: masters explorer unavailable", file=sys.stderr)
            raise Unavailable()
        url = f"{EXPLORER}/masters?" + urllib.parse.urlencode({"fen": fen, "topGames": 4})
        return _cached(("masters", fen), lambda: _explorer_rows(_get(url, token)))

    if kind == "lichess":
        if not token:
            print("LICHESS_TOKEN is not set: all-players explorer unavailable", file=sys.stderr)
            raise Unavailable()
        sp = ",".join(s for s in speeds.split(",") if s in SPEEDS) or "blitz,rapid,classical"
        rt = ",".join(r for r in ratings.split(",") if r in RATINGS) or "1600,1800,2000,2200,2500"
        url = f"{EXPLORER}/lichess?" + urllib.parse.urlencode(
            {"fen": fen, "variant": "standard", "speeds": sp, "ratings": rt, "topGames": 4})
        return _cached(("lichess", fen, sp, rt), lambda: _explorer_rows(_get(url, token)))

    if kind == "cloud":
        url = f"{CLOUD}?" + urllib.parse.urlencode({"fen": fen, "multiPv": 1})
        data = _cached(("cloud", fen), lambda: _get(url))
        if not data:
            return {"found": False}
        pv = (data.get("pvs") or [{}])[0]
        return {"found": True, "depth": data.get("depth"), "cp": pv.get("cp"),
                "mate": pv.get("mate"), "line": pv.get("moves", "")}

    if kind == "tablebase":
        url = f"{TABLEBASE}?" + urllib.parse.urlencode({"fen": fen})
        data = _cached(("tablebase", fen), lambda: _get(url))
        if not data:
            return {"found": False}
        moves = [{"uci": m.get("uci"), "san": m.get("san"), "category": m.get("category")}
                 for m in data.get("moves", [])]
        return {"found": True, "category": data.get("category"), "moves": moves}

    raise ValueError("unknown kind")


def openings(query=""):
    """Opening names with their moves, for the opening search. Loaded once from Lichess's public list."""
    global _openings
    if _openings is None:
        rows = []
        for letter in "abcde":
            try:
                req = urllib.request.Request(OPENINGS.format(letter), headers={"User-Agent": "EBCS-Coaching"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    text = resp.read().decode("utf-8", "replace")
            except Exception:
                continue
            for line in text.splitlines()[1:]:
                parts = line.split("\t")
                if len(parts) >= 3:
                    rows.append({"eco": parts[0], "name": parts[1], "pgn": parts[2]})
        if not rows:
            raise Unavailable()
        _openings = rows
    q = (query or "").strip().lower()
    if not q:
        return _openings[:0]
    hits = [o for o in _openings if q in o["name"].lower()]
    hits.sort(key=lambda o: (not o["name"].lower().startswith(q), len(o["name"])))
    return hits[:30]

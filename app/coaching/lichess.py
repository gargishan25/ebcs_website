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


def count_moves(pgn):
    """Number of mainline moves (half-moves) in one chapter's PGN."""
    text = re.sub(r"^\[.*\]\s*$", "", pgn or "", flags=re.M)   # headers
    text = re.sub(r"\{[^}]*\}", " ", text)                       # comments
    text = re.sub(r";[^\n]*", " ", text)                         # line comments
    while "(" in text:                                           # variations, if any
        new = re.sub(r"\([^()]*\)", " ", text)
        if new == text:
            break
        text = new
    n = 0
    for tok in text.split():
        tok = re.sub(r"^\d+\.(\.\.)?", "", tok)                  # "12." / "12..."
        if not tok or tok.startswith("$") or tok in ("*", "1-0", "0-1", "1/2-1/2") or re.fullmatch(r"[!?]+", tok):
            continue
        n += 1
    return n


def bottom_side_turns(pgn, orientation):
    """Indexes of every move played by the side at the bottom of the board."""
    m = re.search(r'^\[FEN "([^"]+)"\]', pgn or "", re.M)
    first = "b" if (m and len(m.group(1).split()) > 1 and m.group(1).split()[1] == "b") else "w"
    bottom = "b" if orientation == "black" else "w"
    start = 0 if first == bottom else 1
    return list(range(start, count_moves(pgn), 2))


def group_imported_studies():
    """One-time grouping of chapters imported before studies were grouped."""
    from ..models import db
    from .models import LessonGame, LessonSet, LessonSetItem

    loose = [g for g in LessonGame.query.order_by(LessonGame.lesson_id).all() if g.lesson and not g.lesson.set_item]
    groups = {}
    for g in loose:
        sid = study_id(g.source_url)
        if sid:
            groups.setdefault(sid, []).append(g)
    for sid, games in groups.items():
        url = f"https://lichess.org/study/{sid}"
        s = LessonSet.query.filter_by(source_url=url).first()
        if not s:
            first = games[0].lesson
            s = LessonSet(title=(games[0].study_name or first.summary or first.title)[:200], source_url=url,
                          published=all(g.lesson.published for g in games), created_by_id=first.created_by_id)
            db.session.add(s)
            db.session.flush()
        pos = len(s.items)
        for g in games:
            db.session.add(LessonSetItem(set_id=s.id, lesson_id=g.lesson_id, position=pos))
            pos += 1
    if groups:
        db.session.commit()
    return len(groups)

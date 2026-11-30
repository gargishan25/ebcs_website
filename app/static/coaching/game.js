/* EBCS Coaching - game lessons (imported Lichess study chapters).
 *
 *   <div data-game></div>
 *   <script type="application/json" id="game-data">{pgn, orientation, turns, found, canEdit, ...}</script>
 *
 * Learners step through the game. At a "Your turn" move they have to find
 * the move themselves before the game continues. Once a puzzle is solved (or
 * the answer shown) they can explore the position with Stockfish, which runs
 * in their own browser (app/static/coaching/engine/).
 */
import { draw, parseFen, slide, turnOf, REDUCE, loadChess } from "./board.js";

const host = document.querySelector("[data-game]");
const cfgEl = document.getElementById("game-data");
const noteEl = document.querySelector("[data-game-note]");
if (host && cfgEl) init(JSON.parse(cfgEl.textContent));

/* Lichess often writes two comments in a row ("{ text } { [%cal ...] }"), which
 * chess.js can't read. Drop arrow/highlight commands, drop comments left empty,
 * and merge neighbours into one comment. */
function tidyPgn(pgn) {
  const text = (pgn || "").replace(/\r\n/g, "\n");
  const m = /\n\s*\n/.exec(text);
  const head = m ? text.slice(0, m.index + m[0].length) : "";
  let body = m ? text.slice(m.index + m[0].length) : text;
  body = body.replace(/\{([^}]*)\}/g, (_, c) => {
    const t = c.replace(/\[%[^\]]*\]/g, "").replace(/\s+/g, " ").trim();
    return t ? `{ ${t} }` : " ";
  });
  let prev;
  do { prev = body; body = body.replace(/\}\s*\{/g, " "); } while (body !== prev);
  return head + body;
}
const cleanComment = (c) => (c || "").replace(/\[%[^\]]*\]/g, "").replace(/\s+/g, " ").trim();
const gridOf = (chess) => chess.board().map((row) => row.map((p) => (p ? { type: p.type, color: p.color } : null)));
function el(tag, cls) { const e = document.createElement(tag); if (cls) e.className = cls; return e; }
function esc(t) { const d = document.createElement("div"); d.textContent = t; return d.innerHTML; }

async function init(cfg) {
  host.classList.add("board-wrap", "gv");
  const surface = el("div");
  const prompt = el("div", "gv-prompt");
  const status = el("div", "board-status");
  const nav = el("div", "board-bar gv-nav");
  const tools = el("div", "board-bar");
  const engineBox = el("div", "gv-engine");
  const lichessBox = el("div", "gv-lichess");
  const moves = el("div", "movelist gv-moves");
  host.replaceChildren(surface, prompt, status, nav, tools, engineBox, lichessBox, moves);
  const flip = cfg.orientation === "black";

  const Chess = await loadChess();
  let parsed = null, start = null;
  if (Chess) {
    try {
      const pgn = tidyPgn(cfg.pgn);
      parsed = new Chess();
      parsed.loadPgn(pgn);
      const back = new Chess();
      back.loadPgn(pgn);
      while (back.undo()) { /* rewind to the starting position */ }
      start = back.fen();
    } catch (e) {
      console.warn("couldn't read this game", e);
      parsed = null;
    }
  }
  if (!parsed) {
    const m = /\[FEN "([^"]+)"\]/.exec(cfg.pgn || "");
    draw(surface, parseFen(m ? m[1] : "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w"), { readonly: true, flip });
    status.textContent = "Board is view-only right now (couldn't load move rules).";
    return;
  }

  /* ----- the game: positions, moves and comments ----- */
  const hist = parsed.history({ verbose: true });
  const N = hist.length;
  const fens = [start];
  const replay = new Chess(start);
  hist.forEach((m) => { replay.move({ from: m.from, to: m.to, promotion: m.promotion }); fens.push(replay.fen()); });
  const comments = {};
  (parsed.getComments ? parsed.getComments() : []).forEach((c) => { comments[c.fen] = cleanComment(c.comment); });

  const quiz = !!cfg.isLearner;            // only learners are asked to find moves
  let turns = new Set((cfg.turns || []).filter((t) => t >= 0 && t < N));
  const resolved = new Set();              // solved or answer shown, this visit
  let p = 0;                               // position index: 0 = start, N = end
  let mode = "view";                       // "view" | "explore"
  let msg = null;                          // {text, cls}
  let pz = null, pzAt = -1;                // chess instance for the current puzzle
  let ex = null, exLast = null;            // chess instance while exploring
  let sel = null, targets = null, lock = false;

  const frontier = () => {
    if (!quiz) return N;
    let f = N;
    turns.forEach((t) => { if (!resolved.has(t) && t < f) f = t; });
    return f;
  };
  const inPuzzle = () => mode === "view" && quiz && p === frontier() && p < N && turns.has(p);
  const activeGame = () => (mode === "explore" ? ex : inPuzzle() ? pz : null);
  const engineAllowed = () => engineOk && mode === "view" && !inPuzzle() &&
    (!quiz || [...turns].every((t) => resolved.has(t)) || resolved.has(p - 1));

  const kingInCheck = (chess) => {
    if (!(chess.inCheck ? chess.inCheck() : chess.in_check())) return null;
    const b = chess.board(), side = chess.turn();
    for (let r = 0; r < 8; r++) for (let f = 0; f < 8; f++) {
      const x = b[r][f];
      if (x && x.type === "k" && x.color === side) return "abcdefgh"[f] + (8 - r);
    }
    return null;
  };

  const btn = (parent, label, fn, cls = "btn btn-sm", disabled = false) => {
    const b = el("button", cls);
    b.type = "button"; b.textContent = label; b.disabled = disabled;
    b.addEventListener("click", fn);
    parent.appendChild(b);
    return b;
  };

  function go(np, animate) {
    np = Math.max(0, Math.min(np, frontier(), N));
    if (np === p) return;
    const anim = animate && np === p + 1 ? { from: hist[p].from, to: hist[p].to } : null;
    p = np; msg = null; sel = targets = null;
    render(anim);
  }

  /* ----- drawing ----- */
  function render(anim) {
    let chess, last;
    if (mode === "explore") {
      chess = ex; last = exLast;
    } else if (inPuzzle()) {
      if (pzAt !== p) { pz = new Chess(fens[p]); pzAt = p; }
      chess = pz;
      last = p > 0 ? { from: hist[p - 1].from, to: hist[p - 1].to } : null;
    } else {
      chess = new Chess(fens[p]);
      last = p > 0 ? { from: hist[p - 1].from, to: hist[p - 1].to } : null;
    }
    const interactive = !!activeGame();
    const boardEl = draw(surface, gridOf(chess), { flip, last, sel, targets, check: kingInCheck(chess), readonly: !interactive });
    if (anim) slide(boardEl, anim.from, anim.to);

    // "Your turn" prompt
    if (inPuzzle()) {
      const side = turnOf(fens[p]) === "w" ? "White" : "Black";
      prompt.innerHTML = `<div class="strong">Your turn</div><div class="small muted">Find the best move for ${side}.</div>`;
      prompt.hidden = false;
    } else prompt.hidden = true;

    status.className = "board-status" + (msg && msg.cls ? " " + msg.cls : "");
    status.textContent = msg ? msg.text : "";

    // coach notes from the study
    if (noteEl) {
      const text = mode === "view" ? comments[fens[p]] || "" : "";
      noteEl.innerHTML = esc(text);
      const card = noteEl.closest(".card");
      if (card) card.hidden = !text;
    }

    // move navigation
    nav.replaceChildren();
    nav.hidden = mode !== "view" || N === 0;
    if (!nav.hidden) {
      const f = frontier();
      btn(nav, "⏮", () => go(0), "btn btn-sm", p === 0);
      btn(nav, "◀", () => go(p - 1), "btn btn-sm", p === 0);
      btn(nav, "▶", () => go(p + 1, true), "btn btn-sm", p >= Math.min(f, N));
      btn(nav, "⏭", () => go(N), "btn btn-sm", p >= Math.min(f, N));
    }

    // actions
    tools.replaceChildren();
    if (mode === "explore") {
      btn(tools, "Undo", () => { if (ex.undo()) { exLast = null; sel = targets = null; render(); analyse(ex.fen()); } });
      btn(tools, "Back to puzzle", leaveExplore, "btn btn-sm btn-ghost");
    } else {
      if (inPuzzle()) btn(tools, "Show answer", showAnswer, "btn btn-sm btn-ghost");
      if (engineAllowed()) btn(tools, "Explore with engine", enterExplore);
      if (cfg.canEdit && p > 0) {
        const on = turns.has(p - 1);
        btn(tools, on ? 'Remove "Your turn"' : 'Make this a "Your turn" moment', () => toggleTurn(p - 1, !on), "btn btn-sm btn-ghost");
      }
    }
    tools.hidden = !tools.children.length;

    // engine panel
    engineBox.hidden = mode !== "explore";
    showLichess();

    // move list (learners only see moves up to the next unsolved puzzle)
    moves.replaceChildren();
    const list = mode === "explore" ? ex.history() : hist.slice(0, Math.min(frontier(), N)).map((m) => m.san);
    const startTurn = turnOf(mode === "explore" ? exStart : fens[0]);
    const startNo = +((mode === "explore" ? exStart : fens[0]).split(" ")[5] || 1);
    list.forEach((san, i) => {
      const ply = i + (startTurn === "b" ? 1 : 0);
      if (ply % 2 === 0 || i === 0) {
        const no = el("span", "gv-no");
        no.textContent = `${startNo + Math.floor(ply / 2)}.${ply % 2 ? ".." : ""}`;
        moves.appendChild(no);
      }
      const s = el("span", "gv-mv");
      s.textContent = san;
      if (mode === "view") {
        if (i === p - 1) s.classList.add("on");
        if (!quiz && turns.has(i)) s.classList.add("yt");
        s.addEventListener("click", () => go(i + 1));
      }
      moves.appendChild(s);
    });
  }

  /* ----- puzzles ----- */
  // After a puzzle move, play the opponent's reply automatically (unless that
  // reply is itself a "Your turn" move), so the next puzzle comes up by itself.
  function autoReply() {
    const at = p;
    if (!quiz || at >= N || turns.has(at)) return;
    setTimeout(() => {
      if (mode !== "view" || p !== at || lock) return;  // learner moved on already
      go(at + 1, true);
    }, REDUCE ? 300 : 900);
  }

  function showAnswer() {
    const f = p;
    resolved.add(f); msg = null;
    p = f + 1; sel = targets = null;
    render({ from: hist[f].from, to: hist[f].to });
    autoReply();
  }

  function attempt(from, to, animate) {
    const game = activeGame();
    if (!game) return;
    let mv = null;
    try { mv = game.move({ from, to, promotion: "q" }); } catch (e) { mv = null; }
    sel = targets = null;
    if (!mv) { render(); return; }

    if (mode === "explore") {
      exLast = { from: mv.from, to: mv.to };
      render(animate ? exLast : null);
      analyse(ex.fen());
      return;
    }
    const f = p, ans = hist[f];
    if (mv.from === ans.from && mv.to === ans.to) {
      resolved.add(f);
      msg = { text: "Correct!", cls: "ok" };
      if (quiz && cfg.foundUrl) post(cfg.foundUrl, { ply: f });
      p = f + 1; pzAt = -1;
      render(animate ? { from: mv.from, to: mv.to } : null);
      autoReply();
      return;
    }
    // wrong: show it, shake, slide back
    lock = true;
    msg = { text: "Not quite. Try again.", cls: "no" };
    render(animate ? { from: mv.from, to: mv.to } : null);
    const b = surface.querySelector(".board");
    if (b && !REDUCE) setTimeout(() => b.classList.add("shake"), animate ? 200 : 0);
    setTimeout(() => {
      game.undo(); lock = false;
      render({ from: mv.to, to: mv.from });
    }, 900);
  }

  /* ----- coach: mark "Your turn" moves ----- */
  function toggleTurn(ply, on) {
    post(cfg.turnsUrl, { ply, on }).then((data) => {
      if (data && Array.isArray(data.turns)) { turns = new Set(data.turns); render(); }
    });
  }

  function post(url, body) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": cfg.csrf || "" },
      body: JSON.stringify(body),
      credentials: "same-origin",
    }).then((r) => (r.ok ? r.json() : null)).catch(() => null);
  }

  /* ----- Lichess data for this position: cloud evaluation, masters, endgame ----- */
  let lichessFen = null, lichessSeq = 0;
  function showLichess() {
    lichessBox.hidden = mode !== "view" || !cfg.lichessUrl;
    if (lichessBox.hidden) return;
    const fen = fens[p];
    if (fen === lichessFen) return;
    lichessFen = fen;
    const seq = ++lichessSeq;
    lichessBox.replaceChildren(el("div", "gv-line muted", "Checking Lichess…"));
    const endgame = pieceCount(fen) <= 7;
    Promise.all([
      lichessGet("cloud", fen),
      lichessGet("masters", fen),
      endgame ? lichessGet("tablebase", fen) : Promise.resolve(undefined),
    ]).then(([cloud, masters, table]) => {
      if (seq !== lichessSeq) return;
      lichessBox.replaceChildren();
      const failed = [cloud, masters, table].some((r) => r === null);
      if (cloud && cloud.found) section(lichessBox, "Lichess cloud evaluation", evalText(cloud));
      if (masters && masters.moves && masters.moves.length) {
        const rows = masters.moves.filter((m) => m.white + m.draws + m.black > 0).slice(0, 4).map((m) => {
          const n = m.white + m.draws + m.black;
          return `${m.san}: played ${n} times, White won ${Math.round((m.white / n) * 100)}%`;
        });
        if (rows.length) section(lichessBox, "Masters played here", rows);
      }
      if (table && table.found) section(lichessBox, "Endgame result", [endgameText(table.category, turnOf(fen))]);
      if (failed) {
        const sec = el("div", "gv-sec");
        sec.append(el("div", "small muted", "Lichess data is unavailable right now."));
        lichessBox.append(sec);
      }
      if (!lichessBox.children.length) lichessBox.hidden = true;
    });
  }
  async function lichessGet(kind, fen) {
    try {
      const res = await fetch(`${cfg.lichessUrl}?${new URLSearchParams({ kind, fen })}`, { credentials: "same-origin" });
      return res.ok ? await res.json() : null;
    } catch (_) { return null; }
  }
  function section(parent, heading, lines) {
    const sec = el("div", "gv-sec");
    sec.append(el("div", "eyebrow", heading));
    const list = Array.isArray(lines) ? lines : [lines];
    list.forEach((t) => sec.append(el("div", "gv-line", t)));
    parent.append(sec);
  }
  function evalText(c) {
    // Lichess's cloud evaluation is from White's side.
    if (c.mate != null) return c.mate > 0 ? `M${c.mate}` : `-M${Math.abs(c.mate)}`;
    if (c.cp == null) return "";
    const v = c.cp / 100;
    return (v > 0 ? "+" : "") + v.toFixed(2);
  }
  function endgameText(category, toMove) {
    // Tablebase categories describe the side to move.
    const other = toMove === "w" ? "Black" : "White";
    const mover = toMove === "w" ? "White" : "Black";
    if (category === "win") return `Win for ${mover}`;
    if (category === "loss") return `Win for ${other}`;
    return "Draw";
  }
  function pieceCount(fen) {
    return (fen.split(" ")[0].match(/[A-Za-z]/g) || []).length;
  }

  /* ----- engine (Stockfish in a web worker) ----- */
  let engineOk = false, worker = null, busy = false, queued = null, curFen = null, exStart = fens[0];
  const evalEl = el("div", "gv-eval"), lineEl = el("div", "gv-line");
  engineBox.innerHTML = '<div class="eyebrow">Engine</div>';
  engineBox.append(evalEl, lineEl);

  if (cfg.engineUrl && typeof Worker !== "undefined") {
    fetch(cfg.engineUrl, { method: "HEAD" }).then((r) => { engineOk = r.ok; render(); }).catch(() => {});
  }

  function enterExplore() {
    ex = new Chess(fens[p]); exStart = fens[p]; exLast = null;
    mode = "explore"; msg = null; sel = targets = null;
    render();
    analyse(ex.fen());
  }
  function leaveExplore() {
    if (worker) worker.postMessage("stop");
    queued = null;
    mode = "view"; ex = null; sel = targets = null;
    render();
  }

  function engine() {
    if (!worker) {
      worker = new Worker(cfg.engineUrl);
      worker.onmessage = (e) => onEngine(typeof e.data === "string" ? e.data : "");
      worker.onerror = () => { evalEl.textContent = ""; lineEl.textContent = ""; };
      worker.postMessage("uci");
      worker.postMessage("isready");
    }
    return worker;
  }
  function analyse(fen) {
    queued = fen;
    evalEl.textContent = "…"; lineEl.textContent = "";
    const w = engine();
    if (busy) w.postMessage("stop"); else next();
  }
  function next() {
    if (!queued) return;
    curFen = queued; queued = null; busy = true;
    worker.postMessage("position fen " + curFen);
    worker.postMessage("go depth 18");
  }
  function onEngine(line) {
    if (line.startsWith("bestmove")) { busy = false; next(); return; }
    if (!line.startsWith("info") || queued || mode !== "explore" || line.indexOf(" pv ") < 0) return;
    const sc = / score (cp|mate) (-?\d+)/.exec(line);
    const pv = / pv (.+)$/.exec(line);
    if (!sc || !pv) return;
    const sign = turnOf(curFen) === "w" ? 1 : -1;
    const v = +sc[2] * sign;
    if (sc[1] === "mate") evalEl.textContent = v > 0 ? `#${v}` : `#-${-v}`;
    else evalEl.textContent = (v > 0 ? "+" : v < 0 ? "-" : "") + (Math.abs(v) / 100).toFixed(1);
    lineEl.textContent = pvToSan(curFen, pv[1].trim().split(/\s+/).slice(0, 10));
  }
  function pvToSan(fen, uci) {
    const c = new Chess(fen);
    let ply = c.turn() === "w" ? 0 : 1, no = +(fen.split(" ")[5] || 1);
    const out = [];
    for (const u of uci) {
      let m = null;
      try { m = c.move({ from: u.slice(0, 2), to: u.slice(2, 4), promotion: u[4] }); } catch (e) { m = null; }
      if (!m) break;
      if (ply % 2 === 0) out.push(`${no}.`);
      else if (!out.length) out.push(`${no}...`);
      out.push(m.san);
      if (ply % 2 === 1) no++;
      ply++;
    }
    return out.join(" ");
  }

  /* ----- input: click-click and drag ----- */
  let drag = null;
  surface.addEventListener("pointerdown", (e) => {
    const game = activeGame();
    if (lock || !game) return;
    const sqEl = e.target.closest(".sq");
    if (!sqEl) return;
    const sq = sqEl.dataset.sq;
    const piece = game.get(sq);
    if (sel && targets && targets[sq] !== undefined) { attempt(sel, sq, true); return; }
    if (piece && piece.color === game.turn()) {
      sel = sq; targets = {};
      game.moves({ square: sq, verbose: true }).forEach((m) => { targets[m.to] = !!m.captured; });
      render();
      const pcEl = surface.querySelector(`.sq[data-sq="${sq}"] .pc`);
      if (pcEl) {
        const rect = pcEl.getBoundingClientRect();
        const ghost = pcEl.cloneNode(true);
        Object.assign(ghost.style, { position: "fixed", pointerEvents: "none", zIndex: 99, left: rect.left + "px", top: rect.top + "px",
          width: rect.width + "px", textAlign: "center", fontSize: getComputedStyle(pcEl).fontSize, cursor: "grabbing" });
        drag = { from: sq, ghost, dx: e.clientX - rect.left, dy: e.clientY - rect.top, moved: false, src: pcEl };
        try { surface.setPointerCapture(e.pointerId); } catch (err) { /* synthetic events */ }
      }
    } else { sel = targets = null; render(); }
  });
  surface.addEventListener("pointermove", (e) => {
    if (!drag) return;
    if (!drag.moved) { document.body.appendChild(drag.ghost); drag.src.style.opacity = ".25"; drag.moved = true; }
    drag.ghost.style.left = e.clientX - drag.dx + "px";
    drag.ghost.style.top = e.clientY - drag.dy + "px";
  });
  surface.addEventListener("pointerup", (e) => {
    if (!drag) return;
    const d = drag; drag = null;
    if (!d.moved) return;
    d.ghost.remove();
    const t = document.elementFromPoint(e.clientX, e.clientY);
    const target = t && t.closest && t.closest(".sq");
    if (target && target.dataset.sq !== d.from && targets && targets[target.dataset.sq] !== undefined) attempt(d.from, target.dataset.sq, false);
    else render();
  });

  /* keyboard arrows step through the game */
  document.addEventListener("keydown", (e) => {
    if (mode !== "view" || /input|textarea|select/i.test((e.target && e.target.tagName) || "")) return;
    if (e.key === "ArrowRight") { go(p + 1, true); e.preventDefault(); }
    if (e.key === "ArrowLeft") { go(p - 1); e.preventDefault(); }
  });

  render();
}

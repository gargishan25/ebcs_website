/* EBCS Coaching - opening explorer page (signed-in users only).
 *
 * Learners and coaches play moves on the board, or pick an opening. The table
 * shows the moves other players chose from that position, with the results.
 * All Lichess data comes from /app/explorer/data, so no token reaches the browser.
 */
import { draw, parseFen, loadChess } from "./board.js";

const START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1";
const UNAVAILABLE = "Lichess data is unavailable right now. Try again in a minute.";
const cfgEl = document.getElementById("explorer-cfg");
const host = document.querySelector("[data-explorer]");
if (cfgEl && host) init(JSON.parse(cfgEl.textContent).data);

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function init(dataUrl) {
  const $ = (s) => document.querySelector(s);
  const statusEl = $("[data-status]");
  const movesEl = $("[data-moves]");
  const topEl = $("[data-top]");
  const noneEl = $("[data-none]");
  const filters = $("[data-filters]");
  const speedSel = $("[data-speed]");
  const ratingSel = $("[data-rating]");
  const openEl = $("[data-opening-results]");
  const searchEl = $("[data-opening-search]");

  let Chess = null, game = null, sel = null, targets = {}, reqId = 0, tab = "masters", searchTimer = null;

  loadChess().then((C) => {
    Chess = C;
    if (Chess) game = new Chess();
    render();
    load();
  });

  function currentFen() {
    return game ? game.fen() : START;
  }

  function render() {
    targets = {};
    if (game && sel) for (const m of game.moves({ square: sel, verbose: true })) targets[m.to] = true;
    draw(host, parseFen(currentFen()), { targets, readonly: !game });
  }

  function afterMove() {
    sel = null;
    statusEl.textContent = "";
    render();
    load();
  }

  host.addEventListener("click", (e) => {
    const square = e.target.closest(".sq");
    if (!square || !game) return;
    const name = square.dataset.sq;
    if (sel && targets[name]) {
      try {
        game.move({ from: sel, to: name, promotion: "q" });
      } catch (_) { /* illegal, ignore */ }
      afterMove();
      return;
    }
    const piece = game.get(name);
    if (piece && piece.color === game.turn()) sel = name;
    else sel = null;
    render();
  });

  $("[data-reset]").addEventListener("click", () => {
    if (!game) return;
    game.reset();
    afterMove();
  });

  $("[data-undo]").addEventListener("click", () => {
    if (!game) return;
    game.undo();
    afterMove();
  });

  document.querySelectorAll("[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      tab = btn.dataset.tab;
      document.querySelectorAll("[data-tab]").forEach((b) => {
        const on = b === btn;
        b.classList.toggle("on", on);
        b.setAttribute("aria-selected", on ? "true" : "false");
      });
      filters.hidden = tab !== "lichess";
      load();
    });
  });

  speedSel.addEventListener("change", load);
  ratingSel.addEventListener("change", load);

  async function load() {
    const id = ++reqId;
    movesEl.replaceChildren();
    topEl.replaceChildren();
    noneEl.hidden = true;

    const qs = new URLSearchParams({ kind: tab, fen: currentFen() });
    if (tab === "lichess") {
      qs.set("speeds", speedSel.value);
      qs.set("ratings", ratingSel.value);
    }
    let data = null;
    try {
      const res = await fetch(`${dataUrl}?${qs}`, { credentials: "same-origin" });
      if (res.ok) data = await res.json();
    } catch (_) { data = null; }
    if (id !== reqId) return;

    if (!data) {
      statusEl.textContent = UNAVAILABLE;
      return;
    }
    if (statusEl.textContent === UNAVAILABLE) statusEl.textContent = "";

    const rows = data.moves.filter((m) => m.white + m.draws + m.black > 0);
    if (!rows.length) {
      noneEl.hidden = false;
      noneEl.textContent = "No games found from this position.";
    }
    for (const m of rows) {
      const n = m.white + m.draws + m.black;
      const tr = el("tr", "ex-row");
      tr.tabIndex = 0;
      tr.title = "Play this move";
      tr.addEventListener("click", () => playSan(m.san));
      tr.addEventListener("keydown", (e) => { if (e.key === "Enter") playSan(m.san); });
      tr.append(el("td", "ex-san", m.san), el("td", "", n.toLocaleString()));
      const bar = el("td");
      const wrap = el("span", "xr");
      wrap.title = `White ${pct(m.white, n)}% · Draws ${pct(m.draws, n)}% · Black ${pct(m.black, n)}%`;
      wrap.append(seg("xw", m.white, n), seg("xd", m.draws, n), seg("xb", m.black, n));
      bar.append(wrap);
      tr.append(bar);
      movesEl.append(tr);
    }

    for (const g of data.topGames) {
      const li = el("li", "ex-game");
      const a = el("a", "", `${name(g.white)} vs ${name(g.black)}${g.year ? ", " + g.year : ""}`);
      a.href = `https://lichess.org/${g.id}`;
      a.target = "_blank";
      a.rel = "noopener";
      li.append(a, el("span", "small muted", " " + result(g.winner)));
      topEl.append(li);
    }
  }

  function playSan(san) {
    if (!game || !san) return;
    try {
      game.move(san, { sloppy: true });
    } catch (_) { return; }
    afterMove();
  }

  // Opening search: picking one plays its moves from the start.
  searchEl.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(searchOpenings, 300);
  });

  async function searchOpenings() {
    const q = searchEl.value.trim();
    openEl.replaceChildren();
    if (q.length < 2) return;
    let list = [];
    try {
      const res = await fetch(`${dataUrl}?${new URLSearchParams({ kind: "openings", q })}`, { credentials: "same-origin" });
      if (res.ok) list = await res.json();
    } catch (_) { list = []; }
    for (const o of list) {
      const li = el("li");
      const btn = el("button", "btn btn-ghost ex-open", `${o.eco}  ${o.name}`);
      btn.type = "button";
      btn.addEventListener("click", () => playOpening(o.pgn));
      li.append(btn);
      openEl.append(li);
    }
  }

  function playOpening(pgn) {
    if (!game) return;
    game.reset();
    const tokens = (pgn || "").replace(/\d+\.(\.\.)?/g, " ").split(/\s+/)
      .filter((t) => t && !/^(1-0|0-1|1\/2-1\/2|\*)$/.test(t));
    for (const t of tokens) {
      try { game.move(t, { sloppy: true }); } catch (_) { break; }
    }
    afterMove();
  }

  function seg(cls, n, total) {
    const i = el("i", cls);
    i.style.width = `${pct(n, total)}%`;
    return i;
  }
  function pct(n, total) {
    return total ? Math.round((n / total) * 100) : 0;
  }
  function name(p) {
    return p ? `${p.name || "?"}${p.rating ? " (" + p.rating + ")" : ""}` : "?";
  }
  function result(winner) {
    // Lichess leaves the winner out of a drawn game.
    return winner === "white" ? "1-0" : winner === "black" ? "0-1" : "½-½";
  }
}

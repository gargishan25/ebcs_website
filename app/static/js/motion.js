/* EBCS site motion: parallax chess pieces, scroll reveals, hero heading.
   Everything is decoration: content is fully visible without JavaScript,
   and visitors with "reduce motion" turned on get no animation. */
(function () {
  "use strict";
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (reduce || !("IntersectionObserver" in window)) return;
  document.documentElement.classList.add("motion");

  /* --- background chess pieces drift slower than the page (parallax) --- */
  var pieces = document.querySelectorAll(".bg-pieces span");
  if (pieces.length) {
    var ticking = false;
    window.addEventListener("scroll", function () {
      if (ticking) return;
      ticking = true;
      requestAnimationFrame(function () {
        var y = window.scrollY;
        pieces.forEach(function (p) {
          p.style.translate = "0 " + (-y * parseFloat(p.dataset.speed || "0.15")).toFixed(1) + "px";
        });
        ticking = false;
      });
    }, { passive: true });
  }

  /* --- hero heading: words rise in one after another --- */
  var h = document.querySelector(".hero-copy h1");
  if (h && !h.children.length) {
    var words = h.textContent.trim().split(/\s+/);
    h.textContent = "";
    words.forEach(function (w, i) {
      var s = document.createElement("span");
      s.className = "hw";
      s.style.animationDelay = (i * 0.11).toFixed(2) + "s";
      s.textContent = w;
      h.appendChild(s);
      if (i < words.length - 1) h.appendChild(document.createTextNode(" "));
    });
    h.setAttribute("aria-label", words.join(" "));
  }

  /* --- scroll reveals (staggered among siblings) --- */
  var sel = ".hero-card, .stats > div, .team-card, .sponsor-card, .event-detail-grid .panel, " +
            ".cx-how > div, .cx-path, .cx-faq details, .cx-pub-stats > div, .cx-pub-section h2, .cx-preview-wrap";
  var els = Array.prototype.slice.call(document.querySelectorAll(sel));
  els.forEach(function (el) { el.classList.add("rv"); });
  els.forEach(function (el) {
    var sibs = Array.prototype.filter.call(el.parentNode.children, function (c) { return c.classList.contains("rv"); });
    el.style.transitionDelay = (Math.min(sibs.indexOf(el), 6) * 0.08).toFixed(2) + "s";
  });
  var io = new IntersectionObserver(function (entries) {
    entries.forEach(function (e) {
      if (e.isIntersecting) { e.target.classList.add("in"); io.unobserve(e.target); }
    });
  }, { threshold: 0.12, rootMargin: "0px 0px -5% 0px" });
  els.forEach(function (el) { io.observe(el); });
  // safety net: anything already on screen is shown even if the observer is slow
  setTimeout(function () {
    els.forEach(function (el) {
      if (!el.classList.contains("in") && el.getBoundingClientRect().top < window.innerHeight) el.classList.add("in");
    });
  }, 1200);
})();

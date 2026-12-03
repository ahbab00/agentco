/* agentco UI: keeps status polling honest. No eval, no inline code (CSP: script-src 'self').
 *
 * Elements that poll the server carry  data-poll="send|job"  and  data-max="<seconds>".
 * This script makes sure a poll can never spin forever:
 *   - if a poll request FAILS (server restarted -> 403, connection lost, timeout) the element is
 *     replaced by a clear "status unknown, reload" message;
 *   - if polling goes on longer than data-max seconds it stops with a visible fallback.
 * The server always renders the true state from the database, so reloading shows the real result.
 */
(function () {
  "use strict";
  var started = {}; // element id -> when polling of that element began (ms)

  function fallback(el, reason) {
    var kind = el.getAttribute("data-poll") || "send";
    var box = document.createElement("div");
    box.id = el.id;
    box.className = "status-unknown";
    box.setAttribute("role", "alert");
    var strong = document.createElement("strong");
    var msg = document.createElement("span");
    if (reason === "timeout") {
      strong.textContent = "Still waiting.";
      msg.textContent = kind === "send"
        ? " This is taking longer than expected, so live updates stopped. Reload to see the real status, and check the Sent tab and your Gmail Sent folder."
        : " This is taking longer than expected, so live updates stopped. Reload to see the current state.";
    } else {
      strong.textContent = "Status unknown.";
      msg.textContent = kind === "send"
        ? " Lost contact with the server (it may have restarted or the connection dropped). Reload this page to see the real status. A send that was still counting down is cancelled on restart and never sent; one that had started is marked failed, so check your Gmail Sent folder."
        : " Lost contact with the server. Reload this page to see the current state.";
    }
    box.appendChild(strong);
    box.appendChild(msg);
    var link = document.createElement("a");
    link.href = window.location.pathname + window.location.search;
    link.className = "btn";
    link.textContent = "Reload";
    box.appendChild(document.createTextNode(" "));
    box.appendChild(link);
    delete started[el.id];
    el.replaceWith(box); // removing the element also removes its htmx polling timer
  }

  function polling(el) {
    return el && el.getAttribute && el.getAttribute("data-poll");
  }

  document.addEventListener("htmx:beforeRequest", function (e) {
    var el = e.detail && e.detail.elt;
    if (!polling(el) || !el.id) { return; }
    var t = started[el.id] || (started[el.id] = Date.now());
    var max = (parseInt(el.getAttribute("data-max"), 10) || 180) * 1000;
    if (Date.now() - t > max) {
      e.preventDefault();
      fallback(el, "timeout");
    }
  });

  ["htmx:responseError", "htmx:sendError", "htmx:timeout"].forEach(function (name) {
    document.addEventListener(name, function (e) {
      var el = e.detail && e.detail.elt;
      if (polling(el)) { fallback(el, "error"); }
    });
  });

  // Forget elements that stopped polling (a terminal state was swapped in).
  document.addEventListener("htmx:afterSettle", function () {
    Object.keys(started).forEach(function (id) {
      var el = document.getElementById(id);
      if (!el || !el.getAttribute("data-poll")) { delete started[id]; }
    });
  });
})();

/* Live countdown in the "Sending: ON, 24 min left" chip. The server renders the true value on every page load;
 * this only ticks it down, and reloads once at zero so the page shows that sending switched itself OFF. */
(function () {
  "use strict";
  var chip = document.getElementById("send-chip");
  if (!chip || !chip.hasAttribute("data-seconds-left")) return;
  var end = Date.now() + parseInt(chip.getAttribute("data-seconds-left"), 10) * 1000;
  function text(left) {
    return "Sending: ON, " + (left >= 60 ? Math.ceil(left / 60) + " min left" : left + "s left");
  }
  var timer = setInterval(function () {
    var left = Math.max(0, Math.ceil((end - Date.now()) / 1000));
    if (left <= 0) {
      clearInterval(timer);
      chip.textContent = "Sending: OFF (time is up)";
      setTimeout(function () { window.location.reload(); }, 1500);
      return;
    }
    chip.textContent = text(left);
  }, 1000);
})();


/* Copy buttons: <button data-copy="element-id">. Clipboard where allowed, else the text is selected for Ctrl+C. */
(function () {
  "use strict";
  document.addEventListener("click", function (ev) {
    var btn = ev.target.closest ? ev.target.closest("[data-copy]") : null;
    if (!btn) return;
    var el = document.getElementById(btn.getAttribute("data-copy"));
    if (!el) return;
    var text = el.innerText;
    function done(label) { btn.textContent = label; setTimeout(function () { btn.textContent = "Copy"; }, 1500); }
    function select() {
      var r = document.createRange(); r.selectNodeContents(el);
      var s = window.getSelection(); s.removeAllRanges(); s.addRange(r); done("Press Ctrl+C");
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { done("Copied"); }, select);
    } else { select(); }
  });
})();


/* Apply: the link itself opens the job page in a new tab (the browser does it; the app never fetches the page). On the
 * same click we copy the cover note and show the package in a side panel built from a <template> already on the page,
 * so no request is made and the copy happens inside the click. "Not yet" just closes the panel. */
(function () {
  "use strict";
  var panel = document.getElementById("apply-panel");
  if (!panel) return;
  document.addEventListener("click", function (ev) {
    var a = ev.target.closest ? ev.target.closest("[data-apply]") : null;
    if (a) {
      var tpl = document.getElementById("apply-tpl-" + a.getAttribute("data-apply"));
      if (!tpl) return;
      panel.innerHTML = "";
      panel.appendChild(tpl.content.cloneNode(true));
      panel.hidden = false;
      var cover = panel.querySelector("[data-cover]");
      if (cover && navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(cover.innerText).catch(function () {});
      }
      return;                               /* default action continues: the link opens in a new tab */
    }
    if (ev.target.closest && ev.target.closest("[data-apply-close]")) {
      panel.hidden = true;
      panel.innerHTML = "";
    }
  });
})();

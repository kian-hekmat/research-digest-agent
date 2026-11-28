// Papers Weekly: progressive enhancement for the public pages
// (docs/frontend-plan.md). Without JS every topic row shows and still works.
(function () {
  "use strict";

  // Keep each papers slider's <output> in sync.
  document.querySelectorAll(".papers input[type=range]").forEach(function (range) {
    var out = range.parentNode.querySelector("output");
    if (!out) return;
    range.addEventListener("input", function () { out.textContent = range.value; });
  });

  // Topic autocomplete: a styled list right under each topic box, in place of
  // the browser's own <datalist> popup, which can't be placed, styled or
  // capped. The topics come from that datalist, so without JS it still works.
  var MAX_SUGGESTIONS = 8;
  var MIN_CHARS = 2;
  var source = document.getElementById("catalog-topics");
  var catalog = source ? Array.prototype.map.call(source.options, function (o) {
    var detail = o.getAttribute("label") || "";
    return { name: o.value, detail: detail, name_lc: o.value.toLowerCase(), detail_lc: detail.toLowerCase() };
  }) : [];
  var suggestCount = 0;

  // Best first: names starting with the text, then a word in the name
  // starting with it, then (from 3 characters, so "le" doesn't match
  // "holes") anywhere in the name, then a matching phrase.
  function suggestions(text) {
    var q = text.trim().toLowerCase();
    if (q.length < MIN_CHARS) return [];
    var loose = q.length >= 3;
    var tiers = [[], [], [], []];
    catalog.forEach(function (t) {
      if (t.name_lc.indexOf(q) === 0) tiers[0].push(t);
      else if (t.name_lc.indexOf(" " + q) !== -1) tiers[1].push(t);
      else if (loose && t.name_lc.indexOf(q) !== -1) tiers[2].push(t);
      else if (loose && t.detail_lc.indexOf(q) !== -1) tiers[3].push(t);
    });
    return tiers[0].concat(tiers[1], tiers[2], tiers[3]).slice(0, MAX_SUGGESTIONS);
  }

  function attachSuggest(input) {
    var id = "suggest-" + (++suggestCount);
    var wrap = document.createElement("div");
    var list = document.createElement("ul");
    var items = [];
    var active = -1;
    wrap.className = "suggest";
    list.className = "suggest-list";
    list.id = id;
    list.setAttribute("role", "listbox");
    list.hidden = true;
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    wrap.appendChild(list);
    input.removeAttribute("list");
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-controls", id);
    input.setAttribute("aria-expanded", "false");

    function close() {
      list.hidden = true;
      input.setAttribute("aria-expanded", "false");
      input.removeAttribute("aria-activedescendant");
      active = -1;
    }

    function highlight(i) {
      active = i;
      items.forEach(function (li, j) { li.setAttribute("aria-selected", j === i ? "true" : "false"); });
      if (i < 0) { input.removeAttribute("aria-activedescendant"); return; }
      input.setAttribute("aria-activedescendant", items[i].id);
      items[i].scrollIntoView({ block: "nearest" });
    }

    function pick(topic) {
      input.value = topic.name;
      close();
    }

    function render() {
      var found = suggestions(input.value);
      list.textContent = "";
      items = found.map(function (topic, i) {
        var li = document.createElement("li");
        var name = document.createElement("span");
        var detail = document.createElement("span");
        li.id = id + "-" + i;
        li.setAttribute("role", "option");
        name.className = "suggest-name";
        name.textContent = topic.name;
        detail.className = "suggest-detail";
        detail.textContent = topic.detail;
        li.appendChild(name);
        li.appendChild(detail);
        // mousedown, not click: it fires before the input's blur closes the list.
        li.addEventListener("mousedown", function (e) { e.preventDefault(); pick(topic); });
        li.addEventListener("mousemove", function () { highlight(i); });
        list.appendChild(li);
        return li;
      });
      if (input.value.trim().length < MIN_CHARS) { close(); return; }
      if (!items.length) {
        var empty = document.createElement("li");
        empty.className = "suggest-empty";
        empty.textContent = "No topic matches that. ";
        var all = document.createElement("a");
        all.href = "/catalog";
        all.textContent = "See all topics";
        empty.appendChild(all);
        list.appendChild(empty);
      }
      list.hidden = false;
      input.setAttribute("aria-expanded", "true");
      highlight(items.length ? 0 : -1);
    }

    input.addEventListener("input", render);
    input.addEventListener("focus", function () { if (input.value.trim()) render(); });
    input.addEventListener("blur", close);
    input.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        if (list.hidden) { render(); return; }
        if (items.length) highlight((active + 1) % items.length);
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        if (items.length) highlight((active - 1 + items.length) % items.length);
      } else if (e.key === "Enter" && !list.hidden && active >= 0) {
        // Pick the highlighted topic; a second Enter submits the form.
        e.preventDefault();
        items[active].dispatchEvent(new MouseEvent("mousedown", { cancelable: true }));
      } else if (e.key === "Escape" && !list.hidden) {
        e.preventDefault();
        close();
      }
    });
  }

  if (catalog.length) {
    document.querySelectorAll('input[list="catalog-topics"]').forEach(attachSuggest);
  }

  // Signup topic rows: show the first row and any filled or failed one, and
  // reveal more with "Add another topic".
  var list = document.querySelector("[data-topic-list]");
  if (!list) return;
  var cards = Array.prototype.slice.call(list.querySelectorAll(".topic-card"));
  var add = document.querySelector("[data-add-topic]");
  var count = document.querySelector("[data-topic-count]");
  var tools = document.querySelector("[data-topic-tools]");

  function visible() { return cards.filter(function (c) { return !c.hidden; }); }

  function update() {
    var shown = visible();
    if (count) count.textContent = shown.length + " of " + cards.length;
    if (add) add.hidden = shown.length >= cards.length;
    shown.forEach(function (c) {
      var rm = c.querySelector("[data-remove-topic]");
      if (rm) rm.hidden = shown.length <= 1;
    });
  }

  function reset(card) {
    var phrase = card.querySelector("input[name^=topic_]");
    var range = card.querySelector("input[type=range]");
    var out = card.querySelector("output");
    var err = card.querySelectorAll(".error");
    if (phrase) phrase.value = "";
    if (range) { range.value = range.defaultValue = "5"; if (out) out.textContent = "5"; }
    err.forEach(function (e) { e.remove(); });
  }

  cards.forEach(function (card, i) {
    var phrase = card.querySelector("input[name^=topic_]");
    var keep = i === 0 || (phrase && phrase.value.trim()) || card.querySelector(".error");
    card.hidden = !keep;
    var rm = card.querySelector("[data-remove-topic]");
    if (rm) rm.addEventListener("click", function () {
      reset(card);
      card.hidden = true;
      // Keep at least one row, and keep the visible rows first.
      list.appendChild(card);
      cards = Array.prototype.slice.call(list.querySelectorAll(".topic-card"));
      update();
    });
  });

  if (add) add.addEventListener("click", function () {
    var next = cards.filter(function (c) { return c.hidden; })[0];
    if (!next) return;
    next.hidden = false;
    var phrase = next.querySelector("input[name^=topic_]");
    if (phrase) phrase.focus();
    update();
  });

  if (tools) tools.hidden = false;
  update();
})();

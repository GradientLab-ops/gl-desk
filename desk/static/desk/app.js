const all = (selector, root = document) => [...root.querySelectorAll(selector)];

// Menus: one open at a time, closed by a click elsewhere or Escape.
document.addEventListener("click", (e) => {
  for (const menu of all("details.menu[open]")) if (!menu.contains(e.target)) menu.open = false;
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  document.body.classList.remove("side-open");
  for (const menu of all("details.menu[open]")) { menu.open = false; menu.querySelector("summary").focus(); }
});
all("[data-open-side]").forEach((b) => b.addEventListener("click", () => {
  document.body.classList.add("side-open");
  document.querySelector("#side a").focus();
}));
all("[data-close-side]").forEach((b) => b.addEventListener("click", () => document.body.classList.remove("side-open")));

all("[data-theme-toggle]").forEach((b) => b.addEventListener("click", () => {
  const dark = document.documentElement.dataset.theme
    ? document.documentElement.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  document.documentElement.dataset.theme = dark ? "light" : "dark";
  localStorage.setItem("theme", dark ? "light" : "dark");
}));

// Messages: errors stay until dismissed.
function toast(text, kind) {
  const box = document.createElement("p");
  box.className = `toast ${kind}`;
  box.textContent = text;
  document.querySelector(".toasts").append(box);
  setTimeout(() => box.remove(), 8000);
}
all("[data-dismiss]").forEach((b) => b.addEventListener("click", () => b.parentElement.remove()));
all(".toast:not(.error)").forEach((t) => setTimeout(() => t.remove(), 6000));

// On a narrow screen, start scrolling rows at the current step or tab.
all(".path, .subnav").forEach((row) => {
  const now = row.querySelector(".now, [aria-current]");
  if (now) row.scrollLeft = now.offsetLeft - row.offsetLeft - (row.clientWidth - now.offsetWidth) / 2;
});

// Search: "/" or Ctrl/Cmd+K jumps to it, results appear while typing.
const search = document.querySelector("form[data-quick]");
if (search) {
  const input = search.elements.q, list = search.querySelector(".quick");
  let timer, asked = 0, active = -1;
  const close = () => { clearTimeout(timer); asked += 1; list.hidden = true; active = -1; };
  document.addEventListener("keydown", (e) => {
    const typing = e.target.closest("input, textarea, select, [contenteditable]");
    if ((e.key === "/" && !typing && !e.ctrlKey && !e.metaKey && !e.altKey) || (e.key === "k" && (e.metaKey || e.ctrlKey))) {
      e.preventDefault();
      input.focus();
      input.select();
    }
  });
  input.addEventListener("input", () => {
    close();
    const q = input.value.trim(), mine = asked;
    if (q.length < 2) return;
    timer = setTimeout(async () => {
      try {
        const reply = await fetch(`${search.action}?quick=1&q=${encodeURIComponent(q)}`);
        const html = reply.ok && !reply.redirected ? await reply.text() : "";
        if (mine !== asked || !html) return;
        list.innerHTML = html;
        list.hidden = false;
      } catch { /* Enter still opens the full results page. */ }
    }, 160);
  });
  input.addEventListener("keydown", (e) => {
    const rows = all("a", list);
    if (e.key === "Escape") close();
    else if (!list.hidden && (e.key === "ArrowDown" || e.key === "ArrowUp") && rows.length) {
      e.preventDefault();
      rows[active]?.removeAttribute("aria-selected");
      active = (active + (e.key === "ArrowDown" ? 1 : -1) + rows.length) % rows.length;
      rows[active].setAttribute("aria-selected", "true");
      rows[active].scrollIntoView({ block: "nearest" });
    } else if (e.key === "Enter" && !list.hidden && rows[active]) { e.preventDefault(); rows[active].click(); }
  });
  search.addEventListener("focusout", (e) => { if (!search.contains(e.relatedTarget)) close(); });
  list.addEventListener("pointerdown", (e) => e.preventDefault());
}

// Assistant panel. The conversation lives in this browser tab only, one per person, until sign-out.
const ask = document.querySelector("#ask");
all('form[action$="/logout/"]').forEach((f) => f.addEventListener("submit", () => sessionStorage.clear()));
if (ask) {
  const talk = ask.querySelector(".talk"), form = ask.querySelector("form"), box = form?.elements.question, key = ask.dataset.key;
  const intro = [...talk.childNodes];
  const saved = JSON.parse(sessionStorage.getItem(key) || "{}");
  let turns = saved.turns || [], busy = false, round = 0;
  const keep = () => sessionStorage.setItem(key, JSON.stringify({ turns: turns.slice(-30), open: !ask.hidden }));
  const show = (open) => { ask.classList.toggle("opening", open && ask.hidden); ask.hidden = !open; document.body.classList.toggle("asking", open); keep(); };
  const down = () => { talk.scrollTop = talk.scrollHeight; };
  const add = (className, text) => {
    const item = document.createElement("div");
    item.className = className;
    item.textContent = text;
    talk.append(item);
    return item;
  };
  const answer = (turn) => {
    const item = add("answer", ""), copy = document.createElement("button");
    item.innerHTML = turn.html;  // made by the server, which escapes everything
    copy.className = "small";
    copy.textContent = "Copy";
    copy.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(turn.text); copy.textContent = "Copied"; } catch { toast("Copying is not allowed here. Select the text instead.", "error"); }
    });
    item.append(copy);
    return item;
  };
  const send = async (question) => {
    question = question.trim();
    if (busy || !question) return;
    busy = true;
    const mine = round;
    if (!turns.length) talk.replaceChildren();
    const said = add("said", question), wait = add("waiting muted", "Looking through your data");
    down();
    let reply;
    try {
      const body = new URLSearchParams({ question, page: location.pathname, history: JSON.stringify(turns.slice(-10).map(({ role, text }) => ({ role, text }))) });
      const response = await fetch(ask.dataset.url, { method: "POST", body, headers: { "X-CSRFToken": ask.dataset.csrf } });
      reply = response.headers.get("Content-Type")?.includes("json") ? await response.json() : { error: "Please reload the page and sign in again." };
    } catch { reply = { error: "GL Desk did not answer. Is it still running?" }; }
    busy = false;
    if (mine !== round) return;  // cleared while waiting
    wait.remove();
    if (reply.error) {
      add("bad", reply.error);
      if (!box.value) box.value = question;
      down();
    } else {
      turns.push({ role: "user", text: question }, { role: "assistant", text: reply.text, html: reply.html });
      keep();
      answer(turns.at(-1));
      talk.scrollTop = said.offsetTop - talk.offsetTop - 12;  // read the answer from its start
    }
  };
  for (const turn of turns) if (turn.role === "user") add("said", turn.text); else answer(turn);
  if (turns.length) intro.forEach((n) => n.remove());
  if (saved.open && innerWidth >= 1180) { show(true); ask.classList.remove("opening"); down(); }
  all("[data-ask]").forEach((b) => b.addEventListener("click", () => {
    const question = b.dataset.ask;
    show(question ? true : ask.hidden);
    if (ask.hidden) return;
    down();
    if (question) send(question); else box?.focus();
  }));
  ask.querySelector("[data-ask-close]").addEventListener("click", () => { show(false); document.querySelector(".top [data-ask]").focus(); });
  ask.addEventListener("keydown", (e) => { if (e.key === "Escape") { show(false); document.querySelector(".top [data-ask]").focus(); } });
  ask.querySelector("[data-ask-clear]").addEventListener("click", () => { turns = []; round += 1; talk.replaceChildren(...intro); keep(); });
  all(".starters button", ask).forEach((b) => b.addEventListener("click", () => send(b.textContent)));
  form?.addEventListener("submit", (e) => {
    e.preventDefault();
    if (busy) return;
    const question = box.value;
    box.value = "";
    send(question);
  });
  box?.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); form.requestSubmit(); } });
}

// The date between the arrows opens the calendar of the browser.
all("[data-pick]").forEach((b) => {
  const input = b.nextElementSibling;
  b.addEventListener("click", () => { try { input.showPicker(); } catch { input.focus(); } });
  input.addEventListener("change", () => {
    if (!input.value || !input.checkValidity()) return;
    const query = new URLSearchParams(location.search);
    query.set("date", input.value);
    location.search = query;
  });
});

// Filters apply as soon as a choice changes.
all("form[data-auto]").forEach((form) => form.addEventListener("change", () => form.requestSubmit()));
all("[data-print]").forEach((b) => b.addEventListener("click", () => print()));
all("[data-copy]").forEach((b) => b.addEventListener("click", async () => {
  const input = b.previousElementSibling;
  input.select();
  try { await navigator.clipboard.writeText(input.value); } catch { document.execCommand("copy"); }
  b.textContent = "Copied";
}));

// Ask before anything that is hard to undo, and never send a form twice.
const dialog = document.querySelector("#confirm");
document.addEventListener("submit", (e) => {
  const form = e.target;
  if (form.method === "dialog") return;
  if (form.dataset.confirm && !form.dataset.sure) {
    e.preventDefault();
    dialog.querySelector("p").textContent = form.dataset.confirm;
    dialog.returnValue = "no";
    dialog.onclose = () => { if (dialog.returnValue === "yes") { form.dataset.sure = "1"; form.requestSubmit(e.submitter); } };
    dialog.showModal();
    return;
  }
  if (form.method !== "post") return;
  if (form.dataset.sent) { e.preventDefault(); return; }
  form.dataset.sent = "1";
  form.setAttribute("aria-busy", "true");
});
addEventListener("pageshow", () => all("form[data-sent]").forEach((f) => { delete f.dataset.sent; delete f.dataset.sure; f.removeAttribute("aria-busy"); }));

// Plan items: ask for a reason only when one is needed.
all("select[data-reason]").forEach((select) => {
  const reason = select.form.elements[select.dataset.reason];
  const show = () => {
    const needed = ["moved", "dropped"].includes(select.value);
    reason.hidden = !needed;
    reason.required = needed;
  };
  select.addEventListener("change", show);
  show();
});

// Lost reason: only shown for a lost stage.
all("select[name=stage]").forEach((stage) => {
  const reason = stage.form.elements.lost_reason;
  if (!reason) return;
  const show = () => { reason.closest(".field").hidden = !(stage.dataset.lost || "").split(",").includes(stage.value) && !reason.value && !reason.closest(".wrong"); };
  stage.addEventListener("change", show);
  show();
});

// Moving a start time keeps the length of the event.
const start = document.querySelector("#id_start"), end = document.querySelector("#id_end");
if (start && end) {
  let before = start.value;
  start.addEventListener("change", () => {
    const length = new Date(end.value) - new Date(before);
    if (start.value && length > 0) {
      const moved = new Date(new Date(start.value).getTime() + length);
      end.value = new Date(moved.getTime() - moved.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    }
    before = start.value;
  });
}

// Bulk actions on the leads table.
const bulk = document.querySelector("form[data-bulk]");
if (bulk?.querySelector(".bulk")) {
  const ticks = all("input[name=lead]", bulk), every = bulk.querySelector("[data-all]"), bar = bulk.querySelector(".bulk");
  const update = () => {
    const n = ticks.filter((t) => t.checked).length;
    bar.hidden = !n;
    bar.querySelector("[data-count]").textContent = n;
    every.checked = n === ticks.length;
    every.indeterminate = n > 0 && n < ticks.length;
  };
  every.addEventListener("change", () => { ticks.forEach((t) => { t.checked = every.checked; }); update(); });
  ticks.forEach((t) => t.addEventListener("change", update));
  update();
}

async function move(url, body, csrf) {
  try {
    const reply = await fetch(url, { method: "POST", body, headers: { "X-CSRFToken": csrf } });
    if (reply.ok) {
      const board = document.querySelector(".board");
      if (board) sessionStorage.setItem("board", board.scrollLeft);
      // On a lead, a reload could send a rejected form again or keep a stage asked for in the address. Elsewhere it keeps the place on the page.
      if (document.querySelector(".path")) location.replace(location.pathname); else location.reload();
    }
    else if (reply.status === 409) location.href = await reply.text();
    else toast(reply.status === 400 ? await reply.text() : "That could not be moved. Please reload and try again.", "error");
  } catch { toast("GL Desk did not answer. Is it still running?", "error"); }
}

// After a move, the board stays where it was scrolled to.
if (sessionStorage.getItem("board")) {
  document.querySelector(".board")?.scrollTo({ left: sessionStorage.getItem("board"), behavior: "instant" });
  sessionStorage.removeItem("board");
}

// Click a stage on a lead to move it there.
all("[data-stage]").forEach((b) => b.addEventListener("click", () => {
  const row = b.closest(".path");
  move(row.dataset.url, new URLSearchParams({ stage: b.dataset.stage }), row.dataset.csrf);
}));

// Drag and drop: calendar cards to a date, pipeline cards to a stage.
all("[data-drop]").forEach((board) => {
  let dragged;
  const zone = (e) => e.target.closest("[data-value]");
  const clear = () => all(".over", board).forEach((z) => z.classList.remove("over"));
  board.addEventListener("dragstart", (e) => { dragged = e.target.closest(".item"); dragged?.classList.add("dragging"); });
  board.addEventListener("dragend", () => { dragged?.classList.remove("dragging"); clear(); dragged = null; });
  board.addEventListener("dragover", (e) => { if (dragged && zone(e)) { e.preventDefault(); clear(); zone(e).classList.add("over"); } });
  board.addEventListener("drop", async (e) => {
    const target = zone(e), card = dragged;
    if (!card || !target) return;
    e.preventDefault();
    if (target.contains(card)) return;
    const body = new URLSearchParams({ [board.dataset.drop]: target.dataset.value });
    if (card.dataset.key) body.set("key", card.dataset.key);
    move(card.dataset.url || board.dataset.url, body, board.dataset.csrf);
  });
});

// Long lists become searchable. The real select stays in the form and keeps its value.
all("select").filter((s) => !s.multiple && s.options.length > 12 && !s.closest(".bulk")).forEach((select, n) => {
  const box = document.createElement("div"), input = document.createElement("input"), list = document.createElement("ul");
  const options = [...select.options].map((o) => ({ value: o.value, text: o.text }));
  const label = select.id && document.querySelector(`label[for="${select.id}"]`);
  const name = label ? label.textContent.replace("*", "").trim() : select.getAttribute("aria-label") || "Choose";
  let active = -1;
  box.className = "combo";
  list.id = `combo-${n}`;
  list.role = "listbox";
  list.hidden = true;
  list.setAttribute("aria-label", name);
  Object.assign(input, { type: "text", role: "combobox", autocomplete: "off", required: select.required });
  select.required = false;
  const show = () => {
    const chosen = select.selectedOptions[0]?.text || "";
    input.value = select.value ? chosen : "";
    input.placeholder = select.value ? "" : chosen;
  };
  show();
  input.setAttribute("aria-label", name);
  input.setAttribute("aria-controls", list.id);
  input.setAttribute("aria-expanded", "false");
  const close = () => {
    list.hidden = true;
    active = -1;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    show();
  };
  const pick = (value) => { select.value = value; close(); select.dispatchEvent(new Event("change", { bubbles: true })); };
  const mark = (i) => {
    const rows = [...list.children];
    rows[active]?.setAttribute("aria-selected", "false");
    active = Math.max(0, Math.min(i, rows.length - 1));
    if (!rows[active]) return;
    rows[active].setAttribute("aria-selected", "true");
    rows[active].scrollIntoView({ block: "nearest" });
    input.setAttribute("aria-activedescendant", rows[active].id);
  };
  const open = (query = "") => {
    const words = query.toLowerCase();
    list.replaceChildren(...options.filter((o) => o.text.toLowerCase().replaceAll("_", " ").includes(words)).slice(0, 80).map((o, i) => {
      const row = document.createElement("li");
      row.role = "option";
      row.id = `${list.id}-${i}`;
      row.textContent = o.text;
      row.dataset.value = o.value;
      return row;
    }));
    list.hidden = false;
    active = -1;
    input.setAttribute("aria-expanded", "true");
  };
  input.addEventListener("focus", () => { input.select(); open(); });
  input.addEventListener("input", () => { open(input.value); mark(0); });
  input.addEventListener("blur", close);
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); if (list.hidden) open(); mark(active + (e.key === "ArrowDown" ? 1 : -1)); }
    else if (e.key === "Enter" && !list.hidden) { e.preventDefault(); const row = list.children[active]; if (row) pick(row.dataset.value); }
    else if (e.key === "Escape" && !list.hidden) { e.stopPropagation(); close(); }
  });
  input.addEventListener("change", (e) => e.stopPropagation());
  list.addEventListener("pointerdown", (e) => { e.preventDefault(); const row = e.target.closest("li"); if (row) pick(row.dataset.value); });
  select.hidden = true;
  select.after(box);
  box.append(input, list);
  if (label) label.addEventListener("click", (e) => { e.preventDefault(); input.focus(); });
});

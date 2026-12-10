"use strict";

const $ = (id) => document.getElementById(id);
const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
};
const HOVER_DELAY_MS = 150;
const ALIGN_GIVE_UP_MS = 60000;
const PIN_MS = 1500;
const KEEP_MOUNTED = 4;          // pages kept in the document around the current one
const STORAGE_KEY = "parallel.view";

const state = {
  book: null,
  page: 0,
  views: new Map(),    // page number -> PageView in the document
  rows: new Map(),     // page number -> row element
  observer: null,
  session: 0,          // grows when the book changes; stale work stops
  pollTimer: null,
  pageRatio: 1.414,    // height / width, to estimate pages not yet loaded
  focusTimer: null,
  scrollTimer: null,
  pin: null,           // { page, until }: the page just jumped to, held while others load around it
  hover: null,         // { view, word, el } or { view, token }
  hoverTimer: null,
  notes: [],
  selection: null,     // { text, page }
  panel: null,
  marks: [],
  markTool: null,      // the tool in hand; null while just reading
  markDrag: null,
  markUndo: [],        // { before, after }
  markEditor: null,    // finishes the label being typed
  markColors: { fill: "#ffd400", line: "#e5383b" },
  markSize: 14,
};

const DEFAULT_VIEW = {
  fontSize: 17, family: "serif", lineHeight: 1.62, align: "left", indent: 0, gap: 1,
  column: 68, swap: false, leftPercent: 50, zoom: 100,
  autoSeconds: 90, autoPauseHover: false,
};
const view = { ...DEFAULT_VIEW, ...JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}") };
delete view.mode; // saved by versions that also had page-by-page reading

async function api(path, options) {
  const resp = await fetch(path, options);
  if (!resp.ok) {
    let detail = resp.statusText;
    try { detail = (await resp.json()).detail || detail; } catch { /* not JSON */ }
    throw new Error(detail);
  }
  return resp.json();
}
const sendJson = (method, path, body) => api(path, {
  method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
});
const postJson = (path, body) => sendJson("POST", path, body);
const bookUrl = (suffix) => `/api/books/${state.book.id}${suffix}`;

function showBanner(text) {
  $("banner").textContent = text || "";
  $("banner").hidden = !text;
}

let errorTimer = null;
// Shows an error for a while. The status poll would otherwise clear it within a second or two.
function showError(text) {
  $("banner").dataset.source = "upload";
  showBanner(text);
  clearTimeout(errorTimer);
  errorTimer = setTimeout(() => {
    delete $("banner").dataset.source;
    showBanner("");
  }, 8000);
}

/* ---------- reading settings ---------- */

const FONTS = {
  serif: 'Georgia, "Times New Roman", serif',
  sans: '"Segoe UI", system-ui, sans-serif',
  wide: 'Verdana, "Segoe UI", sans-serif',
};

function applyView() {
  const root = document.documentElement.style;
  root.setProperty("--font-size", `${view.fontSize}px`);
  root.setProperty("--line-height", view.lineHeight);
  root.setProperty("--reading-font", FONTS[view.family] || FONTS.serif);
  root.setProperty("--text-align", view.align);
  root.setProperty("--para-indent", `${view.indent}em`);
  root.setProperty("--para-gap", `${view.gap}em`);
  root.setProperty("--column", `${view.column}ch`);
  root.setProperty("--left-width", `${view.leftPercent}%`);
  root.setProperty("--sheet-zoom", `${view.zoom}%`);
  if (view.drawerWidth) root.setProperty("--drawer-width", `${view.drawerWidth}px`);
  $("reader").classList.toggle("zoomed", view.zoom > 100);
  $("reader").classList.toggle("swap", view.swap);
}

function setView(change) {
  Object.assign(view, change);
  localStorage.setItem(STORAGE_KEY, JSON.stringify(view));
  applyView();
}

/* ---------- library ---------- */

async function showLibrary() {
  setMarkTool(null);
  stopReader();
  state.book = null;
  document.body.classList.remove("original-only");
  history.replaceState(null, "", "#");
  $("reader").hidden = true;
  $("library").hidden = false;
  $("pager").hidden = true;
  $("tools").hidden = true;
  closePanel();
  hideSelbar();
  $("book-title").textContent = "";
  document.title = "Параллель";
  closeSidebar();
  const books = await api("/api/books");
  $("recent-wrap").hidden = books.length === 0;
  renderLibraryBooks(books);
  refreshReading();
}

function renderBooks(list, books) {
  list.replaceChildren(...books.map(bookItem));
}

const ICONS = {
  open: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 4h6v6"/><path d="M20 4l-9 9"/><path d="M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/></svg>',
  trash: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16"/><path d="M10 11v6M14 11v6"/><path d="M6 7l1 12a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1l1-12"/><path d="M9 7V4h6v3"/></svg>',
};

function iconButton(tag, icon, label, props = {}) {
  const node = el(tag, { className: "icon-btn", title: label, ...props });
  node.innerHTML = ICONS[icon];
  node.setAttribute("aria-label", label);
  return node;
}

function bookItem(book) {
  const page = book.last_page + 1;
  const percent = Math.round((page / book.page_count) * 100);

  const name = el("span", { className: "book-name", textContent: book.title, title: book.title });
  const fill = el("span");
  fill.style.width = `${percent}%`;
  const bar = el("span", { className: "book-progress" }, fill);
  const open = el("button", { className: "book-open" }, name, bar);
  open.addEventListener("click", () => {
    closeSidebar();
    if (state.book?.id !== book.id) openBook(book);
  });

  const info = el("span", { className: "book-info", textContent: `Стр. ${page} из ${book.page_count} · ${percent}%` });
  const shelf = el("select", { className: "shelf-select", title: "Полка" },
    ...SHELVES.map(([id, label]) => new Option(label, id, false, id === book.shelf)));
  shelf.dataset.shelf = book.shelf;
  shelf.setAttribute("aria-label", `Полка книги «${book.title}»`);
  shelf.addEventListener("change", async () => {
    shelf.dataset.shelf = shelf.value;
    try {
      await sendJson("PATCH", `/api/books/${book.id}`, { shelf: shelf.value });
      await refreshBookLists();
    } catch (err) {
      showError(err.message);
    }
  });
  // A second tab is how two books stay on screen side by side.
  const tab = iconButton("a", "open", `Открыть «${book.title}» в новой вкладке`, { href: `#${book.id}/${page}`, target: "_blank" });
  const remove = iconButton("button", "trash", `Удалить «${book.title}»`, { type: "button" });
  remove.classList.add("danger");
  remove.addEventListener("click", () => deleteBook(book));

  const item = el("li", { className: "book" }, open,
    el("div", { className: "book-foot" }, info, el("span", { className: "book-actions" }, shelf, tab, remove)));
  if (state.book?.id === book.id) {
    item.classList.add("current");
    open.setAttribute("aria-current", "true");
  }
  return item;
}

/* ---------- shelves ---------- */

const SHELVES = [["reading", "Читаю"], ["want", "Хочу прочитать"], ["paused", "Отложено"], ["readed", "Прочитано"]];
const SHELF_KEY = "parallel.shelf";

function currentShelf() {
  try { return localStorage.getItem(SHELF_KEY) || "reading"; } catch { return "reading"; }
}

function renderLibraryBooks(books) {
  const shelf = currentShelf();
  const tabs = SHELVES.map(([id, name]) => {
    const count = books.filter((b) => b.shelf === id).length;
    const tab = el("button", { type: "button", className: "shelf-tab" }, name, el("span", { className: "count", textContent: count }));
    tab.setAttribute("role", "tab");
    tab.setAttribute("aria-selected", String(id === shelf));
    tab.addEventListener("click", () => {
      try { localStorage.setItem(SHELF_KEY, id); } catch { /* remembered for this visit only */ }
      renderLibraryBooks(books);
    });
    return tab;
  });
  $("shelf-tabs").replaceChildren(...tabs);
  const onShelf = books.filter((b) => b.shelf === shelf);
  renderBooks($("recent"), onShelf);
  $("shelf-empty").hidden = onShelf.length > 0;
  $("shelf-empty").textContent = 
    shelf === "want"
      ? "Здесь пока пусто. Полку книги можно выбрать на её карточке."
      : shelf === "paused" 
        ? "Отложенных книг нет."
        : shelf === 'readed' 
          ? 'Прочитанных книг пока нет.'
          : 'Сейчас ничего не читается. Откройте книгу или выберите для неё полку «Читаю».';
}

function renderSidebarBooks(books) {
  const host = $("sidebar-books");
  host.replaceChildren();
  for (const [id, name] of SHELVES) {
    const onShelf = books.filter((b) => b.shelf === id);
    if (!onShelf.length) continue;
    const list = el("ul", { className: "books" });
    renderBooks(list, onShelf);
    host.append(el("h3", { className: "shelf-title", textContent: name }), list);
  }
  $("sidebar-empty").hidden = books.length > 0;
}

async function refreshBookLists() {
  const books = await api("/api/books");
  if (!$("library").hidden) {
    $("recent-wrap").hidden = books.length === 0;
    renderLibraryBooks(books);
  }
  if (sidebarOpen()) renderSidebarBooks(books);
}

async function deleteBook(book) {
  const sure = confirm(`Удалить «${book.title}»?\n\nУдалятся копия PDF в приложении, перевод, глоссарий, `
    + "заметки, закладки и пометки этой книги. Отменить это нельзя.\n\nПрочитанные страницы останутся в календаре "
    + "чтения, без названия книги. Ваш исходный PDF-файл на диске не трогается.");
  if (!sure) return;
  try {
    await api(`/api/books/${book.id}`, { method: "DELETE" });
    if (state.book?.id === book.id) await showLibrary();
    else await refreshBookLists();
    refreshReading();
  } catch (err) {
    showError(err.message);
  }
}

/* ---------- reading tracker: docs/reading-tracker.md ---------- */

const READ_AFTER_MS = 20000;     // on the page this long, with the tab in view, and it counts as read
const MONTHS = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];

// Under autoscroll a page is current for the time set per page: it counts after most of that time.
const AUTO_READ_SHARE = 0.8;
const AUTO_READ_MIN_MS = 12000;

function readAfterMs() {
  if (!auto.on) return READ_AFTER_MS;
  return Math.max(AUTO_READ_MIN_MS, Math.min(READ_AFTER_MS, view.autoSeconds * 1000 * AUTO_READ_SHARE));
}

function scheduleRead() {
  clearTimeout(state.readTimer);
  if (!state.book || document.hidden) return;
  const book = state.book.id;
  const page = state.page;
  if (state.readPage !== `${book}:${page}`) {
    state.readPage = `${book}:${page}`;
    state.readSince = Date.now();
  }
  state.readTimer = setTimeout(async () => {
    if (document.hidden || state.book?.id !== book || state.page !== page) return;
    try {
      const summary = await postJson("/api/reading", { book, page });
      state.book.shelf = "reading";
      updateStreak(summary);
    } catch { /* counted next time */ }
  }, Math.max(readAfterMs() - (Date.now() - state.readSince), 0));
}
document.addEventListener("visibilitychange", () => {
  state.readPage = null; // counted again from when the tab is back in view
  scheduleRead();
});

async function refreshReading() {
  try {
    const summary = await api("/api/reading");
    updateStreak(summary);
    if (!$("library").hidden) renderTracker(summary);
  } catch { /* the status bar already says when the app is unreachable */ }
}
setInterval(refreshReading, 60000); // a new day starts while the tab is open

function updateStreak(s) {
  const button = $("streak");
  button.hidden = false;
  $("streak-count").textContent = s.streak;
  button.classList.toggle("lit", s.today >= s.goal);
  const left = Math.max(s.goal - s.today, 0);
  button.title = `Сегодня ${s.today} из ${s.goal} стр.${left ? ` (ещё ${left} до засчитанного дня)` : ", день засчитан"}. `
    + `Серия ${s.streak} дн., лучшая ${s.best} дн.`;
  button.setAttribute("aria-label", `Серия чтения: ${s.streak} дн. ${button.title}`);
}

const isoDate = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const parseDate = (iso) => { const [y, m, d] = iso.split("-").map(Number); return new Date(y, m - 1, d); };

function heatLevel(pages, levels) {
  let level = 0;
  levels.forEach((min, n) => { if (pages >= min) level = n + 1; });
  return level;
}

function plural(n, one, few, many) {
  const tens = n % 100;
  const units = n % 10;
  if (tens >= 11 && tens <= 14) return many;
  if (units === 1) return one;
  if (units >= 2 && units <= 4) return few;
  return many;
}

function renderTracker(s) {
  const host = $("tracker");
  host.hidden = false;
  const tile = (value, label) => el("div", { className: "stat" },
    el("strong", { textContent: value }), el("span", { textContent: label }));
  const stats = el("div", { className: "stats" },
    tile(`${s.today} / ${s.goal}`, "страниц сегодня"),
    tile(String(s.streak), `${plural(s.streak, "день", "дня", "дней")} подряд`),
    tile(String(s.best), "лучшая серия"),
    tile(String(s.active_days), `${plural(s.active_days, "день", "дня", "дней")} за год`),
    tile(String(s.total_pages), "страниц за год"));

  // Weeks from Monday, the last column ends with today.
  const today = parseDate(s.date);
  const weekday = (today.getDay() + 6) % 7;
  const start = new Date(today);
  start.setDate(today.getDate() - weekday - 52 * 7);
  const grid = el("div", { className: "heat-grid" });
  const months = el("div", { className: "heat-months" });
  let column = 0;
  let lastMonth = -1;
  for (const day = new Date(start); day <= today; day.setDate(day.getDate() + 1)) {
    const row = (day.getDay() + 6) % 7;
    if (row === 0) {
      column += 1;
      const firstOfMonth = new Date(day);
      for (let i = 0; i < 7; i++) {
        if (firstOfMonth.getDate() === 1 || column === 1) break;
        firstOfMonth.setDate(firstOfMonth.getDate() + 1);
      }
      if (firstOfMonth.getMonth() !== lastMonth && (firstOfMonth.getDate() <= 7 || column === 1)) {
        lastMonth = firstOfMonth.getMonth();
        // The year's first, partial month gives way when the next one starts right after it.
        const previous = months.lastElementChild;
        if (previous && column - Number(previous.style.gridColumn) < 3) previous.remove();
        const label = el("span", { textContent: MONTHS[lastMonth] });
        label.style.gridColumn = String(column);
        months.append(label);
      }
    }
    const iso = isoDate(day);
    const pages = s.days[iso] || 0;
    const cell = el("span", { className: `heat l${heatLevel(pages, s.levels)}` });
    cell.style.gridColumn = String(column || 1);
    cell.style.gridRow = String(row + 1);
    if (iso === s.date) cell.classList.add("today");
    const when = day.toLocaleDateString("ru-RU", { day: "numeric", month: "long", year: "numeric" });
    cell.title = `${when}: ${pages} ${plural(pages, "страница", "страницы", "страниц")}`
      + (pages > 0 && pages < s.goal ? ` (день засчитывается от ${s.goal})` : "");
    grid.append(cell);
  }
  const days = el("div", { className: "heat-days" },
    ...["Пн", "", "Ср", "", "Пт", "", ""].map((d) => el("span", { textContent: d })));
  const legend = el("div", { className: "heat-legend" }, el("span", { textContent: "Меньше" }),
    ...[0, 1, 2, 3, 4].map((n) => {
      const swatch = el("span", { className: `heat l${n}` });
      swatch.title = n === 0 ? `меньше ${s.levels[0]} стр.` : `от ${s.levels[n - 1]} стр.`;
      return swatch;
    }),
    el("span", { textContent: "Больше" }));
  const calendar = el("div", { className: "heat" + "map" },
    el("div", { className: "heat-body" }, el("span"), months, days, grid), legend);

  const history = el("ol", { className: "reading-history" });
  for (const day of s.history) {
    const when = parseDate(day.date).toLocaleDateString("ru-RU", { weekday: "short", day: "numeric", month: "long" });
    const books = day.books.map((b) => `${b.title || "Удалённая книга"} — ${b.pages}`).join(" · ");
    const item = el("li", {},
      el("span", { className: "when", textContent: when }),
      el("span", { className: `pages${day.pages >= s.goal ? " counted" : ""}`, textContent: `${day.pages} стр.` }),
      el("span", { className: "which", textContent: books }));
    history.append(item);
  }
  host.replaceChildren(el("h2", { textContent: "Чтение" }), stats, calendar,
    el("h2", { textContent: "История" }),
    s.history.length ? history : el("p", { className: "gloss-hint", textContent: `Пока пусто. Страница засчитывается, если пробыть на ней ${READ_AFTER_MS / 1000} секунд, а день — от ${s.goal} страниц.` }));
}

/* ---------- side menu ---------- */

function sidebarOpen() {
  return $("sidebar").classList.contains("open");
}

async function openSidebar() {
  $("sidebar").classList.add("open");
  $("scrim").hidden = false;
  $("menu-btn").setAttribute("aria-expanded", "true");
  $("sidebar-close").focus();
  try {
    // Always ask the server: another tab may have moved on in any of these books.
    renderSidebarBooks(await api("/api/books"));
  } catch (err) {
    showError(err.message);
  }
}

function closeSidebar() {
  const wasOpen = sidebarOpen();
  $("sidebar").classList.remove("open");
  $("scrim").hidden = true;
  $("menu-btn").setAttribute("aria-expanded", "false");
  if (wasOpen) $("menu-btn").focus();
}

/* ---------- opening books ---------- */

async function uploadFile(file, mode) {
  const zones = [$("drop"), $("add-book")];
  zones.forEach((zone) => zone.classList.add("loading"));
  try {
    const form = new FormData();
    form.append("file", file);
    form.append("mode", mode);
    const book = await api("/api/books", { method: "POST", body: form });
    closeSidebar();
    openBook(book);
  } catch (err) {
    showError(err.message);
  } finally {
    zones.forEach((zone) => zone.classList.remove("loading"));
  }
}

/* The mode is chosen once, before the file is sent: it decides what the app does with the book. */
let pendingUpload = null;
function askBookMode(file) {
  pendingUpload = file;
  $("mode-modal").hidden = false;
  $("mode-modal").querySelector(".mode-option")?.focus();
}
function closeModeDialog() {
  pendingUpload = null;
  $("mode-modal").hidden = true;
}
$("mode-cancel").addEventListener("click", closeModeDialog);
$("mode-modal").addEventListener("click", (event) => {
  if (event.target === $("mode-modal")) closeModeDialog();
});
for (const option of $("mode-modal").querySelectorAll(".mode-option")) {
  option.addEventListener("click", () => {
    const file = pendingUpload;
    closeModeDialog();
    if (file) uploadFile(file, option.dataset.mode);
  });
}
// While the dialog is open, Escape belongs to it and not to the panels under it.
document.addEventListener("keydown", (event) => {
  if ($("mode-modal").hidden) return;
  if (event.key === "Escape") { event.stopPropagation(); closeModeDialog(); }
}, true);

function openBook(book) {
  closePanel();
  hideSelbar();
  state.book = book;
  state.page = book.last_page;
  document.body.classList.toggle("original-only", book.mode === "original");
  $("library").hidden = true;
  $("reader").hidden = false;
  $("pager").hidden = false;
  $("tools").hidden = false;
  $("book-title").textContent = book.title;
  $("book-title").title = book.title;
  document.title = `${book.title} · Параллель`;
  $("page-total").textContent = `из ${book.page_count}`;
  $("page-number").max = book.page_count;
  api(bookUrl("/toc")).then((toc) => { $("toc-btn").hidden = toc.length === 0; }).catch(() => {});
  setMarkTool(null);
  loadNotes();
  loadMarks();
  buildReader();
  scheduleRead();
}

/* ---------- one page on screen ---------- */

class PageView {
  constructor(page, row) {
    this.page = page;
    this.row = row;
    this.data = null;
    this.complete = false;
    this.rendered = new Map();
    this.wordEls = new Map();
    this.tokenEls = new Map();
    this.wordInfo = new Map();
    this.tokenLink = new Map();
    this.alignPending = new Map();

    this.imageUrl = bookUrl(`/pages/${page}/image?scale=2`);
    this.words = el("div", { className: "words" });
    const img = el("img", { src: this.imageUrl, alt: `Страница ${page + 1}`, draggable: false, loading: "lazy" });
    img.addEventListener("load", holdPin);
    this.marks = svgEl("svg", { class: "marks" });
    this.leftCell = el("section", { className: "left-cell" }, el("div", { className: "sheet" }, img, this.words, this.marks));
    this.leftCell.setAttribute("aria-label", `Оригинал, страница ${page + 1}`);

    this.note = el("span", { className: "note" });
    const again = el("button", { className: "ghost small", textContent: "Перевести заново" });
    again.addEventListener("click", () => this.retranslate());
    this.translation = el("article", { className: "translation" });
    this.rightCell = el("section", { className: "right-cell" },
      el("div", { className: "right-head" }, this.note, again), this.translation);
    this.rightCell.setAttribute("aria-label", `Перевод, страница ${page + 1}`);
    row.replaceChildren(this.leftCell, this.rightCell);
    row.style.minHeight = "";
  }

  async load() {
    const session = state.session;
    const data = await api(bookUrl(`/pages/${this.page}`));
    if (session === state.session && state.views.get(this.page) === this) this.render(data);
  }

  render(data) {
    const first = this.data === null;
    this.data = data;
    state.pageRatio = data.height / data.width;
    if (first) {
      this.renderWords();
      this.renderMarks();
    }

    if (state.book?.mode === "original") {
      // The original is all there is to show: no translation, no links, nothing to wait for.
      this.complete = true;
      this.note.textContent = "";
      return;
    }

    if (data.paragraphs.length === 0) {
      this.rendered.clear();
      this.translation.replaceChildren(el("p", { className: "empty", textContent: "На этой странице нет текста для перевода." }));
      this.note.textContent = "";
      this.complete = true;
      return;
    }

    let changed = false;
    for (const para of data.paragraphs) {
      if (para.links != null || !para.tokens) this.alignPending.delete(para.id);
      const signature = paragraphSignature(para);
      if (this.rendered.get(para.id) === signature) continue;
      this.rendered.set(para.id, signature);
      changed = true;
      const node = para.kind === "text" ? this.renderProse(para) : this.renderAsIs(para);
      const existing = this.translation.querySelector(`[data-para="${para.id}"]`);
      if (existing) existing.replaceWith(node);
      else this.translation.append(node);
      this.indexLinks(para);
    }
    for (const [id, since] of this.alignPending) {
      if (Date.now() - since > ALIGN_GIVE_UP_MS) this.alignPending.delete(id);
    }
    // A figure's labels are translated after the text of its page: keep asking until they come.
    this.complete = this.alignPending.size === 0
      && data.paragraphs.every((p) => p.kind !== "text" || p.failed || p.tokens)
      && data.paragraphs.every((p) => p.kind !== "figure" || (p.labels || []).every((l) => l.ru));
    this.note.textContent = this.noteText();
    // New links may have arrived for what the mouse is resting on.
    if (changed && state.hover?.view === this) showHover();
    holdPin();
  }

  noteText() {
    const data = this.data;
    const prose = data.paragraphs.filter((p) => p.kind === "text");
    const translated = prose.filter((p) => p.tokens).length;
    const parts = [];
    if (data.source === "ocr") parts.push("Скан: текст распознан, подсветка приблизительная");
    if (data.reference) parts.push("Оглавление или указатель: показано без перевода");
    if (translated < prose.length) parts.push(`Переведено абзацев: ${translated} из ${prose.length}`);
    else if (this.alignPending.size) parts.push("Сопоставляю слова для подсветки…");
    else if (prose.some((p) => p.stale)) {
      parts.push("Абзацы с изменёнными терминами обновятся в фоне после перехода на другую страницу");
    }
    return parts.join(" · ");
  }

  renderWords() {
    const fragment = document.createDocumentFragment();
    for (const para of this.data.paragraphs) {
      for (const id of para.words) {
        this.wordInfo.set(id, { para: para.id, link: null });
        const els = [];
        const word = this.data.words[id];
        word.boxes.forEach(([x0, y0, x1, y1], part) => {
          // The word's text is invisible but real, so the original can be selected and copied.
          const span = el("span", { className: "w", textContent: part === 0 ? `${word.t} ` : "" });
          span.dataset.word = id;
          span.style.left = `${x0 * 100}%`;
          span.style.top = `${y0 * 100}%`;
          span.style.width = `${(x1 - x0) * 100}%`;
          span.style.height = `${(y1 - y0) * 100}%`;
          span.style.fontSize = `${(y1 - y0) * 82}cqh`;
          els.push(span);
          fragment.append(span);
        });
        this.wordEls.set(id, els);
      }
    }
    this.words.replaceChildren(fragment);
  }

  renderMarks() {
    if (!this.data) return;
    const { width, height } = this.data;
    this.marks.setAttribute("viewBox", `0 0 ${width} ${height}`);
    this.marks.replaceChildren(...state.marks.filter((m) => m.page === this.page).map((m) => drawMark(m, width, height)));
  }

  /* Code, formulas, figures and page references stay as they are in the book. */
  renderAsIs(para) {
    let node;
    if (para.kind === "code") {
      node = el("pre", { className: "para code", textContent: para.text });
    } else if (para.kind === "math" || para.kind === "table") {
      const boxes = para.words.flatMap((id) => this.data.words[id].boxes);
      node = this.crop(para.kind === "table" ? "figure" : "math", boxes, para.text);
    } else if (para.kind === "figure") {
      node = this.crop("figure", [para.box], "Рисунок из книги", para.labels || []);
    } else {
      node = el("p", { className: "para plain", textContent: para.text });
    }
    node.dataset.para = para.id;
    return node;
  }

  /* This area of the page image itself: a fraction makes no sense as three lines of text. */
  crop(kind, boxes, label, labels = []) {
    const pad = 0.004;
    const x0 = Math.max(Math.min(...boxes.map((b) => b[0])) - pad, 0);
    const y0 = Math.max(Math.min(...boxes.map((b) => b[1])) - pad, 0);
    const x1 = Math.min(Math.max(...boxes.map((b) => b[2])) + pad, 1);
    const y1 = Math.min(Math.max(...boxes.map((b) => b[3])) + pad, 1);
    const width = x1 - x0;
    const ratio = this.data.height / this.data.width;
    const img = el("img", { alt: "", src: this.imageUrl });
    img.style.width = `${100 / width}%`;
    img.style.left = `${(-x0 / width) * 100}%`;
    img.style.top = `${(-y0 / (y1 - y0)) * 100}%`;
    const crop = el("div", { className: "crop" }, img);
    crop.style.width = `${Math.round(width * this.data.width * 1.45)}px`;
    crop.style.aspectRatio = `${width} / ${(y1 - y0) * ratio}`;
    // The figure's own labels in Russian, each over its English original. Pointing at the
    // figure shows it as printed.
    const translated = labels.filter((l) => l.ru && l.ru !== l.text);
    for (const l of translated) {
      const [lx0, ly0, lx1, ly1] = l.box;
      const fontPt = ((ly1 - ly0) * this.data.height) / l.lines / 1.18;
      const span = el("span", { className: "fig-label", textContent: l.ru, title: l.text });
      span.style.left = `${((lx0 - x0) / width) * 100}%`;
      span.style.top = `${((ly0 - y0) / (y1 - y0)) * 100}%`;
      span.style.minWidth = `${((lx1 - lx0) / width) * 100}%`;
      span.style.minHeight = `${((ly1 - ly0) / (y1 - y0)) * 100}%`; // the English must not show under a shorter line
      span.style.maxWidth = `${Math.max(((lx1 - lx0) / width) * 100 * 1.6, 18)}%`;
      span.style.fontSize = `${(fontPt / (width * this.data.width)) * 100}cqw`;
      crop.append(span);
    }
    if (translated.length) {
      crop.classList.add("labelled");
      crop.title = "Наведите, чтобы увидеть рисунок как в книге";
    }
    const frame = el("div", { className: `para ${kind}` }, crop);
    frame.setAttribute("role", "img");
    frame.setAttribute("aria-label", label);
    return frame;
  }

  renderProse(para) {
    const node = el("p", { className: "para" });
    node.dataset.para = para.id;
    if (para.joined) {
      node.classList.add("joined");
      node.textContent = para.tokens.map((t) => t.t).join("");
      // Its translation is right above it on this page, so a remark would only be noise.
      const first = this.data.paragraphs.find((p) => p.kind !== "figure");
      node.hidden = first?.id !== para.id;
    } else if (para.tokens) {
      const text = para.tokens.map((t) => t.t).join("");
      node.classList.add("prose");
      if (para.tokens.filter((t) => t.i !== undefined).length <= 10 && !/[.!?:;…»"”)}=]$/.test(text.trim()) && !text.includes("=")) {
        node.classList.add("heading");
      }
      if (para.continued) {
        const mark = el("span", { className: "continued-mark", textContent: "↑", title: "Начало этого предложения переведено на предыдущей странице" });
        node.append(mark);
      }
      for (const token of para.tokens) {
        if (token.i === undefined) {
          node.append(token.t);
          continue;
        }
        const span = el("span", { className: "t", textContent: token.t });
        span.dataset.key = `${para.id}:${token.i}`;
        node.append(span);
        this.tokenEls.set(span.dataset.key, span);
      }
    } else if (para.failed) {
      node.classList.add("failed");
      node.textContent = "Этот абзац перевести не удалось. Нажмите «Перевести заново».";
    } else if (para.partial) {
      node.classList.add("partial", "prose");
      node.textContent = para.partial;
    } else {
      node.classList.add("pending");
      node.textContent = "Ожидает перевода…";
    }
    return node;
  }

  indexLinks(para) {
    if (!para.links) return;
    for (const [src, tgt] of para.links) {
      const link = { src, tgt: tgt.map((i) => `${para.id}:${i}`) };
      for (const id of src) {
        const info = this.wordInfo.get(id);
        if (info) info.link = link;
      }
      for (const key of link.tgt) this.tokenLink.set(key, link);
    }
  }

  async retranslate() {
    try {
      await api(bookUrl(`/pages/${this.page}/retranslate`), { method: "POST" });
      this.reset();
      this.load();
      schedulePoll(300);
    } catch (err) {
      showBanner(err.message);
    }
  }

  reset() {
    this.data = null;
    this.complete = false;
    this.rendered.clear();
    this.wordEls.clear();
    this.tokenEls.clear();
    this.wordInfo.clear();
    this.tokenLink.clear();
    this.alignPending.clear();
    this.translation.replaceChildren();
    this.words.replaceChildren();
    this.note.textContent = "";
  }
}

function paragraphSignature(p) {
  if (p.kind === "figure") return `figure:${(p.labels || []).filter((l) => l.ru).length}`;
  if (p.kind !== "text") return `${p.kind}:${(p.text || "").length}`;
  if (p.tokens) return `t${p.tokens.length}:${p.links ? p.links.length : "-"}`;
  if (p.failed) return "failed";
  return `p${(p.partial || "").length}`;
}

/* ---------- the reader: all pages in one scroll ---------- */

function stopReader() {
  stopAuto();
  state.session += 1;
  clearTimeout(state.pollTimer);
  clearTimeout(state.focusTimer);
  clearTimeout(state.hoverTimer);
  state.pin = null;
  state.observer?.disconnect();
  state.observer = null;
  state.views.clear();
  state.rows.clear();
  state.hover = null;
  clearHighlight();
  $("scroller").replaceChildren();
}

function buildReader() {
  stopReader();
  applyView();
  buildRows();
  setCurrentPage(state.page, true);
  schedulePoll(0);
}

function estimatedRowHeight() {
  const available = $("scroller").clientWidth;
  // Without a translation the original takes one centred column, capped by its stylesheet.
  const width = state.book?.mode === "original"
    ? Math.min(available - 36, 1100) * (view.zoom / 100)
    : available * (view.leftPercent / 100) * (view.zoom / 100);
  return Math.round(width * state.pageRatio) + 28;
}

function buildRows() {
  const scroller = $("scroller");
  const height = estimatedRowHeight();
  const fragment = document.createDocumentFragment();
  for (let page = 0; page < state.book.page_count; page += 1) {
    const row = el("div", { className: "row" });
    row.dataset.page = page;
    row.style.minHeight = `${height}px`;
    state.rows.set(page, row);
    fragment.append(row);
  }
  scroller.append(fragment);
  state.observer = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (entry.isIntersecting) mountRow(Number(entry.target.dataset.page));
    }
  }, { root: scroller, rootMargin: "1200px 0px" });
  state.rows.forEach((row) => state.observer.observe(row));
  state.rows.get(state.page).scrollIntoView();
  mountRow(state.page);
}

function mountRow(page) {
  if (state.views.has(page)) return;
  const newView = new PageView(page, state.rows.get(page));
  state.views.set(page, newView);
  newView.load().catch(() => {});
  schedulePoll(400);
}

/* Pages far from the reader leave the document, keeping their height so nothing jumps. */
function unmountFarRows() {
  for (const [page, pageView] of state.views) {
    if (Math.abs(page - state.page) <= KEEP_MOUNTED) continue;
    const row = pageView.row;
    row.style.minHeight = `${row.offsetHeight}px`;
    row.replaceChildren();
    if (state.hover?.view === pageView) state.hover = null;
    state.views.delete(page);
  }
}

/* What the reader is on: updates the controls now and tells the server shortly after. */
function setCurrentPage(page, immediate = false) {
  state.page = page;
  state.book.last_page = page;
  history.replaceState(null, "", `#${state.book.id}/${page + 1}`);
  $("page-number").value = page + 1;
  $("prev").disabled = page === 0;
  $("next").disabled = page === state.book.page_count - 1;
  updateBookmarkButton();
  if (state.panel === "toc") renderToc();
  clearTimeout(state.focusTimer);
  const send = () => postJson(bookUrl("/focus"), { page }).catch((e) => showBanner(e.message));
  if (immediate) send();
  else state.focusTimer = setTimeout(send, 400);
  scheduleRead();
}

function goTo(page) {
  if (!state.book) return;
  page = Math.min(Math.max(page, 0), state.book.page_count - 1);
  hideSelbar();
  clearHighlight();
  state.hover = null;
  state.pin = { page, until: Date.now() + PIN_MS };
  state.rows.get(page)?.scrollIntoView();
  mountRow(page);
  setCurrentPage(page, true);
  unmountFarRows();
}

/* Pages above the one jumped to load after the jump and change height, which would carry the
   reader away from it. Until they settle, the jump is repeated. Touching the wheel ends this. */
function holdPin() {
  const pin = state.pin;
  if (!pin) return;
  if (Date.now() > pin.until) {
    state.pin = null;
    return;
  }
  state.rows.get(pin.page)?.scrollIntoView();
}

function pageInView() {
  const scroller = $("scroller").getBoundingClientRect();
  const middle = scroller.top + scroller.height / 2;
  for (const [page, row] of state.rows) {
    if (!state.views.has(page)) continue;
    const rect = row.getBoundingClientRect();
    if (rect.top <= middle && rect.bottom >= middle) return page;
  }
  return null;
}

$("scroller").addEventListener("scroll", () => {
  if (!state.book) return;
  hideSelbar();
  clearTimeout(state.scrollTimer);
  state.scrollTimer = setTimeout(() => {
    if (state.pin && Date.now() <= state.pin.until) return;
    state.pin = null;
    const page = pageInView();
    if (page !== null && page !== state.page) {
      setCurrentPage(page);
      unmountFarRows();
    }
  }, 120);
}, { passive: true });

function schedulePoll(delay) {
  clearTimeout(state.pollTimer);
  state.pollTimer = setTimeout(poll, delay);
}

let polling = false;
async function poll() {
  if (polling || !state.book) return;
  polling = true;
  const session = state.session;
  try {
    await Promise.all([...state.views.values()]
      .filter((v) => !v.data || !v.complete || Math.abs(v.page - state.page) <= 1)
      .map((v) => v.load()));
  } catch (err) {
    showBanner(err.message);
  } finally {
    polling = false;
  }
  if (session === state.session) {
    const busy = [...state.views.values()].some((v) => !v.complete && Math.abs(v.page - state.page) <= 2);
    schedulePoll(busy ? 500 : 3000);
  } else if (state.book) {
    schedulePoll(0);
  }
}

/* ---------- hover highlight ---------- */

let lit = [];
function clearHighlight() {
  for (const [node, cls] of lit) node.classList.remove(cls);
  lit = [];
  $("tip").hidden = true;
}
function light(node, cls) {
  node.classList.add(cls);
  lit.push([node, cls]);
}

function highlightLink(pageView, link) {
  for (const id of link.src) for (const node of pageView.wordEls.get(id) || []) light(node, "hl");
  for (const key of link.tgt) {
    const node = pageView.tokenEls.get(key);
    if (node) light(node, "hl");
  }
}

function showTip(text, anchor) {
  const tip = $("tip");
  tip.textContent = text;
  tip.hidden = false;
  const rect = anchor.getBoundingClientRect();
  const size = tip.getBoundingClientRect();
  const left = Math.min(Math.max(rect.left, 6), innerWidth - size.width - 6);
  const top = rect.top - size.height - 6;
  tip.style.left = `${left}px`;
  tip.style.top = `${top > 50 ? top : rect.bottom + 6}px`;
}

/* Word links are made only for the paragraph under the mouse, on the first visit to it. */
function requestLinks(pageView, paraId) {
  if (state.book?.mode === "original") return; // no translation to line the words up with
  clearTimeout(state.hoverTimer);
  const para = pageView.data?.paragraphs.find((p) => p.id === paraId);
  if (!para || para.kind !== "text" || !para.tokens || para.links != null || pageView.alignPending.has(paraId)) return;
  const session = state.session;
  // A short wait, so that a mouse crossing a paragraph on its way elsewhere asks for nothing.
  state.hoverTimer = setTimeout(async () => {
    try {
      // The server makes links for the page in focus, which is this one once the mouse is on it.
      if (pageView.page !== state.page) setCurrentPage(pageView.page, true);
      const { pending } = await api(bookUrl(`/pages/${pageView.page}/paragraphs/${paraId}/align`), { method: "POST" });
      if (!pending || session !== state.session) return;
      pageView.alignPending.set(paraId, Date.now());
      pageView.complete = false;
      if (state.hover?.view === pageView) showHover();
      schedulePoll(300);
    } catch (err) {
      showBanner(err.message);
    }
  }, HOVER_DELAY_MS);
}

function showHover() {
  clearHighlight();
  const hover = state.hover;
  if (!hover) return;
  if (hover.word !== undefined) showWordHover(hover.view, hover.word, hover.el);
  else showTokenHover(hover.view, hover.token);
}

function showWordHover(pageView, wordId, target) {
  const info = pageView.wordInfo.get(wordId);
  if (!info) return;
  const paragraph = pageView.translation.querySelector(`[data-para="${info.para}"]`);
  if (paragraph) light(paragraph, "current");
  if (info.link) {
    highlightLink(pageView, info.link);
    const tokens = info.link.tgt.map((k) => pageView.tokenEls.get(k)).filter(Boolean);
    tokens.sort((x, y) => (x.compareDocumentPosition(y) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1));
    if (tokens.length) {
      showTip(tokens.map((t) => t.textContent).join(" "), target);
    }
    return;
  }
  for (const node of pageView.wordEls.get(wordId) || []) light(node, "soft");
  if (pageView.alignPending.has(info.para)) showTip("Сопоставляю…", target);
  else requestLinks(pageView, info.para);
}

function showTokenHover(pageView, key) {
  const token = pageView.tokenEls.get(key);
  if (!token) return;
  const link = pageView.tokenLink.get(key);
  if (link) {
    highlightLink(pageView, link);
    const first = (pageView.wordEls.get(link.src[0]) || [])[0];
    if (first) {
      showTip(link.src.map((id) => pageView.data.words[id].t).join(" "), token);
    }
    return;
  }
  const paraId = Number(key.split(":")[0]);
  if (pageView.alignPending.has(paraId)) showTip("Сопоставляю…", token);
  else requestLinks(pageView, paraId);
}

$("scroller").addEventListener("mouseover", (event) => {
  if (event.buttons) return; // selecting text: no highlights under the drag
  const row = event.target.closest(".row");
  const pageView = row && state.views.get(Number(row.dataset.page));
  const word = event.target.closest(".w");
  const token = event.target.closest(".t");
  if (pageView && word) state.hover = { view: pageView, word: Number(word.dataset.word), el: word };
  else if (pageView && token) state.hover = { view: pageView, token: token.dataset.key };
  else state.hover = null;
  clearTimeout(state.hoverTimer);
  showHover();
});
for (const type of ["wheel", "touchmove", "pointerdown"]) {
  $("reader").addEventListener(type, () => { state.pin = null; }, { passive: true });
}
$("scroller").addEventListener("mouseleave", () => {
  state.hover = null;
  clearTimeout(state.hoverTimer);
  clearHighlight();
});

/* ---------- selected text ---------- */

function hideSelbar() {
  $("selbar").hidden = true;
}

document.addEventListener("mouseup", (event) => {
  if (event.target.closest?.("#selbar")) return;
  setTimeout(() => {
    const selection = getSelection();
    const text = selection.toString().replace(/\s+/g, " ").trim();
    const anchor = selection.anchorNode?.parentElement;
    const row = anchor?.closest?.(".row");
    if (text.length < 2 || !row) {
      hideSelbar();
      return;
    }
    state.selection = { text, page: Number(row.dataset.page) };
    // Marks are drawn on the original only.
    $("sel-mark").hidden = $("sel-underline").hidden = !anchor.closest(".left-cell");
    clearHighlight();
    const rect = selection.getRangeAt(0).getBoundingClientRect();
    const bar = $("selbar");
    bar.hidden = false;
    const size = bar.getBoundingClientRect();
    bar.style.left = `${Math.min(Math.max(event.clientX - size.width / 2, 6), innerWidth - size.width - 6)}px`;
    bar.style.top = `${Math.max(rect.top - size.height - 6, 50)}px`;
  }, 0);
});
// The bar must not take the selection away when pressed.
$("selbar").addEventListener("mousedown", (event) => event.preventDefault());
$("sel-ask").addEventListener("click", () => {
  hideSelbar();
  openPanel("ask", state.selection);
});
$("sel-note").addEventListener("click", () => {
  hideSelbar();
  openPanel("notes", state.selection);
});

/* ---------- side panel ---------- */

function textNode(text) {
  return el("p", { textContent: text });
}
function addSection(host, title, ...nodes) {
  host.append(el("h3", { textContent: title }), ...nodes);
}

const PANELS = {
  toc: { title: "Главы", render: renderToc },
  notes: { title: "Закладки и заметки", render: renderNotes },
  ask: { title: "Чат по книге", render: renderAsk },
  context: { title: "Что приложение знает о книге", render: renderContext },
  view: { title: "Вид", render: renderViewPanel },
};

function openPanel(name, arg) {
  // A second press on the same button closes the panel; opening with a selection never does.
  if (state.panel === name && !arg) {
    closePanel();
    return;
  }
  state.panel = name;
  $("drawer").hidden = false;
  $("drawer").classList.toggle("chat-mode", name === "ask");
  $("drawer-title").textContent = PANELS[name].title;
  $("drawer-body").replaceChildren();
  Promise.resolve(PANELS[name].render(arg)).catch((e) => showError(e.message));
}

function closePanel() {
  state.panel = null;
  $("drawer").hidden = true;
}

/* ----- chapters ----- */

let tocCache = { book: null, items: [] };
async function renderToc() {
  if (tocCache.book !== state.book.id) {
    tocCache = { book: state.book.id, items: await api(bookUrl("/toc")) };
  }
  if (state.panel !== "toc") return;
  const { items } = tocCache;
  let current = -1;
  items.forEach((item, i) => { if (item.page <= state.page) current = i; });
  const scrollPosition = $("drawer-body").scrollTop;
  const buttons = items.map((item, i) => {
    const button = el("button", { className: "toc-item", type: "button", textContent: item.title });
    button.style.paddingLeft = `${6 + (item.level - 1) * 14}px`;
    button.prepend(el("small", { textContent: String(item.page + 1) }));
    if (i === current) {
      button.classList.add("current");
      button.setAttribute("aria-current", "true");
    }
    button.addEventListener("click", () => goTo(item.page));
    return button;
  });
  $("drawer-body").replaceChildren(...buttons);
  $("drawer-body").scrollTop = scrollPosition;
  if (scrollPosition === 0) $("drawer-body").querySelector(".current")?.scrollIntoView({ block: "center" });
}

/* ----- bookmarks and notes ----- */

async function loadNotes() {
  const book = state.book.id;
  const notes = await api(bookUrl("/notes")).catch(() => []);
  if (state.book?.id === book) {
    state.notes = notes;
    updateBookmarkButton();
  }
}

function updateBookmarkButton() {
  const marked = state.notes.some((n) => n.kind === "bookmark" && n.page === state.page);
  const button = $("bookmark-btn");
  button.textContent = marked ? "★" : "☆";
  button.setAttribute("aria-pressed", String(marked));
}

async function toggleBookmark() {
  const existing = state.notes.find((n) => n.kind === "bookmark" && n.page === state.page);
  try {
    if (existing) await api(bookUrl(`/notes/${existing.id}`), { method: "DELETE" });
    else await postJson(bookUrl("/notes"), { page: state.page, kind: "bookmark" });
    await loadNotes();
    if (state.panel === "notes") renderNotes();
  } catch (err) {
    showError(err.message);
  }
}

function renderNotes(selection) {
  const body = $("drawer-body");
  const page = selection?.page ?? state.page;
  const quote = selection?.text ?? "";
  const area = el("textarea", { placeholder: `Заметка к странице ${page + 1}` });
  area.setAttribute("aria-label", "Текст заметки");
  const save = el("button", { type: "submit", textContent: "Сохранить заметку" });
  const form = el("form", {},
    ...(quote ? [el("blockquote", { className: "quote", textContent: quote })] : []),
    area, el("div", { className: "row-actions" }, save));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!area.value.trim() && !quote) return;
    try {
      await postJson(bookUrl("/notes"), { page, kind: "note", text: area.value, quote });
      await loadNotes();
      renderNotes();
    } catch (err) {
      showError(err.message);
    }
  });

  const list = el("ul", { className: "panel-list" });
  for (const note of state.notes) list.append(noteItem(note));
  body.replaceChildren(form);
  if (state.notes.length) body.append(list);
  else body.append(el("p", { className: "gloss-hint", textContent: "Пока пусто. Поставьте закладку кнопкой ☆ вверху или выделите текст на странице." }));
  if (selection) area.focus();
}

function noteItem(note) {
  const label = note.kind === "bookmark" ? `★ Закладка, стр. ${note.page + 1}` : `Стр. ${note.page + 1}`;
  const open = el("button", { className: "link-btn", type: "button", textContent: label });
  open.addEventListener("click", () => goTo(note.page));
  const remove = el("button", { className: "ghost small", type: "button", textContent: "✕", title: "Удалить" });
  remove.setAttribute("aria-label", `Удалить: ${label}`);
  remove.addEventListener("click", async () => {
    try {
      await api(bookUrl(`/notes/${note.id}`), { method: "DELETE" });
      await loadNotes();
      renderNotes();
    } catch (err) {
      showError(err.message);
    }
  });
  const item = el("li", { className: "note-item" }, el("div", { className: "note-head" }, open, remove));
  if (note.quote) item.append(el("blockquote", { className: "quote", textContent: note.quote }));
  if (note.kind === "note") {
    const area = el("textarea", { value: note.text, placeholder: "Текст заметки" });
    area.setAttribute("aria-label", `Заметка к странице ${note.page + 1}`);
    area.addEventListener("change", async () => {
      try {
        await sendJson("PATCH", bookUrl(`/notes/${note.id}`), { text: area.value });
        note.text = area.value;
      } catch (err) {
        area.value = note.text;
        showError(err.message);
      }
    });
    item.append(area);
  }
  return item;
}

/* ----- questions: a chat about the book ----- */

const CHAT_KEEP = 5; // app/chat.py KEEP

function scrollChatDown() {
  const log = $("chat-log");
  if (log) log.scrollTop = log.scrollHeight;
}

async function renderAsk(selection) {
  const book = state.book.id;
  if (selection) state.chatQuote = { text: selection.text, page: selection.page };
  if (!state.chat || state.chat.book !== book) state.chat = { book, turns: [] };
  try {
    const data = await api(bookUrl("/chat"));
    if (state.book?.id === book) state.chat.turns = data.turns;
  } catch (err) {
    showError(err.message);
  }
  if (state.panel !== "ask" || state.book?.id !== book) return;

  const clear = el("button", { type: "button", className: "small", textContent: "Новый чат" });
  clear.title = "Забыть разговор: следующий вопрос модель увидит без предыдущих";
  clear.addEventListener("click", async () => {
    try {
      await api(bookUrl("/chat"), { method: "DELETE" });
      state.chat.turns = state.chat.turns.filter((t) => t.status === "waiting" || t.status === "writing");
      renderChatLog();
    } catch (err) {
      showError(err.message);
    }
  });
  const head = el("div", { className: "chat-head" },
    el("span", { textContent: `Модель помнит последние ${CHAT_KEEP} вопросов по этой книге`
      + (state.book?.mode === "original" ? ". Отвечает по 5 страницам до и после текущей" : "") }), clear);

  const log = el("div", { className: "chat-log", id: "chat-log" });
  log.setAttribute("role", "log");
  log.setAttribute("aria-live", "polite");

  const area = el("textarea", { rows: 1 });
  area.setAttribute("aria-label", "Ваш вопрос");
  const send = el("button", { type: "submit", className: "chat-send", title: "Отправить (Enter)" });
  send.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 19V5"/><path d="M6 11l6-6 6 6"/></svg>';
  send.setAttribute("aria-label", "Отправить");
  const form = el("form", { className: "chat-form" });
  const quoteBox = el("div", { className: "chat-quote" });
  const actions = el("div", { className: "row-actions" });

  const drawQuote = () => {
    const quote = state.chatQuote;
    area.placeholder = quote ? "Что непонятно в этом фрагменте?" : `Спросите о странице ${state.page + 1} или о книге`;
    quoteBox.replaceChildren();
    actions.replaceChildren();
    if (!quote) return;
    const drop = el("button", { type: "button", className: "link-btn", textContent: "✕", title: "Убрать фрагмент" });
    drop.addEventListener("click", () => { state.chatQuote = null; drawQuote(); area.focus(); });
    quoteBox.append(el("blockquote", { className: "quote", textContent: quote.text }), drop);
    const explain = el("button", { type: "button", className: "small", textContent: "Объясни простыми словами" });
    explain.addEventListener("click", () => {
      area.value = "Объясни этот фрагмент простыми словами.";
      form.requestSubmit();
    });
    actions.append(explain);
  };
  drawQuote();

  area.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const question = area.value.trim();
    if (!question) return;
    const quote = state.chatQuote;
    const page = quote?.page ?? state.page;
    send.disabled = true;
    try {
      const { id } = await postJson(bookUrl("/ask"), { page, question, selection: quote?.text || "" });
      const record = { id, question, selection: quote?.text || "", page, answer: "", status: "waiting" };
      state.chat.turns.push(record);
      state.chatQuote = null;
      area.value = "";
      drawQuote();
      renderChatLog();
      followAnswer(book, record);
    } catch (err) {
      showError(err.message);
    } finally {
      send.disabled = false;
      area.focus();
    }
  });
  const syncSend = () => { send.disabled = !area.value.trim(); };
  area.addEventListener("input", () => {
    syncSend();
    area.style.height = "auto"; // grows with the question, up to its max-height
    area.style.height = `${area.scrollHeight}px`;
  });
  form.addEventListener("submit", () => setTimeout(() => { area.style.height = "auto"; syncSend(); }, 0));
  syncSend();
  form.append(el("div", { className: "chat-composer" }, quoteBox, area,
    el("div", { className: "chat-composer-row" }, actions, send)),
    el("p", { className: "chat-hint", textContent: "Enter — отправить, Shift+Enter — новая строка" }));
  $("drawer-body").replaceChildren(head, log, form);
  renderChatLog();
  area.focus();
}

function renderChatLog() {
  const log = $("chat-log");
  if (!log || state.panel !== "ask") return;
  const turns = state.chat?.turns || [];
  if (!turns.length) {
    log.replaceChildren(el("p", { className: "chat-empty", textContent:
      "Спросите о странице, термине или всей книге. Можно уточнять: модель помнит разговор. "
      + "Выделенный в книге текст можно отправить сюда кнопкой «Спросить» рядом с выделением." }));
    return;
  }
  log.replaceChildren(...turns.flatMap(chatTurn));
  scrollChatDown();
}

function chatTurn(record) {
  const asked = el("div", { className: "msg user" });
  if (record.selection) asked.append(el("blockquote", { className: "quote", textContent: record.selection }));
  asked.append(el("div", { textContent: record.question }), el("div", { className: "msg-meta", textContent: `стр. ${record.page + 1}` }));

  const reply = el("div", { className: "msg bot" });
  reply.dataset.answer = record.id;
  const text = record.answer || (record.status === "failed" ? `Не удалось ответить: ${record.error || ""}` : "Думаю…");
  const answer = el("div", { className: "answer", textContent: text });
  answer.classList.toggle("writing", record.status === "waiting" || record.status === "writing");
  reply.append(answer);
  if (record.status === "done" || (!record.status && record.answer)) {
    const save = el("button", { className: "link-btn", type: "button", textContent: record.saved ? "В заметках" : "В заметки", disabled: Boolean(record.saved) });
    save.addEventListener("click", async () => {
      try {
        await postJson(bookUrl("/notes"), {
          page: record.page, kind: "note", quote: record.selection, text: `${record.question}\n\n${record.answer}`,
        });
        record.saved = true;
        await loadNotes();
        save.textContent = "В заметках";
        save.disabled = true;
      } catch (err) {
        showError(err.message);
      }
    });
    reply.append(el("div", { className: "msg-meta" }, save));
  }
  return [asked, reply];
}

async function followAnswer(bookId, record) {
  while (record.status !== "done" && record.status !== "failed") {
    await new Promise((resolve) => setTimeout(resolve, 400));
    try {
      const result = await api(`/api/books/${bookId}/ask/${record.id}`);
      Object.assign(record, { status: result.status, answer: result.answer || "", error: result.error });
    } catch {
      record.status = "failed";
      record.error = "ответ потерян: приложение перезапускалось";
    }
    const shown = document.querySelector(`#chat-log [data-answer="${record.id}"]`);
    if (shown && state.panel === "ask") {
      const log = $("chat-log");
      const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
      shown.replaceWith(chatTurn(record)[1]);
      if (atBottom) scrollChatDown();
    }
  }
}

/* ----- about the book, glossary, whole-book translation ----- */

function wholeBookBlock() {
  const fill = el("span");
  const bar = el("span", { className: "all-progress" }, fill);
  const label = el("p", { className: "gloss-hint", id: "all-label" });
  const button = el("button", { type: "button", id: "all-btn" });
  button.addEventListener("click", async () => {
    try {
      const on = !state.translateAll;
      await postJson(bookUrl("/translate-all"), { on });
      state.translateAll = on;
      updateWholeBook();
    } catch (err) {
      showError(err.message);
    }
  });
  fill.id = "all-fill";
  const spreads = el("button", { type: "button", textContent: "Скачать PDF: оригинал и перевод" });
  spreads.title = "Каждая страница разворотом: оригинал слева, перевод справа. Непереведённое останется на английском";
  spreads.addEventListener("click", () => exportParallelPdf(spreads));
  return [bar, label, el("div", { className: "row-actions" }, button, spreads)];
}

function updateWholeBook(status) {
  if (status) {
    state.translateAll = status.translate_all;
    state.translated = status.translated;
  }
  const label = $("all-label");
  if (!label) return;
  const { done, total } = state.translated || { done: 0, total: 0 };
  $("all-fill").style.width = total ? `${(done / total) * 100}%` : "0";
  const finished = total > 0 && done >= total;
  label.textContent = `Переведено страниц с текстом: ${done} из ${total}.`
    + (state.translateAll && !finished
      ? " После изучения книги страницы переводятся по порядку с первой, вместе с подсветкой. Это идёт, пока открыта вкладка; чтение всегда в приоритете."
      : "");
  $("all-btn").hidden = finished;
  $("all-btn").textContent = state.translateAll ? "Остановить перевод заранее" : "Переводить всю книгу заранее";
}

function glossaryEditor(ctx) {
  const hint = textNode(ctx.cleaned
    ? "Варианты предложены моделью и могут быть неточными. Самые частые термины вверху: проверьте их в первую очередь. После правки обновятся только абзацы с этим термином. Ваши варианты больше не меняются."
    : "Глоссарий ещё пополняется. Ваши исправления останутся в силе.");
  hint.className = "gloss-hint";
  const status = el("p", { className: "gloss-hint", id: "drawer-status" });
  status.setAttribute("role", "status");

  const report = (pages, related = []) => {
    const parts = [pages
      ? `Сохранено. Страниц с этим термином: ${pages}, абзацы на них обновятся в фоне. На открытой странице это случится после перехода на другую.`
      : "Сохранено."];
    if (related.length) parts.push(`Проверьте связанные термины: ${related.join(", ")}.`);
    status.textContent = parts.join(" ");
  };

  const newEn = el("input", { placeholder: "Термин", required: true });
  newEn.setAttribute("aria-label", "Английский термин");
  const newRu = el("input", { placeholder: "Перевод", required: true });
  newRu.setAttribute("aria-label", "Перевод");
  const add = el("form", { className: "gloss-add" }, newEn, newRu, el("button", { type: "submit", textContent: "Добавить" }));
  add.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const saved = await saveTerm(newEn.value, newRu.value);
      await renderContext();
      $("drawer-status")?.replaceChildren(saved.pages ? `Добавлено. Страниц с этим термином: ${saved.pages}.` : "Добавлено.");
    } catch (err) {
      status.textContent = err.message;
    }
  });

  const table = el("table", { className: "gloss" });
  const genders = { male: "муж. род", female: "жен. род", plural: "мн. число" };
  for (const entry of ctx.glossary) {
    const row = table.insertRow();
    const name = row.insertCell();
    name.textContent = entry.en;
    if (entry.locked) name.append(el("span", { className: "sub", textContent: "ваш вариант" }));
    const cell = row.insertCell();
    const input = el("input", { value: entry.ru, className: "gloss-ru" });
    input.setAttribute("aria-label", `Перевод термина ${entry.en}`);
    input.addEventListener("change", async () => {
      const value = input.value.trim();
      if (!value) { input.value = entry.ru; return; }
      try {
        report((await saveTerm(entry.en, value)).pages, relatedTerms(entry, ctx.glossary));
        entry.ru = value;
      } catch (err) {
        input.value = entry.ru;
        status.textContent = err.message;
      }
    });
    cell.append(input);
    const sub = [genders[entry.gender], entry.note, entry.count ? `встречается ${entry.count}` : ""].filter(Boolean).join(", ");
    if (sub) cell.append(el("span", { className: "sub", textContent: sub }));
    const remove = el("button", { type: "button", className: "ghost small", textContent: "✕", title: "Удалить термин" });
    remove.setAttribute("aria-label", `Удалить термин ${entry.en}`);
    remove.addEventListener("click", async () => {
      try {
        report((await api(bookUrl(`/glossary?en=${encodeURIComponent(entry.en)}`), { method: "DELETE" })).pages);
        row.remove();
      } catch (err) {
        status.textContent = err.message;
      }
    });
    row.insertCell().append(remove);
  }
  return [hint, add, status, table];
}

/* Entries containing this term, or contained in it: "prior" and "conjugate prior" should agree. */
function relatedTerms(entry, glossary) {
  const contains = (text, part) => new RegExp(`(^|\\s)${part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(s|es)?(\\s|$)`, "i").test(text);
  return glossary
    .filter((other) => other.en !== entry.en && other.kind !== "person" && !other.locked
      && (contains(other.en, entry.en) || contains(entry.en, other.en)))
    .map((other) => other.en)
    .slice(0, 8);
}

function saveTerm(en, ru) {
  return sendJson("PUT", bookUrl("/glossary"), { en, ru });
}

async function renderContext() {
  const body = $("drawer-body");
  const ctx = await api(bookUrl("/context"));
  if (state.panel !== "context") return;
  body.replaceChildren();
  const originalOnly = state.book?.mode === "original";
  if (!originalOnly) {
    addSection(body, "Перевод всей книги", ...wholeBookBlock());
    updateWholeBook();
  }
  const profile = ctx.profile;
  if (profile) {
    addSection(body, "Книга", textNode([profile.title, profile.author].filter(Boolean).join(" — ")));
    if (profile.genre) addSection(body, "Жанр", textNode(profile.genre));
    const about = ctx.synthesis?.summary || profile.topic;
    if (about) addSection(body, ctx.synthesis ? "О чём книга" : "О чём книга (предварительно)", textNode(about));
    const style = ctx.synthesis?.style || profile.style;
    if (style) addSection(body, "Стиль", textNode(style));
  } else if (originalOnly) {
    const book = state.book;
    addSection(body, "Книга", textNode([book.title, book.author].filter(Boolean).join(" — ") || book.filename));
    addSection(body, "Страниц", textNode(String(book.page_count)));
  } else {
    body.append(textNode("Приложение ещё знакомится с книгой."));
    return;
  }
  if (!originalOnly) addSection(body, `Глоссарий (${ctx.glossary.length})`, ...glossaryEditor(ctx));
  if (ctx.chunks.length) {
    addSection(body, "По частям", ...ctx.chunks.filter((c) => c.summary)
      .map((c) => textNode(`Стр. ${c.start + 1}–${c.end + 1}. ${c.summary}`)));
  }
  if (originalOnly) {
    const hint = textNode("Эта книга открыта без перевода: приложение не переводит её и не изучает в фоне. "
      + "Заметки, пометки и выгрузка в PDF работают как обычно, а чат с моделью отвечает по пяти страницам до и после текущей.");
    hint.className = "gloss-hint";
    body.append(hint);
  }
}

/* ----- reading settings, log, backups ----- */

function rangeField(label, key, min, max, step, unit = "") {
  const id = `view-${key}`;
  const input = el("input", { type: "range", id, min, max, step, value: view[key] });
  const out = el("output", { value: `${view[key]}${unit}` });
  input.addEventListener("input", () => {
    out.value = `${input.value}${unit}`;
    setView({ [key]: Number(input.value) });
  });
  return el("div", { className: "field" }, el("label", { htmlFor: id, textContent: label }), input, out);
}

function selectField(label, key, options) {
  const id = `view-${key}`;
  const select = el("select", { id }, ...Object.entries(options).map(([value, text]) => new Option(text, value)));
  select.value = String(view[key]);
  select.addEventListener("change", () => {
    const flag = key === "swap" || key === "autoPauseHover";
    setView({ [key]: flag ? select.value === "true" : select.value });
    if (auto.on) syncAutoButton();
  });
  return el("div", { className: "field" }, el("label", { htmlFor: id, textContent: label }), select);
}

function renderViewPanel() {
  const body = $("drawer-body");
  body.replaceChildren();
  const originalOnly = state.book?.mode === "original";
  const reading = [];
  if (!originalOnly) reading.push(selectField("Расположение", "swap", { false: "Оригинал слева, перевод справа", true: "Перевод слева, оригинал справа" }));
  reading.push(rangeField("Масштаб оригинала", "zoom", 50, 200, 5, "%"));
  addSection(body, "Чтение", ...reading);
  if (!originalOnly) {
    addSection(body, "Текст перевода",
      selectField("Шрифт", "family", { serif: "С засечками", sans: "Без засечек", wide: "Широкий" }),
      rangeField("Размер шрифта", "fontSize", 12, 28, 1, " пт"),
      rangeField("Межстрочный интервал", "lineHeight", 1.2, 2.2, 0.02),
      rangeField("Ширина колонки", "column", 40, 110, 2, " зн."),
      selectField("Выравнивание", "align", { left: "По левому краю", justify: "По ширине", center: "По центру", right: "По правому краю" }));
    addSection(body, "Абзацы",
      rangeField("Отступ первой строки", "indent", 0, 4, 0.25, " ем"),
      rangeField("Расстояние между абзацами", "gap", 0, 2.5, 0.05, " ем"));
  }
  const autoHint = textNode("Кнопка ▶ рядом с номером страницы или клавиша A. Страница засчитывается в трекер, "
    + "если пробыла на экране 80 % этого времени, но не меньше 12 секунд.");
  autoHint.className = "gloss-hint";
  addSection(body, "Автопрокрутка",
    rangeField("Время на страницу", "autoSeconds", 15, 600, 5, " с"),
    selectField("Пауза, пока мышь над текстом", "autoPauseHover", { false: "Нет", true: "Да" }),
    autoHint);
  const reset = el("button", { type: "button", textContent: "Настройки по умолчанию" });
  reset.addEventListener("click", () => {
    setView({ ...DEFAULT_VIEW });
    renderViewPanel();
  });
  body.append(el("div", { className: "row-actions" }, reset));
  renderService(body);
}

async function renderService(body) {
  const info = await api("/api/maintenance");
  if (state.panel !== "view") return;
  const list = el("div", { id: "backup-list", className: "gloss-hint" });
  const showBackups = (backups) => {
    list.textContent = backups.length
      ? `Последняя: ${new Date(backups[0].time * 1000).toLocaleString("ru")} (${(backups[0].size / 1048576).toFixed(1)} МБ). Всего копий: ${backups.length}.`
      : "Копий пока нет.";
  };
  showBackups(info.backups);
  const make = el("button", { type: "button", textContent: "Сделать копию сейчас" });
  make.addEventListener("click", async () => {
    make.disabled = true;
    try {
      await api("/api/backups", { method: "POST" });
      showBackups((await api("/api/maintenance")).backups);
    } catch (err) {
      showError(err.message);
    } finally {
      make.disabled = false;
    }
  });
  const where = textNode(`Копия делается раз в день и хранит переводы, глоссарии, заметки и позиции (без самих PDF). Папка: ${info.backup_dir}`);
  where.className = "gloss-hint";
  addSection(body, "Резервные копии", where, list, el("div", { className: "row-actions" }, make));

  const logView = el("pre", { className: "log-view", hidden: true });
  const show = el("button", { type: "button", textContent: "Показать журнал" });
  show.addEventListener("click", async () => {
    logView.textContent = await (await fetch("/api/log")).text() || "Журнал пуст.";
    logView.hidden = false;
    logView.scrollTop = logView.scrollHeight;
  });
  const logWhere = textNode(`Файл: ${info.log_path}`);
  logWhere.className = "gloss-hint";
  addSection(body, "Журнал ошибок", logWhere, el("div", { className: "row-actions" }, show), logView);
}

/* ---------- marks drawn on the original ---------- */

const SVG_NS = "http://www.w3.org/2000/svg";
const svgEl = (tag, attrs = {}, ...children) => {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
  node.append(...children);
  return node;
};
const TEXT_MARKS = new Set(["highlight", "underline"]);
const colorSlot = (tool) => (tool === "highlight" ? "fill" : "line"); // a marker colour is rarely right for lines
const FONT_SIZES = [8, 10, 12, 14, 16, 18, 20, 24, 28, 32, 40, 48];
const ARROW_LENGTH = 9;          // the page's own points; marks.py draws the same head
const ARROW_HALF_WIDTH = 4;
const LINE_SPACING = 1.2;
const NEAR_WORD = 0.02;          // of the page: a press further than this from any word is not on text
const SAME_LINE_GAP = 0.03;
const MIN_DRAG = 0.004;

function drawMark(mark, width, height) {
  const points = mark.points.map(([x, y]) => [x * width, y * height]);
  const group = svgEl("g", { "data-mark": mark.id, class: `mark mark-${mark.tool}` });
  const line = { stroke: mark.color, "stroke-width": 2, fill: "none", "stroke-linecap": "round", "stroke-linejoin": "round" };
  // Thin lines are hard to hit: a wide invisible copy takes the mouse for them.
  const withHit = (tag, attrs) => {
    group.append(svgEl(tag, { ...attrs, ...line }), svgEl(tag, { ...attrs, ...line, stroke: "transparent", "stroke-width": 10, class: "hit" }));
  };
  const [a, b] = points;
  if (mark.tool === "highlight") {
    for (let i = 0; i < points.length; i += 2) {
      const [p, q] = [points[i], points[i + 1]];
      group.append(svgEl("rect", {
        x: Math.min(p[0], q[0]), y: Math.min(p[1], q[1]), width: Math.abs(q[0] - p[0]), height: Math.abs(q[1] - p[1]),
        fill: mark.color, "fill-opacity": 0.4,
      }));
    }
  } else if (mark.tool === "underline") {
    for (let i = 0; i < points.length; i += 2) {
      const [p, q] = [points[i], points[i + 1]];
      const y = Math.max(p[1], q[1]);
      group.append(svgEl("line", { x1: p[0], y1: y, x2: q[0], y2: y, stroke: mark.color, "stroke-width": 1.5 }),
        svgEl("line", { x1: p[0], y1: y, x2: q[0], y2: y, stroke: "transparent", "stroke-width": 10, class: "hit" }));
    }
  } else if (mark.tool === "rect") {
    withHit("rect", { x: Math.min(a[0], b[0]), y: Math.min(a[1], b[1]), width: Math.abs(b[0] - a[0]), height: Math.abs(b[1] - a[1]) });
  } else if (mark.tool === "ellipse") {
    withHit("ellipse", { cx: (a[0] + b[0]) / 2, cy: (a[1] + b[1]) / 2, rx: Math.abs(b[0] - a[0]) / 2, ry: Math.abs(b[1] - a[1]) / 2 });
  } else if (mark.tool === "pen") {
    withHit("polyline", { points: points.map((p) => p.join(",")).join(" ") });
  } else if (mark.tool === "arrow") {
    const length = Math.hypot(b[0] - a[0], b[1] - a[1]) || 1;
    const along = [(b[0] - a[0]) / length, (b[1] - a[1]) / length];
    const head = Math.min(ARROW_LENGTH, length);
    const base = [b[0] - along[0] * head, b[1] - along[1] * head];
    withHit("line", { x1: a[0], y1: a[1], x2: base[0], y2: base[1] });
    const corners = [b,
      [base[0] - along[1] * ARROW_HALF_WIDTH, base[1] + along[0] * ARROW_HALF_WIDTH],
      [base[0] + along[1] * ARROW_HALF_WIDTH, base[1] - along[0] * ARROW_HALF_WIDTH]];
    group.append(svgEl("polygon", { points: corners.map((p) => p.join(",")).join(" "), fill: mark.color }));
  } else if (mark.tool === "text") {
    const text = svgEl("text", { x: a[0], y: a[1] + mark.size, "font-size": mark.size, fill: mark.color });
    mark.text.split("\n").forEach((part, n) => {
      const span = svgEl("tspan", { x: a[0], dy: n ? mark.size * LINE_SPACING : 0 });
      span.textContent = part || " ";
      text.append(span);
    });
    group.append(text);
  }
  return group;
}

async function loadMarks() {
  const book = state.book;
  state.marks = [];
  state.markUndo = [];
  try {
    const marks = await api(bookUrl("/marks"));
    if (state.book !== book) return;
    state.marks = marks;
    for (const pageView of state.views.values()) pageView.renderMarks();
  } catch (err) {
    showError(err.message);
  }
}

function storeMark(mark) {
  state.marks = state.marks.filter((m) => m.id !== mark.id);
  state.marks.push(mark);
  state.views.get(mark.page)?.renderMarks();
  const { id, ...body } = mark;
  sendJson("PUT", bookUrl(`/marks/${id}`), body).catch((err) => showError(err.message));
}

function dropMark(mark) {
  state.marks = state.marks.filter((m) => m.id !== mark.id);
  state.views.get(mark.page)?.renderMarks();
  api(bookUrl(`/marks/${mark.id}`), { method: "DELETE" }).catch((err) => showError(err.message));
}

/* Every change goes through here, so it can be undone. */
function changeMark(before, after) {
  state.markUndo.push({ before, after });
  if (after) storeMark(after);
  else dropMark(before);
}

function undoMark() {
  const last = state.markUndo.pop();
  if (!last) return;
  if (last.before) storeMark(last.before);
  else dropMark(last.after);
}

function newMark(pageNumber, tool, points, extra = {}) {
  const color = state.markColors[colorSlot(tool)];
  return { id: crypto.randomUUID(), page: pageNumber, tool, color, points, text: "", size: state.markSize, ...extra };
}

function distanceToBox([x, y], [x0, y0, x1, y1]) {
  return Math.hypot(Math.max(x0 - x, 0, x - x1), Math.max(y0 - y, 0, y - y1));
}

function nearestWord(words, point) {
  let best = null;
  let bestDistance = NEAR_WORD;
  words.forEach((word, id) => {
    for (const box of word.boxes) {
      const distance = distanceToBox(point, box);
      if (distance < bestDistance) { best = id; bestDistance = distance; }
    }
  });
  return best;
}

/* One pair of corners per line of text. */
function boxesToPoints(boxes) {
  const lines = [];
  for (const box of boxes) {
    const last = lines[lines.length - 1];
    const overlap = last ? Math.min(last[3], box[3]) - Math.max(last[1], box[1]) : 0;
    if (last && overlap > 0.5 * Math.min(last[3] - last[1], box[3] - box[1]) && Math.abs(box[0] - last[2]) < SAME_LINE_GAP) {
      last[0] = Math.min(last[0], box[0]);
      last[1] = Math.min(last[1], box[1]);
      last[2] = Math.max(last[2], box[2]);
      last[3] = Math.max(last[3], box[3]);
    } else {
      lines.push([...box]);
    }
  }
  return lines.flatMap(([x0, y0, x1, y1]) => [[x0, y0], [x1, y1]]);
}

/* From the word under the press to the word under the mouse; off the text, a highlight is a plain area. */
function textMarkPoints(pageView, tool, start, end) {
  const words = pageView.data.words;
  const first = nearestWord(words, start);
  const last = nearestWord(words, end);
  if (first === null || last === null) {
    const moved = Math.hypot(end[0] - start[0], end[1] - start[1]) >= MIN_DRAG;
    return tool === "highlight" && moved ? [start, end] : [];
  }
  const boxes = [];
  for (let id = Math.min(first, last); id <= Math.max(first, last); id++) boxes.push(...words[id].boxes);
  return boxesToPoints(boxes);
}

const clampFraction = (value) => Math.min(Math.max(value, 0), 1);

function markPoint(svg, event) {
  const rect = svg.getBoundingClientRect();
  return [clampFraction((event.clientX - rect.left) / rect.width), clampFraction((event.clientY - rect.top) / rect.height)];
}

function shiftedPoints(points, dx, dy) {
  // The mark moves as a whole and stops at the edge of the page.
  const xs = points.map((p) => p[0]);
  const ys = points.map((p) => p[1]);
  const shiftX = Math.min(Math.max(dx, -Math.min(...xs)), 1 - Math.max(...xs));
  const shiftY = Math.min(Math.max(dy, -Math.min(...ys)), 1 - Math.max(...ys));
  return points.map(([x, y]) => [x + shiftX, y + shiftY]);
}

function showDraft(drag, mark) {
  const svg = drag.view.marks;
  svg.querySelector(`[data-mark="${drag.draftId}"]`)?.remove();
  if (mark.points.length) svg.append(drawMark({ ...mark, id: drag.draftId }, drag.view.data.width, drag.view.data.height));
}

function openMarkEditor(pageView, point, existing = null) {
  closeMarkEditor();
  const editor = { size: existing?.size ?? state.markSize, color: existing?.color ?? state.markColors.line };
  const area = el("textarea", { className: "mark-editor", value: existing?.text ?? "", placeholder: "Надпись", rows: 2 });
  area.style.left = `${point[0] * 100}%`;
  area.style.top = `${point[1] * 100}%`;
  editor.setSize = (size) => {
    editor.size = size;
    area.style.fontSize = `${size * pageView.marks.getBoundingClientRect().width / pageView.data.width}px`;
  };
  editor.setColor = (color) => {
    editor.color = color;
    area.style.color = color;
  };
  editor.setSize(editor.size);
  editor.setColor(editor.color);
  let done = false;
  editor.finish = (save) => {
    if (done) return;
    done = true;
    const text = area.value.replace(/\s+$/, "");
    const { size, color } = editor;
    area.remove();
    state.markEditor = null;
    if (save && existing && !text) changeMark(existing, null);
    else if (save && existing && (text !== existing.text || size !== existing.size || color !== existing.color)) {
      changeMark(existing, { ...existing, text, size, color });
    } else if (save && !existing && text) {
      changeMark(null, newMark(pageView.page, "text", [point], { text, size, color }));
    }
    pageView.renderMarks();
    syncMarkBar();
  };
  area.addEventListener("keydown", (event) => {
    event.stopPropagation();
    if (event.key === "Escape") editor.finish(false);
    if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); editor.finish(true); }
  });
  area.addEventListener("blur", () => editor.finish(true));
  state.markEditor = editor;
  pageView.marks.parentElement.append(area);
  if (existing) pageView.marks.querySelector(`[data-mark="${existing.id}"]`)?.remove();
  area.focus();
  syncMarkBar();
}

function closeMarkEditor() {
  state.markEditor?.finish(true);
}

function setMarkTool(tool) {
  closeMarkEditor();
  state.markTool = tool;
  state.markDrag = null;
  document.body.classList.toggle("drawing", Boolean(tool));
  if (tool) document.body.dataset.markTool = tool;
  else delete document.body.dataset.markTool;
  $("marks-btn").setAttribute("aria-pressed", String(Boolean(tool)));
  $("markbar").hidden = !tool;
  $("shape-menu").hidden = true;
  syncMarkBar();
}

function syncMarkBar() {
  for (const button of $("markbar").querySelectorAll("[data-tool]")) {
    button.setAttribute("aria-pressed", String(button.dataset.tool === state.markTool));
  }
  const current = state.markEditor?.color ?? state.markColors[colorSlot(state.markTool)];
  for (const button of $("markbar").querySelectorAll("[data-color]")) {
    button.setAttribute("aria-pressed", String(button.dataset.color === current));
  }
  $("font-size").hidden = !(state.markTool === "text" || state.markEditor);
  $("font-size-value").textContent = state.markEditor?.size ?? state.markSize;
}

function stepFontSize(direction) {
  const size = state.markEditor?.size ?? state.markSize;
  const next = direction > 0 ? FONT_SIZES.find((s) => s > size) : [...FONT_SIZES].reverse().find((s) => s < size);
  if (!next) return;
  state.markSize = next;
  state.markEditor?.setSize(next);
  syncMarkBar();
}

async function downloadPdf(button, path, suffix, body = null) {
  const label = button.querySelector(".label") || button;
  const text = label.textContent;
  button.disabled = true;
  label.textContent = "Готовлю…";
  try {
    const resp = await fetch(bookUrl(path), body
      ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
      : undefined);
    if (!resp.ok) throw new Error("Не удалось подготовить PDF");
    const url = URL.createObjectURL(await resp.blob());
    const stem = state.book.filename.replace(/\.pdf$/i, "");
    el("a", { href: url, download: `${stem} (${suffix}).pdf` }).click();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (err) {
    showError(err.message);
  } finally {
    button.disabled = false;
    label.textContent = text;
  }
}
const exportMarkedPdf = () => downloadPdf($("mark-export"), "/export.pdf", "с пометками");
// The translation half is set the way it is on screen: font, indent, spacing, alignment.
const exportParallelPdf = (button) => downloadPdf(button, "/export-parallel.pdf", "с переводом", {
  indent: view.indent, gap: view.gap, align: view.align, family: view.family, line_height: view.lineHeight,
});

$("scroller").addEventListener("pointerdown", (event) => {
  const tool = state.markTool;
  const svg = event.target.closest?.(".marks");
  if (!tool || !svg || event.button !== 0) return;
  const pageView = state.views.get(Number(svg.closest(".row").dataset.page));
  if (!pageView?.data) return;
  event.preventDefault();
  const at = markPoint(svg, event);
  const hit = event.target.closest("[data-mark]");
  const mark = hit && state.marks.find((m) => m.id === hit.dataset.mark);
  if (tool === "erase") {
    if (mark) changeMark(mark, null);
    return;
  }
  if (tool === "move" && !mark) return;
  svg.setPointerCapture(event.pointerId);
  state.markDrag = { tool, view: pageView, start: at, points: [at], mark, draftId: "draft", moved: false };
});

$("scroller").addEventListener("pointermove", (event) => {
  const drag = state.markDrag;
  if (!drag) return;
  const at = markPoint(drag.view.marks, event);
  const [dx, dy] = [at[0] - drag.start[0], at[1] - drag.start[1]];
  if (Math.hypot(dx, dy) >= MIN_DRAG) drag.moved = true;
  if (drag.tool === "text" || !drag.moved) return;
  if (drag.tool === "move") {
    drag.draftId = drag.mark.id;
    drag.points = shiftedPoints(drag.mark.points, dx, dy);
    showDraft(drag, { ...drag.mark, points: drag.points });
    return;
  }
  if (drag.tool === "pen") {
    const last = drag.points[drag.points.length - 1];
    if (Math.hypot(at[0] - last[0], at[1] - last[1]) >= 0.0015) drag.points.push(at);
  } else if (TEXT_MARKS.has(drag.tool)) {
    drag.points = textMarkPoints(drag.view, drag.tool, drag.start, at);
  } else {
    drag.points = [drag.start, at];
  }
  showDraft(drag, newMark(drag.view.page, drag.tool, drag.points));
});

$("scroller").addEventListener("pointerup", (event) => {
  const drag = state.markDrag;
  if (!drag) return;
  state.markDrag = null;
  const { tool, view: pageView } = drag;
  if (tool === "text") {
    openMarkEditor(pageView, drag.start);
    return;
  }
  if (tool === "move") {
    if (drag.moved) changeMark(drag.mark, { ...drag.mark, points: drag.points });
    else if (drag.mark.tool === "text") openMarkEditor(pageView, drag.mark.points[0], drag.mark); // a click on a label edits it
    pageView.renderMarks();
    return;
  }
  const at = markPoint(pageView.marks, event);
  let points = drag.points;
  if (TEXT_MARKS.has(tool)) points = textMarkPoints(pageView, tool, drag.start, at); // a click takes one word
  else if (!drag.moved) points = [];
  if (points.length) changeMark(null, newMark(pageView.page, tool, points));
  pageView.renderMarks();
});

$("scroller").addEventListener("pointercancel", () => {
  const drag = state.markDrag;
  state.markDrag = null;
  drag?.view.renderMarks();
});

// Pressing the bar must not take the focus from a label being typed: its size and colour change from here.
$("markbar").addEventListener("mousedown", (event) => event.preventDefault());
for (const button of $("markbar").querySelectorAll("[data-tool]")) {
  button.addEventListener("click", () => setMarkTool(button.dataset.tool));
}
for (const button of $("markbar").querySelectorAll("[data-color]")) {
  button.style.background = button.dataset.color;
  button.addEventListener("click", () => {
    if (state.markEditor) state.markEditor.setColor(button.dataset.color);
    state.markColors[state.markEditor ? "line" : colorSlot(state.markTool)] = button.dataset.color;
    syncMarkBar();
  });
}
$("shape-more").addEventListener("click", () => { $("shape-menu").hidden = !$("shape-menu").hidden; });
for (const item of $("shape-menu").querySelectorAll("[data-shape]")) {
  item.addEventListener("click", () => {
    const button = $("shape-btn");
    button.dataset.tool = item.dataset.shape;
    button.title = item.title;
    button.setAttribute("aria-label", item.title);
    button.replaceChildren(item.querySelector("svg").cloneNode(true));
    setMarkTool(item.dataset.shape);
  });
}
$("font-smaller").addEventListener("click", () => stepFontSize(-1));
$("font-larger").addEventListener("click", () => stepFontSize(1));
$("mark-undo").addEventListener("click", undoMark);
$("mark-export").addEventListener("click", exportMarkedPdf);
$("mark-export-parallel").addEventListener("click", (e) => exportParallelPdf(e.currentTarget));
$("mark-close").addEventListener("click", () => setMarkTool(null));
$("marks-btn").addEventListener("click", () => setMarkTool(state.markTool ? null : "move"));

document.addEventListener("keydown", (event) => {
  if (!state.markTool || event.target.matches("input, select, textarea")) return;
  if ((event.ctrlKey || event.metaKey) && event.code === "KeyZ") { event.preventDefault(); undoMark(); }
  if (event.key === "Escape" && !state.panel && !sidebarOpen() && $("selbar").hidden) setMarkTool(null);
});

function markSelection(tool) {
  const selection = getSelection();
  const pageView = state.views.get(state.selection?.page);
  hideSelbar();
  if (!pageView?.data) return;
  const ids = new Set();
  for (const span of pageView.words.querySelectorAll(".w")) {
    if (selection.containsNode(span, true)) ids.add(Number(span.dataset.word));
  }
  const boxes = [...ids].sort((a, b) => a - b).flatMap((id) => pageView.data.words[id].boxes);
  if (boxes.length) changeMark(null, newMark(pageView.page, tool, boxesToPoints(boxes)));
  selection.removeAllRanges();
}
$("sel-mark").addEventListener("click", () => markSelection("highlight"));
$("sel-underline").addEventListener("click", () => markSelection("underline"));


/* ---------- automatic scrolling ---------- */

// The speed is set as the time a page takes to pass, so long and short pages of the translation
// take the same time. Settings are part of the view and are kept; whether it runs is not.
const auto = { on: false, raf: 0, last: 0, carry: 0, mouseIn: false, checked: 0 };

function autoSpeed() {
  const scroller = $("scroller");
  const top = scroller.getBoundingClientRect().top + 1;
  for (const row of state.rows.values()) {
    const rect = row.getBoundingClientRect();
    if (rect.top <= top && rect.bottom > top) return rect.height / view.autoSeconds;
  }
  return scroller.clientHeight / view.autoSeconds;
}

function autoPaused() {
  return (view.autoPauseHover && auto.mouseIn) || !$("selbar").hidden || Boolean(state.markDrag)
    || Boolean(state.markEditor) || document.body.classList.contains("resizing");
}

function autoStep(time) {
  if (!auto.on) return;
  const scroller = $("scroller");
  if (auto.last && !autoPaused()) {
    auto.carry += autoSpeed() * Math.min((time - auto.last) / 1000, 0.25);
    const whole = Math.floor(auto.carry);
    if (whole) {
      scroller.scrollTop += whole;
      auto.carry -= whole;
    }
    if (scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 2 && state.page >= state.book.page_count - 1) {
      stopAuto();
      return;
    }
  }
  // Scrolling never pauses, so the usual "page in view" check after a pause in scrolling never
  // comes: it is made here, twice a second.
  if (time - auto.checked > 500 && !(state.pin && Date.now() <= state.pin.until)) {
    auto.checked = time;
    const page = pageInView();
    if (page !== null && page !== state.page) {
      setCurrentPage(page);
      unmountFarRows();
    }
  }
  auto.last = time;
  auto.raf = requestAnimationFrame(autoStep);
}

function startAuto() {
  if (!state.book || auto.on) return;
  auto.on = true;
  auto.last = 0;
  auto.carry = 0;
  syncAutoButton();
  scheduleRead(); // the time to count a page as read follows the speed now
  auto.raf = requestAnimationFrame(autoStep);
}

function stopAuto() {
  if (!auto.on) return;
  auto.on = false;
  cancelAnimationFrame(auto.raf);
  syncAutoButton();
  if (state.book) scheduleRead();
}

function syncAutoButton() {
  const button = $("auto-btn");
  button.setAttribute("aria-pressed", String(auto.on));
  button.title = auto.on ? "Остановить автопрокрутку (A)" : `Автопрокрутка (A): ${view.autoSeconds} с на страницу. Скорость — в «Виде»`;
}

$("auto-btn").addEventListener("click", () => (auto.on ? stopAuto() : startAuto()));
$("scroller").addEventListener("mouseenter", () => { auto.mouseIn = true; });
$("scroller").addEventListener("mouseleave", () => { auto.mouseIn = false; });
document.addEventListener("keydown", (e) => {
  if (!state.book || sidebarOpen() || e.target.matches("input, select, textarea") || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.code === "KeyA") { e.preventDefault(); auto.on ? stopAuto() : startAuto(); }
  if (auto.on && e.key === "Escape") stopAuto();
});

/* ---------- status bar ---------- */

async function refreshStatus() {
  try {
    const s = await api(`/api/status${state.book ? `?book=${state.book.id}` : ""}`);
    const select = $("model");
    const options = s.models.join("|");
    if (select.dataset.options !== options) {
      select.dataset.options = options;
      select.replaceChildren(...s.models.map((m) => new Option(m, m)));
    }
    if (s.model) select.value = s.model;

    let message = s.error || "";
    if (!s.ollama) message = "Ollama не запущена. Запустите её, перевод продолжится сам.";
    else if (!s.models.length) message = "В Ollama нет моделей. Скачайте одну: ollama pull gemma4:12b";
    if ($("banner").dataset.source !== "upload") showBanner(message);

    const parts = [];
    if (s.activity) parts.push(s.activity);
    else if (s.mode !== "original" && s.analysis && !s.analysis.complete && s.ollama) {
      parts.push(`Анализ книги: ${s.analysis.pages_done} из ${s.analysis.page_count} стр.`);
    } else if (s.mode !== "original" && s.analysis?.complete) {
      parts.push("Книга изучена");
    }
    $("activity").textContent = parts.join(" · ");
    $("activity").title = parts.join(" · ");
    $("activity").classList.toggle("busy", Boolean(s.activity));
    if (s.translated) updateWholeBook(s);
  } catch {
    showBanner("Нет связи с приложением. Проверьте, что окно запуска не закрыто.");
  }
}

/* ---------- controls ---------- */

$("home").addEventListener("click", showLibrary);
$("streak").addEventListener("click", async () => {
  if ($("library").hidden) await showLibrary();
  $("tracker").scrollIntoView({ behavior: "smooth", block: "start" });
});
refreshReading();
$("prev").addEventListener("click", () => goTo(state.page - 1));
$("next").addEventListener("click", () => goTo(state.page + 1));
$("page-number").addEventListener("change", (e) => goTo(Number(e.target.value) - 1));
$("drawer-close").addEventListener("click", closePanel);
// The side panel is as wide as the reader drags it; the width is remembered with the view.
$("drawer-resize").addEventListener("pointerdown", (event) => {
  event.preventDefault();
  const handle = event.currentTarget;
  handle.setPointerCapture(event.pointerId);
  document.body.classList.add("resizing");
  const widthAt = (x) => Math.round(Math.min(Math.max(innerWidth - x, 320), innerWidth * 0.85));
  const move = (e) => document.documentElement.style.setProperty("--drawer-width", `${widthAt(e.clientX)}px`);
  const up = (e) => {
    handle.removeEventListener("pointermove", move);
    handle.removeEventListener("pointerup", up);
    document.body.classList.remove("resizing");
    setView({ drawerWidth: widthAt(e.clientX) });
  };
  handle.addEventListener("pointermove", move);
  handle.addEventListener("pointerup", up);
});
$("drawer-resize").addEventListener("dblclick", () => {
  delete view.drawerWidth;
  document.documentElement.style.removeProperty("--drawer-width");
  setView({});
});
$("toc-btn").addEventListener("click", () => openPanel("toc"));
$("notes-btn").addEventListener("click", () => openPanel("notes"));
$("ask-btn").addEventListener("click", () => openPanel("ask"));
$("context-btn").addEventListener("click", () => openPanel("context"));
$("view-btn").addEventListener("click", () => openPanel("view"));
$("bookmark-btn").addEventListener("click", toggleBookmark);
for (const input of [$("file"), $("sidebar-file")]) {
  input.addEventListener("change", (e) => {
    if (e.target.files[0]) askBookMode(e.target.files[0]);
    e.target.value = "";
  });
}
$("menu-btn").addEventListener("click", () => {
  if (sidebarOpen()) closeSidebar();
  else openSidebar();
});
$("sidebar-close").addEventListener("click", closeSidebar);
$("scrim").addEventListener("click", closeSidebar);

// The worker translates for one book at a time: the one in the tab being looked at.
function reclaimFocus() {
  if (state.book && !document.hidden) {
    postJson(bookUrl("/focus"), { page: state.page }).catch(() => {});
  }
}
window.addEventListener("focus", reclaimFocus);
document.addEventListener("visibilitychange", reclaimFocus);
$("model").addEventListener("change", async (e) => {
  try {
    await postJson("/api/settings", { model: e.target.value });
    if (state.book) buildReader();
  } catch (err) {
    showBanner(err.message);
  }
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (sidebarOpen()) { closeSidebar(); return; }
    if (!$("selbar").hidden) { hideSelbar(); return; }
    if (state.panel) { closePanel(); return; }
  }
  if (!state.book || sidebarOpen() || e.target.matches("input, select, textarea")) return;
  if (e.key === "ArrowLeft" || e.key === "PageUp") { e.preventDefault(); goTo(state.page - 1); }
  if (e.key === "ArrowRight" || e.key === "PageDown") { e.preventDefault(); goTo(state.page + 1); }
});

const drop = $("drop");
for (const type of ["dragenter", "dragover"]) {
  drop.addEventListener(type, (e) => { e.preventDefault(); drop.classList.add("over"); });
}
for (const type of ["dragleave", "drop"]) {
  drop.addEventListener(type, (e) => { e.preventDefault(); drop.classList.remove("over"); });
}
drop.addEventListener("drop", (e) => {
  const file = e.dataTransfer.files[0];
  if (file) askBookMode(file);
});
// A file dropped outside the zone must not navigate the page away.
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => e.preventDefault());

const divider = $("divider");
// The divider lies over the pages rather than in them, so it passes the wheel on.
divider.addEventListener("wheel", (e) => { $("scroller").scrollTop += e.deltaY; }, { passive: true });
divider.addEventListener("pointerdown", (e) => {
  divider.setPointerCapture(e.pointerId);
  divider.classList.add("dragging");
});
divider.addEventListener("pointermove", (e) => {
  if (!divider.classList.contains("dragging")) return;
  const box = $("reader").getBoundingClientRect();
  const share = ((e.clientX - box.left) / box.width) * 100;
  const percent = Math.min(Math.max(view.swap ? 100 - share : share, 20), 80);
  document.documentElement.style.setProperty("--left-width", `${percent}%`);
  view.leftPercent = Math.round(percent * 10) / 10;
});
divider.addEventListener("pointerup", () => {
  divider.classList.remove("dragging");
  setView({ leftPercent: view.leftPercent });
});

/* ---------- start ---------- */

async function openFromAddress(hash) {
  const match = hash.match(/^#([0-9a-f]{16})\/(\d+)$/);
  if (!match) return;
  const page = Number(match[2]) - 1;
  if (state.book?.id === match[1]) {
    if (page !== state.page) goTo(page);
    return;
  }
  const book = await api(`/api/books/${match[1]}`).catch(() => null);
  if (book) {
    book.last_page = page;
    closeSidebar();
    openBook(book);
  }
}

// The app itself changes the address with replaceState, which does not fire this event,
// so it only runs when the address was changed from outside.
window.addEventListener("hashchange", () => openFromAddress(location.hash));

(async function start() {
  applyView();
  // Read the address first: showLibrary resets it.
  const hash = location.hash;
  await showLibrary().catch((e) => showBanner(e.message));
  refreshStatus();
  setInterval(refreshStatus, 1500);
  await openFromAddress(hash);
})();

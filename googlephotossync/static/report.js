// Shared by the report pages (google-only.html, review-pairs.html): a sortable table shown
// 100 rows at a time, and formatting for photo and video details. Needs common.js.

const PAGE_SIZE = 100;

// columns: [{ key, label, cls, first: "asc"|"desc", value: item => sort value }]; a column without
// `value` can't be sorted. Items with no value always sort last. row(item) returns a <tr>.
// The sort is remembered in this browser under savedKey.
class ReportTable {
  constructor({ table, pager, columns, savedKey, defaultSort, row, onRender }) {
    Object.assign(this, { table, pager, columns, savedKey, row, onRender });
    const saved = JSON.parse(localStorage.getItem(savedKey) || "{}");
    this.sortBy = columns.some(c => c.key === saved.sortBy?.key && c.value) ? saved.sortBy : defaultSort;
    this.items = [];
    this.page = 0;
    table.addEventListener("click", e => {
      const th = e.target.closest("th[data-sort]");
      if (!th) return;
      const col = columns.find(c => c.key === th.dataset.sort);
      this.sortBy = this.sortBy.key === col.key ? { key: col.key, dir: this.sortBy.dir === "asc" ? "desc" : "asc" }
                                                : { key: col.key, dir: col.first };
      localStorage.setItem(savedKey, JSON.stringify({ ...JSON.parse(localStorage.getItem(savedKey) || "{}"), sortBy: this.sortBy }));
      this.page = 0;
      this.render();
    });
    pager.addEventListener("click", e => {
      const btn = e.target.closest("button[data-page]");
      if (!btn) return;
      this.page += Number(btn.dataset.page);
      this.render();
      table.scrollIntoView();
    });
  }

  // keepPage: stay on the same page (e.g. after pairing removes a few rows)
  setItems(items, keepPage) {
    this.items = this.sorted(items);
    if (!keepPage) this.page = 0;
    this.render();
  }

  sorted(items) {
    const col = this.columns.find(c => c.key === this.sortBy.key);
    const sign = this.sortBy.dir === "asc" ? 1 : -1;
    return [...items].sort((x, y) => {
      const a = col.value(x), b = col.value(y);
      if (a == null || b == null) return (a == null) - (b == null);
      return sign * compareValues(a, b);
    });
  }

  render() {
    this.items = this.sorted(this.items);
    const pages = Math.max(1, Math.ceil(this.items.length / PAGE_SIZE));
    this.page = Math.min(Math.max(this.page, 0), pages - 1);
    const start = this.page * PAGE_SIZE, shown = this.items.slice(start, start + PAGE_SIZE);
    this.table.innerHTML = `
      <thead><tr>${this.columns.map(c => c.value
        ? `<th class="${c.cls}" data-sort="${c.key}" title="Click to sort">${c.label}${c.key === this.sortBy.key
            ? ` <span class="arrow">${this.sortBy.dir === "asc" ? "▲" : "▼"}</span>` : ""}</th>`
        : `<th class="${c.cls}">${c.label}</th>`).join("")}</tr></thead>
      <tbody>${shown.map(this.row).join("")}</tbody>`;
    this.pager.innerHTML = this.items.length <= PAGE_SIZE ? "" : `
      <button data-page="-1" ${this.page === 0 ? "disabled" : ""}>Previous</button>
      <span>${formatCount(start + 1)}–${formatCount(start + shown.length)} of ${formatCount(this.items.length)}</span>
      <button data-page="1" ${this.page === pages - 1 ? "disabled" : ""}>Next</button>`;
    this.onRender?.();
  }
}

function compareValues(a, b) {
  if (Array.isArray(a)) return a[0] - b[0] || a[1] - b[1];
  return a < b ? -1 : a > b ? 1 : 0;
}

// e.g. "Jun 3, 2019"
function formatDay(iso) {
  return iso ? escapeHtml(new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" })) : "";
}

// e.g. "1:05" for a video, "4032×3024" for a photo
function shape(x) {
  if (x.kind === "video" && x.duration_ms != null) {
    const s = Math.round(x.duration_ms / 1000);
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  }
  return x.width ? `${x.width}×${x.height}` : "";
}

// sort value for "Length or resolution": videos by length, then photos by number of pixels
function shapeValue(x) {
  if (x.kind === "video") return x.duration_ms == null ? null : [1, x.duration_ms];
  return x.width ? [0, x.width * x.height] : null;
}

// a file name with each space at its start or end shown as ·, since a page hides them
// and they change where the name sorts
function showName(name) {
  if (name == null) return "(no name)";
  const mark = spaces => `<span class="space" title="space">${"·".repeat(spaces.length)}</span>`;
  const [, start, middle, end] = name.match(/^( *)(.*?)( *)$/s);
  return (start ? mark(start) : "") + escapeHtml(middle) + (end ? mark(end) : "");
}

function formatMB(bytes) {
  return bytes ? `${(bytes / 1e6).toFixed(1)} MB` : "";
}

// link that opens the Google item on the Google Photos website
function googleLink(item) {
  return `<a href="https://photos.google.com/photo/${escapeHtml(item.media_key)}" target="_blank" rel="noopener">${showName(item.file_name)}</a>`;
}

// "Open" link for a local file; openLocalFile() handles the click
// A local file's full path, with the file name as a link that opens the file on this computer.
function pathLink(path) {
  const cut = path.lastIndexOf("\\") + 1;
  return `${escapeHtml(path.slice(0, cut))}<a href="#" class="open" data-path="${escapeHtml(path)}"
    title="Open this file">${escapeHtml(path.slice(cut))}</a>`;
}

// Call from a click handler; returns true if the click was on a file name link.
async function openLocalFile(e) {
  const open = e.target.closest("a.open");
  if (!open) return false;
  e.preventDefault();
  try {
    await api("POST", "/api/local-files/open", { path: open.dataset.path });
    showMessage("");
  } catch (err) {
    showMessage(err.message, true);
  }
  return true;
}

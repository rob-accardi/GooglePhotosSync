// Helpers shared by the main page (index.html) and the other pages

async function api(method, url, body) {
  const res = await fetch(url, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    throw new Error(data.detail || res.statusText);
  }
  return res.json();
}

// Shows text in the page's #message line
function showMessage(text, isError) {
  const message = document.getElementById("message");
  message.textContent = text || "";
  message.className = isError ? "bad" : "muted";
}

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// e.g. "Oct 28, 2:05 PM"
function formatTime(iso) {
  if (!iso) return "";
  return escapeHtml(new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }));
}

// a date-only ISO string ("2015-01-13") as e.g. "Jan 13, 2015"
function formatDate(isoDate) {
  const [y, m, d] = isoDate.split("-").map(Number);
  return new Date(y, m - 1, d).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

function formatCount(n) {
  return (n ?? 0).toLocaleString();
}

// What a running read is doing, from /api/scrape, e.g.
// "4,863 of about 17,100 items (28%) · read from today back to Jan 13, 2015" or "Album 9 of 442"
function progressText(s) {
  const p = s.progress;
  if (s.stopping) return "Stopping...";
  if (p?.phase === "albums") {
    return p.albums_total == null ? "Reading list of albums..."
      : `Album ${formatCount(Math.min(p.albums_done + 1, p.albums_total))} of ${formatCount(p.albums_total)}`;
  }
  if (p?.kind === "changes") return "Syncing...";
  if (p?.kind === "album") {
    if (p.phase === "emptying") return `Emptying ${p.old_title ?? "an album"} from your last Make albums: ${formatCount(p.removed)} of ${formatCount(p.old_total)}`;
    if (p.phase === "adding") return `Album ${p.album} of ${p.albums}: ${formatCount(p.added)} of ${formatCount(p.total)} items added`;
    if (p.phase === "checking") return "Checking the albums from your last Make albums...";
    return "Starting...";
  }
  const count = p?.expected
    ? `${formatCount(p.items)} of about ${formatCount(p.expected)} items (${Math.min(99, Math.floor(100 * p.items / p.expected))}%)`
    : `${formatCount(p?.items)} items`;
  const where = p?.archive ? " · now reading archived items"
    : p?.reached_date ? ` · read from today back to ${formatDate(p.reached_date)}` : "";
  return count + where;
}

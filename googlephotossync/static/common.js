// Helpers shared by the Library page (index.html) and the Profiles page (profiles.html)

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

function formatCount(n) {
  return (n ?? 0).toLocaleString();
}

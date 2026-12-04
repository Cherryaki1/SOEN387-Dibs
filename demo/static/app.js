// Shared helpers for the Dibs test front end. These pages are only clients of the
// API: every rule lives in the service, and these pages just show its answers.
const CFG = window.DIBS_CONFIG;

const FRIENDLY = {
  GARAGE_FULL: "The garage is full.",
  NO_MATCHING_SPOT: "No spot matches your needs right now (e.g. every EV charger is taken).",
  INVALID_STATE: "That is not possible in this ticket's current state.",
  REASSIGN_LIMIT_REACHED: "This visit has used all its reassignments. Please see the attendant.",
  NOT_PAID: "Please pay before leaving.",
  TICKET_ALREADY_USED: "This ticket has already been used to exit.",
  UNAUTHENTICATED: "The ticket or token is not valid.",
  FORBIDDEN: "This device is not allowed to do that here.",
  NOT_FOUND: "Not found, or the ticket does not match.",
  RATE_LIMITED: "Too many requests. Please wait a moment.",
  IDEMPOTENCY_KEY_REUSE: "That retry did not match the original request.",
  SERVICE_UNAVAILABLE: "The service is temporarily unavailable.",
};

function el(id) { return document.getElementById(id); }

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function newKey() {
  if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
  return "k-" + Date.now() + "-" + Math.random().toString(36).slice(2);
}

function money(cents) { return "$" + (cents / 100).toFixed(2); }

function when(iso) { return iso ? new Date(iso).toLocaleTimeString() : ""; }

function message(target, kind, html) {
  el(target).innerHTML = `<div class="msg ${kind}">${html}</div>`;
}

function errorHtml(res) {
  const code = res.data && res.data.error ? res.data.error : "HTTP_" + res.status;
  const text = FRIENDLY[code] || (res.data && res.data.message) || "Request failed.";
  return `${esc(text)} <span class="mono">(${res.status} ${esc(code)}, request ${esc(res.requestId)})</span>`;
}

// Kiosk and operator tokens come from the stand-in identity provider.
async function getToken(role, garage, client) {
  const cacheKey = `dibs.token.${role}.${garage}.${client}`;
  const cached = sessionStorage.getItem(cacheKey);
  if (cached) return cached;
  const res = await fetch(`/token?role=${encodeURIComponent(role)}&garage=${encodeURIComponent(garage)}` +
                          `&client=${encodeURIComponent(client)}`);
  const data = await res.json();
  if (!res.ok) throw new Error(data.message || "could not get a token");
  sessionStorage.setItem(cacheKey, data.token);
  return data.token;
}

async function api(method, path, { token, body, idempotencyKey } = {}) {
  const headers = {};
  if (token) headers["Authorization"] = "Bearer " + token;
  if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  let res;
  try {
    res = await fetch(CFG.api + path, {
      method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch (err) {
    return { status: 0, ok: false, data: { error: "NETWORK", message: "The service could not be reached." },
             requestId: "-" };
  }
  let data = null;
  try { data = await res.json(); } catch (e) { data = null; }
  return {
    status: res.status, ok: res.ok, data,
    requestId: res.headers.get("X-Request-Id"),
    replayed: res.headers.get("Idempotency-Replayed") === "true",
  };
}

// The driver's tickets, as if each phone kept the QR code it was given.
function savedTickets() {
  try { return JSON.parse(localStorage.getItem("dibs.tickets") || "[]"); } catch (e) { return []; }
}

function saveTicket(assignment) {
  const tickets = savedTickets().filter((t) => t.id !== assignment.id);
  tickets.unshift({ id: assignment.id, garage: assignment.garageId, label: assignment.spot.label,
                    level: assignment.spot.level, ticket: assignment.ticket });
  localStorage.setItem("dibs.tickets", JSON.stringify(tickets.slice(0, 20)));
}

// Reading a JWT's payload needs no key: it is signed, not encrypted (Chapter 8).
function ticketClaims(ticket) {
  try {
    const part = ticket.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    return JSON.parse(atob(part + "===".slice((part.length + 3) % 4)));
  } catch (e) { return null; }
}

function assignmentIdOf(ticket) {
  const claims = ticketClaims(ticket);
  return claims && claims.sub ? claims.sub.replace("assignment:", "") : null;
}

function garageOptions(selectId) {
  el(selectId).innerHTML = CFG.garages.map((g) => `<option>${esc(g)}</option>`).join("");
}

function ticketOptions(selectId) {
  const tickets = savedTickets();
  el(selectId).innerHTML = tickets.length
    ? tickets.map((t) => `<option value="${esc(t.id)}">${esc(t.label)} · Level ${esc(t.level)}</option>`).join("")
    : `<option value="">No tickets yet</option>`;
}

// --- Presentation helpers shared by the control app and the devices --------------------------

function statusPill(status) {
  return `<span class="pill ${esc(status)}">${esc(String(status || "").replace(/_/g, " "))}</span>`;
}

function plateHtml(label, level) {
  return `<span class="label">${esc(label)}</span><span class="level">Level ${esc(level)}</span>`;
}

// A decorative 9x9 code drawn from the assignment id, standing in for the printed QR code.
// It carries nothing: the real credential is the signed ticket itself.
function codeHtml(seed) {
  let h = 2166136261;
  for (const c of String(seed)) h = Math.imul(h ^ c.charCodeAt(0), 16777619) >>> 0;
  const cells = [];
  for (let r = 0; r < 9; r++) {
    for (let c = 0; c < 9; c++) {
      const finder = (r < 3 && c < 3) || (r < 3 && c > 5) || (r > 5 && c < 3);
      let on;
      if (finder) on = !(r % 6 === 1 && c % 6 === 1) || (r === 1 && c === 1);
      else { h = Math.imul(h ^ (r * 9 + c), 2654435761) >>> 0; on = (h >>> 28) & 1; }
      cells.push(`<i class="${on ? "" : "o"}"></i>`);
    }
  }
  return `<div class="code" aria-hidden="true">${cells.join("")}</div>`;
}

function ticketById(id) { return savedTickets().find((t) => t.id === id); }

// --- The device switcher: the same choices on every page ---------------------------------------

const DEVICES = [
  ["control", "/", "Control"],
  ["entry", "/entry.html", "Entry kiosk"],
  ["driver", "/driver.html", "Driver app"],
  ["exit", "/exit.html", "Exit gate"],
];

function renderDeviceNav(active, target = "devnav") {
  el(target).innerHTML = DEVICES.map(([key, href, name]) =>
    `<a href="${href}"${key === active ? ' class="active" aria-current="page"' : ""}>${name}</a>`).join("") +
    `<a href="${esc(CFG.provider)}/_admin" target="_blank" rel="noopener" title="The payment provider's controls">Payment ↗</a>` +
    `<a href="${esc(CFG.docs)}" target="_blank" rel="noopener" title="Swagger UI for the v1.0 and v1.1 contracts">API docs ↗</a>`;
}

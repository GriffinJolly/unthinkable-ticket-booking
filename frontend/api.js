/*
 * Talking to the API, and the two or three formatting jobs every screen needs.
 *
 * Imported by app.js and by claim.js. Kept separate because the claim page is
 * reached straight from an email and has to work without loading the whole app.
 */

const TOKEN_KEY = "tickets.token";
const USER_KEY = "tickets.user";

/* Carries the HTTP status and the raw `detail`, because some callers need more
 * than a message - a 409 from POST /api/holds names the seats that went. */
export class ApiError extends Error {
  constructor(message, status, detail) {
    super(message);
    this.status = status;
    this.detail = detail;
  }
}

// ---------------------------------------------------------------------------
// Session
// ---------------------------------------------------------------------------

/* The token lives in localStorage, which means it is readable by any script on
 * this origin. An httpOnly cookie would not be, and is what a production build
 * should use; it needs CSRF protection to go with it, which is a whole extra
 * mechanism the brief does not ask for. Written down in the README rather than
 * left as an unexplained choice. */
export function getSession() {
  const token = localStorage.getItem(TOKEN_KEY);
  const raw = localStorage.getItem(USER_KEY);
  if (!token || !raw) return null;
  try {
    return { token, user: JSON.parse(raw) };
  } catch {
    clearSession();
    return null;
  }
}

export function setSession(payload) {
  localStorage.setItem(TOKEN_KEY, payload.token);
  localStorage.setItem(USER_KEY, JSON.stringify(payload.user));
}

export function clearSession() {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(USER_KEY);
}

// ---------------------------------------------------------------------------
// Requests
// ---------------------------------------------------------------------------

function authHeaders() {
  const session = getSession();
  return session ? { Authorization: "Bearer " + session.token } : {};
}

/* Pull something printable out of a FastAPI error body.
 *
 * There are three shapes to cope with: a plain string detail from HTTPException,
 * an object detail (the seat conflict uses one to carry the seat ids), and the
 * array of field errors pydantic produces on a 422. Without the third case a
 * validation failure shows up as "[object Object]", which is a miserable thing
 * to debug from. */
function messageFrom(data, status) {
  const detail = data && data.detail;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail.message === "string") return detail.message;
  if (Array.isArray(detail) && detail.length) {
    return detail.map((item) => item.msg || String(item)).join("; ");
  }
  return "Request failed (" + status + ").";
}

async function request(method, path, body) {
  const options = { method, headers: { ...authHeaders() } };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }

  const response = await fetch(path, options);

  // 204 has no body at all, and calling .json() on it throws.
  if (response.status === 204) return null;

  const text = await response.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = null;
    }
  }

  if (!response.ok) {
    // An expired or tampered token should drop the stale session rather than
    // leaving the UI insisting you are signed in while every call 401s.
    if (response.status === 401 && getSession()) clearSession();
    throw new ApiError(messageFrom(data, response.status), response.status,
                       data && data.detail);
  }

  return data;
}

export const get = (path) => request("GET", path);
export const post = (path, body) => request("POST", path, body);
export const del = (path) => request("DELETE", path);

/* Fetch binary (the ticket QR). The PNG endpoint is owner-scoped, so it needs
 * the Authorization header, which a plain <img src> cannot send. */
export async function blobUrl(path) {
  const response = await fetch(path, { headers: authHeaders() });
  if (!response.ok) throw new ApiError("Could not load the QR code.", response.status);
  return URL.createObjectURL(await response.blob());
}

// ---------------------------------------------------------------------------
// Formatting
// ---------------------------------------------------------------------------

const rupees = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  minimumFractionDigits: 0,
  maximumFractionDigits: 2,
});

/* Prices arrive as integer paise. Dividing here, at the last possible moment,
 * is the whole point of storing minor units: no arithmetic in the system ever
 * touches a float. */
export function money(minor) {
  return rupees.format((minor || 0) / 100);
}

export function dateTime(epochSeconds) {
  return new Date(epochSeconds * 1000).toLocaleString(undefined, {
    weekday: "short",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function clock(seconds) {
  const safe = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(safe / 60);
  return minutes + ":" + String(safe % 60).padStart(2, "0");
}

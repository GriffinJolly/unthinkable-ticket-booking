/*
 * The whole customer, organiser and admin UI.
 *
 * Vanilla JS on purpose. The submission guidelines ask for minimal dependencies
 * and nothing extra beyond what is required, and this is a handful of screens
 * plus one seat grid - a framework would mean a build step, a lockfile and a
 * bundle, for markup that fits in one file.
 *
 * Structure, top to bottom:
 *   1. DOM helpers and toasts
 *   2. view lifecycle (so a view can register cleanup for its timers/streams)
 *   3. header
 *   4. one function per screen
 *   5. the router
 */

import * as api from "./api.js";

const view = document.getElementById("view");
const trayHost = document.getElementById("tray");
const toastHost = document.getElementById("toasts");

/* Mirrors seats.MAX_SEATS_PER_BOOKING. Duplicated deliberately: this copy makes
 * the button go grey at eight, the server's copy is what actually enforces it.
 * If they ever disagree the server wins, which is the right way round. */
const MAX_SEATS = 8;

// ---------------------------------------------------------------------------
// 1. DOM helpers
// ---------------------------------------------------------------------------

/* el("button", { class: "primary", onclick: fn }, "Hold seats")
 *
 * Children are appended as text nodes unless they are already Nodes, which
 * means no string concatenation into innerHTML anywhere in this file, and
 * therefore no way for a venue name to become script. */
function el(tag, attrs, ...children) {
  const node = document.createElement(tag);

  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "for") node.htmlFor = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "value") node.value = value;
    else node.setAttribute(key, value === true ? "" : String(value));
  }

  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function toast(message, kind) {
  const node = el("div", { class: "toast" + (kind ? " " + kind : "") }, message);
  toastHost.append(node);
  setTimeout(() => node.remove(), 5200);
}

function field(labelText, control) {
  const id = "f" + Math.random().toString(36).slice(2, 8);
  control.id = id;
  return el("div", { class: "field" }, el("label", { for: id }, labelText), control);
}

function go(hash) {
  location.hash = hash;
}

// ---------------------------------------------------------------------------
// 2. View lifecycle
// ---------------------------------------------------------------------------

/* Views open EventSource connections and start intervals. Without somewhere to
 * hand those back, leaving the seat map would leave its stream and its clock
 * running for the rest of the session - and after ten navigations there would be
 * ten of each, all still firing. */
let cleanups = [];

function onCleanup(fn) {
  cleanups.push(fn);
}

function runCleanups() {
  for (const fn of cleanups.splice(0)) {
    try {
      fn();
    } catch (error) {
      console.error("cleanup failed", error);
    }
  }
}

function setTray(node) {
  trayHost.replaceChildren(node || "");
}

function show(...nodes) {
  view.replaceChildren(...nodes.flat(Infinity).filter(Boolean));
}

function loading() {
  show(el("p", { class: "muted" }, "Loading…"));
}

function failure(error) {
  console.error(error);
  show(el("div", { class: "notice" }, error.message || "Something went wrong."));
}

function pageHead(title, blurb) {
  return el("div", { class: "page-head" },
    el("h1", {}, title),
    blurb && el("p", {}, blurb));
}

// ---------------------------------------------------------------------------
// 3. Header
// ---------------------------------------------------------------------------

const HOME_FOR_ROLE = { customer: "#/shows", organiser: "#/organiser", admin: "#/admin" };

function renderHeader() {
  const session = api.getSession();
  const role = session ? session.user.role : null;
  const here = location.hash || "#/shows";

  const links = [["#/shows", "Shows"]];
  if (role === "customer") links.push(["#/bookings", "My bookings"], ["#/waitlist", "My waitlists"]);
  if (role === "organiser") links.push(["#/organiser", "My shows"]);
  if (role === "admin") links.push(["#/admin", "Venues"]);
  links.push(["#/scan", "Gate check-in"]);

  document.getElementById("nav").replaceChildren(
    ...links.map(([href, label]) =>
      el("a", { href, class: here.startsWith(href) ? "on" : "" }, label))
  );

  document.getElementById("who").replaceChildren(
    session
      ? el("div", {},
          el("strong", {}, session.user.full_name),
          el("span", {}, session.user.role, " · "),
          el("button", { class: "link", onclick: signOut }, "Sign out"))
      : el("a", { href: "#/signin" }, "Sign in")
  );
}

function signOut() {
  api.clearSession();
  toast("Signed out.");
  go("#/shows");
  renderHeader();
}

/* Set when someone is bounced to the sign-in screen, so they land back where
 * they were trying to go rather than on the home page. */
let afterSignIn = null;

function requireRole(role) {
  const session = api.getSession();
  if (session && session.user.role === role) return session;

  afterSignIn = location.hash;
  show(
    pageHead("Sign in required", "This screen is for " + role + " accounts."),
    el("p", {}, el("a", { href: "#/signin" }, "Sign in or create an account"))
  );
  return null;
}

// ---------------------------------------------------------------------------
// 4a. Sign in / register
// ---------------------------------------------------------------------------

const DEMO_ACCOUNTS = [
  ["ravi@example.com", "customer"],
  ["priya@example.com", "customer"],
  ["organiser@tickets.dev", "organiser"],
  ["admin@tickets.dev", "admin"],
];

function signInView() {
  const email = el("input", { type: "email", autocomplete: "username", required: true });
  const password = el("input", { type: "password", autocomplete: "current-password", required: true });

  async function submitSignIn(event) {
    event.preventDefault();
    try {
      const payload = await api.post("/api/auth/login", {
        email: email.value,
        password: password.value,
      });
      api.setSession(payload);
      renderHeader();
      toast("Welcome back, " + payload.user.full_name + ".", "good");
      const target = afterSignIn && afterSignIn !== "#/signin"
        ? afterSignIn
        : HOME_FOR_ROLE[payload.user.role];
      afterSignIn = null;
      go(target);
      // Landing on the same hash we are already on fires no hashchange, so
      // nudge the router directly.
      route();
    } catch (error) {
      toast(error.message, "bad");
    }
  }

  const newName = el("input", { required: true });
  const newEmail = el("input", { type: "email", required: true });
  const newPassword = el("input", { type: "password", minlength: 8, required: true });
  const newRole = el("select", {},
    el("option", { value: "customer" }, "Customer — book seats"),
    el("option", { value: "organiser" }, "Organiser — list shows"));

  async function submitRegister(event) {
    event.preventDefault();
    try {
      const payload = await api.post("/api/auth/register", {
        full_name: newName.value,
        email: newEmail.value,
        password: newPassword.value,
        role: newRole.value,
      });
      api.setSession(payload);
      renderHeader();
      toast("Account created.", "good");
      go(HOME_FOR_ROLE[payload.user.role]);
      route();
    } catch (error) {
      toast(error.message, "bad");
    }
  }

  show(
    pageHead("Sign in", "Customers book seats. Organisers list shows and see revenue. Admins build venues."),
    el("div", { class: "grid2" },
      el("form", { class: "card", onsubmit: submitSignIn },
        el("h2", {}, "Sign in"),
        el("hr", { class: "tear" }),
        field("Email", email),
        field("Password", password),
        el("button", { class: "primary", type: "submit" }, "Sign in"),
        el("hr", { class: "tear" }),
        el("p", { class: "eyebrow" }, "Demo accounts from seed.py"),
        el("div", { class: "row" },
          ...DEMO_ACCOUNTS.map(([address, role]) =>
            el("button", {
              type: "button",
              class: "ghost tiny",
              onclick: () => {
                email.value = address;
                password.value = "password123";
              },
            }, role))),
        el("p", { class: "small muted" }, "Each fills in the form; password is password123.")),

      el("form", { class: "card", onsubmit: submitRegister },
        el("h2", {}, "Create an account"),
        el("hr", { class: "tear" }),
        field("Full name", newName),
        field("Email", newEmail),
        field("Password (8 characters or more)", newPassword),
        field("I am a", newRole),
        el("button", { type: "submit" }, "Create account")))
  );
}

// ---------------------------------------------------------------------------
// 4b. Browse shows
// ---------------------------------------------------------------------------

/* Filters live in the hash query string rather than in a variable, so a filtered
 * listing can be linked, bookmarked and reloaded. */
function browseView(params) {
  loading();

  const search = el("input", { type: "search", placeholder: "Title or description", value: params.get("search") || "" });
  const kind = el("select", {},
    el("option", { value: "" }, "Movies and concerts"),
    el("option", { value: "movie" }, "Movies"),
    el("option", { value: "concert" }, "Concerts"));
  const city = el("select", {}, el("option", { value: "" }, "Everywhere"));
  kind.value = params.get("kind") || "";

  function apply() {
    const next = new URLSearchParams();
    if (search.value.trim()) next.set("search", search.value.trim());
    if (kind.value) next.set("kind", kind.value);
    if (city.value) next.set("city", city.value);
    const query = next.toString();
    go("#/shows" + (query ? "?" + query : ""));
  }

  const query = new URLSearchParams();
  for (const key of ["kind", "city", "search"]) {
    if (params.get(key)) query.set(key, params.get(key));
  }

  api.get("/api/shows" + (query.toString() ? "?" + query : ""))
    .then((data) => {
      city.replaceChildren(
        el("option", { value: "" }, "Everywhere"),
        ...data.cities.map((name) => el("option", { value: name }, name)));
      city.value = params.get("city") || "";

      const cards = data.shows.map((item) =>
        el("button", { class: "show-card", onclick: () => go("#/show/" + item.id) },
          el("span", { class: "pill" + (item.kind === "concert" ? " hot" : "") }, item.kind),
          el("h3", {}, item.title),
          el("div", { class: "where" }, item.venue_name, " · ", item.city),
          el("div", { class: "when" }, api.dateTime(item.starts_at)),
          el("footer", {},
            el("span", { class: "price" }, "from ", api.money(item.from_price_minor)),
            item.sold_out
              ? el("span", { class: "pill hot" }, "Sold out")
              : el("span", { class: "small muted" },
                  item.available_seats, " of ", item.total_seats, " left"))));

      show(
        pageHead("What's on", "Pick a show to see its seat map. Availability updates live."),
        el("div", { class: "filters" },
          field("Search", search),
          field("Type", kind),
          field("City", city),
          el("div", { class: "field" }, el("button", { class: "primary", onclick: apply }, "Filter"))),
        cards.length
          ? el("div", { class: "shows" }, cards)
          : el("div", { class: "notice" }, "No shows match that. Try clearing the filters."));

      search.addEventListener("keydown", (event) => {
        if (event.key === "Enter") apply();
      });
      kind.addEventListener("change", apply);
      city.addEventListener("change", apply);
    })
    .catch(failure);
}

// ---------------------------------------------------------------------------
// 4c. Seat map
// ---------------------------------------------------------------------------

async function seatMapView(showId) {
  loading();

  let data;
  try {
    data = await api.get("/api/shows/" + showId + "/seatmap");
  } catch (error) {
    return failure(error);
  }

  const session = api.getSession();
  const isCustomer = session && session.user.role === "customer";

  // seat_id -> the <button> for it, and seat_id -> its current state. Two maps
  // rather than a re-render, because a live update touches one or two seats out
  // of several hundred and rebuilding the grid would lose scroll and selection.
  const cells = new Map();
  const state = new Map();
  const selected = new Map();
  const sectionViews = [];

  function seatLabel(seat) {
    return seat.row_label + seat.seat_number;
  }

  function paint(seatId) {
    const cell = cells.get(seatId);
    const current = state.get(seatId);
    if (!cell || !current) return;

    const classes = ["seat"];
    if (selected.has(seatId)) classes.push("sel");
    else if (current.mine) classes.push("mine");
    else if (current.status === "held") classes.push("held");
    else if (current.status === "booked") classes.push("booked");

    cell.className = classes.join(" ");
    cell.disabled = current.status !== "available";
    cell.title = current.mine
      ? "Yours"
      : { available: "Available", held: "Someone is checking out", booked: "Booked" }[current.status];
  }

  /* Section counters and the waitlist button both depend on how many seats are
   * free right now, so they are recomputed from `state` instead of trusting the
   * numbers that came with the first fetch. */
  function refreshSections() {
    for (const section of sectionViews) {
      let available = 0;
      for (const seatId of section.seatIds) {
        if (state.get(seatId).status === "available") available += 1;
      }
      section.countEl.replaceChildren(
        available ? available + " available" : "Sold out");
      section.countEl.className = available ? "small muted" : "pill hot";
      section.actionEl.replaceChildren(
        available === 0 && isCustomer ? waitlistButton(section) : "");
    }
  }

  function waitlistButton(section) {
    return el("button", {
      class: "ghost tiny",
      onclick: async (event) => {
        event.target.disabled = true;
        try {
          const entry = await api.post("/api/waitlist", {
            show_id: Number(showId),
            section_id: section.id,
          });
          toast("You are #" + entry.position + " in the queue for " + entry.section_name +
                ". We will email you if a seat frees up.", "good");
        } catch (error) {
          toast(error.message, "bad");
          event.target.disabled = false;
        }
      },
    }, "Join the waitlist");
  }

  function toggle(seat) {
    if (!isCustomer) {
      afterSignIn = location.hash;
      toast("Sign in with a customer account to choose seats.", "bad");
      return go("#/signin");
    }
    if (selected.has(seat.seat_id)) {
      selected.delete(seat.seat_id);
    } else {
      if (selected.size >= MAX_SEATS) {
        return toast("Up to " + MAX_SEATS + " seats in one booking.", "bad");
      }
      selected.set(seat.seat_id, seat);
    }
    paint(seat.seat_id);
    renderTray();
  }

  // --- build the grid ---
  const blocks = data.sections.map((section) => {
    const seatIds = [];

    const rows = section.rows.map((row) =>
      el("div", { class: "seat-row" },
        el("span", { class: "rl" }, row.row_label),
        ...row.seats.map((seat) => {
          const enriched = {
            seat_id: seat.seat_id,
            label: seatLabel(seat),
            price_minor: section.price_minor,
            section_name: section.name,
          };
          const cell = el("button", {
            type: "button",
            "aria-label": section.name + " " + enriched.label,
            onclick: () => toggle(enriched),
          }, seat.seat_number);

          cells.set(seat.seat_id, cell);
          state.set(seat.seat_id, { status: seat.status, mine: seat.mine, section });
          seatIds.push(seat.seat_id);
          paint(seat.seat_id);
          return cell;
        })));

    const countEl = el("span", {});
    const actionEl = el("span", {});
    sectionViews.push({ id: section.section_id, name: section.name, seatIds, countEl, actionEl });

    return el("div", { class: "section-block" },
      el("div", { class: "section-head" },
        el("div", {},
          el("h3", {}, section.name),
          el("span", { class: "price" }, api.money(section.price_minor), " per seat")),
        el("div", { class: "row" }, countEl, actionEl)),
      el("div", { class: "seat-scroll" }, el("div", { class: "seat-rows" }, rows)));
  });

  // --- the sticky tray ---
  function renderTray() {
    if (!selected.size) return setTray(null);

    const picked = [...selected.values()];
    const total = picked.reduce((sum, seat) => sum + seat.price_minor, 0);

    setTray(el("div", { class: "tray" },
      el("div", { class: "wrap" },
        el("div", {},
          el("div", { class: "eyebrow" }, picked.length === 1 ? "1 seat" : picked.length + " seats"),
          el("div", { class: "seats" }, picked.map((seat) => seat.label).join("  "))),
        el("button", { class: "ghost", onclick: () => { selected.clear(); repaintAll(); renderTray(); } }, "Clear"),
        el("div", { class: "total" }, api.money(total)),
        el("button", { class: "primary", onclick: hold }, "Hold these seats"))));
  }

  function repaintAll() {
    for (const seatId of cells.keys()) paint(seatId);
  }

  async function hold() {
    const seatIds = [...selected.keys()];
    try {
      const created = await api.post("/api/holds", { show_id: Number(showId), seat_ids: seatIds });
      selected.clear();
      go("#/checkout/" + encodeURIComponent(created.hold_group));
    } catch (error) {
      // The 409 body names the seats that went, which is the difference between
      // "seats C4, C5 just went" and a shrug. Drop exactly those from the
      // selection and resync, so the customer keeps the rest of their choice.
      const taken = error.detail && error.detail.unavailable_seat_ids;
      if (Array.isArray(taken)) {
        const labels = taken
          .map((id) => selected.get(id))
          .filter(Boolean)
          .map((seat) => seat.label);
        for (const id of taken) selected.delete(id);
        toast(labels.length
          ? labels.join(", ") + " just went. Your other seats are still selected."
          : error.message, "bad");
      } else {
        toast(error.message, "bad");
      }
      await resync();
      renderTray();
    }
  }

  // --- live updates ---
  function applyUpdates(updates) {
    let lostSelection = 0;

    for (const update of updates) {
      const current = state.get(update.seat_id);
      if (!current || current.status === update.status) continue;

      // The stream carries public status only, never whose seat it is - so a
      // seat that stops being ours cannot stay flagged "mine".
      state.set(update.seat_id, {
        status: update.status,
        mine: current.mine && update.status !== "available",
        section: current.section,
      });

      if (update.status !== "available" && selected.delete(update.seat_id)) lostSelection += 1;

      paint(update.seat_id);
      const cell = cells.get(update.seat_id);
      if (cell) {
        cell.classList.remove("flash");
        // Reading offsetWidth restarts the animation; without it a seat that
        // changes twice in a row only flashes once.
        void cell.offsetWidth;
        cell.classList.add("flash");
      }
    }

    if (lostSelection) {
      toast(lostSelection + (lostSelection === 1 ? " seat was" : " seats were") +
            " taken while you were choosing.", "bad");
      renderTray();
    }
    refreshSections();
  }

  const stream = new EventSource("/api/shows/" + showId + "/stream");
  stream.onmessage = (event) => {
    const message = JSON.parse(event.data);
    if (message.type === "seats") applyUpdates(message.seats);
  };
  /* EventSource retries on its own, so an error is worth a console line and
   * nothing more - throwing a banner up every time a laptop sleeps would be
   * noise. The resync below is what actually recovers the state. */
  stream.onerror = () => console.warn("seat stream dropped; EventSource will retry");
  onCleanup(() => stream.close());

  /* A backgrounded tab has its timers throttled and can miss messages, and the
   * broker drops updates for a subscriber whose queue filled up. Either way the
   * fix is the same: refetch the map when the tab comes back. */
  async function resync() {
    try {
      const fresh = await api.get("/api/shows/" + showId + "/seatmap");
      const updates = [];
      for (const section of fresh.sections) {
        for (const row of section.rows) {
          for (const seat of row.seats) {
            const current = state.get(seat.seat_id);
            if (current) current.mine = seat.mine;
            updates.push({ seat_id: seat.seat_id, status: seat.status });
          }
        }
      }
      applyUpdates(updates);
      repaintAll();
    } catch (error) {
      console.warn("resync failed", error);
    }
  }

  const onVisible = () => {
    if (document.visibilityState === "visible") resync();
  };
  document.addEventListener("visibilitychange", onVisible);
  onCleanup(() => document.removeEventListener("visibilitychange", onVisible));
  onCleanup(() => setTray(null));

  show(
    el("div", { class: "page-head" },
      el("span", { class: "pill" }, data.show.kind),
      el("h1", {}, data.show.title),
      el("p", {}, data.show.venue_name, " · ", data.show.city, " · ", api.dateTime(data.show.starts_at)),
      data.show.description && el("p", { class: "small muted" }, data.show.description)),

    el("div", { class: "card" },
      el("div", { class: "legend" },
        el("span", {}, el("i", { style: "background:var(--card)" }), "Available"),
        el("span", {}, el("i", { style: "background:var(--accent);border-color:var(--accent)" }), "Selected"),
        el("span", {}, el("i", { style: "background:var(--held-soft);border-color:#e7cf9d" }), "Someone is checking out"),
        el("span", {}, el("i", { style: "background:#e8e2d8" }), "Booked"),
        el("span", {}, el("i", { style: "background:var(--mine-soft);border-color:#b6d5c9" }), "Yours")),
      el("hr", { class: "tear" }),
      el("div", { class: "screen" }, data.show.kind === "concert" ? "Stage" : "Screen"),
      blocks,
      el("hr", { class: "tear" }),
      el("p", { class: "small muted" },
        "Holding seats reserves them for ",
        Math.round(data.hold_ttl_seconds / 60) === 1
          ? "1 minute"
          : Math.round(data.hold_ttl_seconds / 60) + " minutes",
        ". If you do not finish paying, they go back on sale automatically."))
  );

  refreshSections();
}

// ---------------------------------------------------------------------------
// 4d. Checkout
// ---------------------------------------------------------------------------

async function checkoutView(holdGroup) {
  if (!requireRole("customer")) return;
  loading();

  let hold;
  try {
    hold = await api.get("/api/holds/" + encodeURIComponent(holdGroup));
  } catch (error) {
    if (error.status === 410 || error.status === 404) {
      return show(
        pageHead("Those seats are back on sale"),
        el("div", { class: "notice" },
          "The hold ran out before checkout finished, so the seats were released for " +
          "someone else. Nothing was charged."),
        el("p", {}, el("a", { href: "#/shows" }, "Browse shows again")));
    }
    return failure(error);
  }

  /* Count down against a deadline derived from the server's own
   * seconds_remaining, not from expires_at compared to Date.now(). A browser
   * clock that is five minutes fast would otherwise show a timer that has
   * already expired on a hold that is perfectly alive. */
  const deadline = Date.now() + hold.seconds_remaining * 1000;
  const timerEl = el("div", { class: "countdown" }, api.clock(hold.seconds_remaining));
  const confirmButton = el("button", { class: "primary", onclick: confirm }, "Confirm booking");
  const statusEl = el("div", {});

  let settled = false; // true once booked or released - stops the timer and the beacon

  const ticker = setInterval(() => {
    const left = Math.round((deadline - Date.now()) / 1000);
    timerEl.replaceChildren(api.clock(left));
    timerEl.className = "countdown" + (left <= 60 ? " urgent" : "");
    if (left <= 0) {
      clearInterval(ticker);
      settled = true;
      confirmButton.disabled = true;
      statusEl.replaceChildren(el("div", { class: "notice" },
        "Time is up - the seats have been released. ",
        el("a", { href: "#/show/" + hold.show.id }, "Choose again")));
    }
  }, 1000);
  onCleanup(() => clearInterval(ticker));

  /* Closing the tab should return the seats now, not in ten minutes. keepalive
   * lets the request outlive the page; DELETE with an Authorization header is
   * why this is not sendBeacon, which can do neither.
   *
   * Best-effort by design. It does not fire if the tab crashes or the machine
   * sleeps, and that is precisely why the TTL is the real mechanism and this is
   * only a courtesy. */
  const releaseOnExit = () => {
    if (settled) return;
    const session = api.getSession();
    if (!session) return;
    fetch("/api/holds/" + encodeURIComponent(holdGroup), {
      method: "DELETE",
      headers: { Authorization: "Bearer " + session.token },
      keepalive: true,
    }).catch(() => {});
  };
  window.addEventListener("pagehide", releaseOnExit);
  onCleanup(() => window.removeEventListener("pagehide", releaseOnExit));

  async function confirm() {
    confirmButton.disabled = true;
    try {
      const booking = await api.post("/api/bookings", { hold_group: holdGroup });
      settled = true;
      clearInterval(ticker);
      toast("Booked. Reference " + booking.reference + ".", "good");
      await confirmationView(booking);
    } catch (error) {
      toast(error.message, "bad");
      confirmButton.disabled = false;
    }
  }

  async function release() {
    settled = true;
    clearInterval(ticker);
    try {
      await api.del("/api/holds/" + encodeURIComponent(holdGroup));
      toast("Seats released.");
    } catch (error) {
      toast(error.message, "bad");
    }
    go("#/show/" + hold.show.id);
  }

  show(
    pageHead("Checkout", "Your seats are held while this clock runs."),
    el("div", { class: "grid2" },
      el("div", { class: "card" },
        el("div", { class: "eyebrow" }, "Holding"),
        el("h2", {}, hold.show.title),
        el("p", { class: "muted small" },
          hold.show.venue_name, " · ", hold.show.city, " · ", api.dateTime(hold.show.starts_at)),
        el("hr", { class: "tear" }),
        el("table", {},
          el("tbody", {},
            ...hold.seats.map((seat) =>
              el("tr", {},
                el("td", { class: "mono" }, seat.label),
                el("td", { class: "muted" }, seat.section_name),
                el("td", { class: "num mono" }, api.money(seat.price_minor)))),
            el("tr", {},
              el("td", {}, el("strong", {}, "Total")),
              el("td", {}),
              el("td", { class: "num mono" }, el("strong", {}, api.money(hold.total_minor)))))),
        el("hr", { class: "tear" }),
        el("div", { class: "row" },
          confirmButton,
          el("button", { class: "ghost", onclick: release }, "Release seats")),
        el("p", { class: "small muted" },
          "There is no payment step in this build - confirming stands in for a " +
          "successful payment, and issues the ticket."),
        statusEl),

      el("div", { class: "card" },
        el("div", { class: "eyebrow" }, "Time left to pay"),
        timerEl,
        el("hr", { class: "tear" }),
        el("p", { class: "small muted" },
          "Nobody else can take these seats while the clock runs. When it hits " +
          "zero they go back on sale automatically, whether or not this page is " +
          "still open.")))
  );
}

async function confirmationView(booking) {
  const stub = el("div", { class: "stub" },
    el("div", {},
      el("div", { class: "eyebrow" }, "Booking reference"),
      el("div", { class: "ref" }, booking.reference),
      el("hr", { class: "tear" }),
      el("h2", {}, booking.show_title),
      el("p", { class: "muted small" }, booking.venue_name, " · ", api.dateTime(booking.starts_at)),
      el("p", {}, el("span", { class: "mono" }, booking.seats.join(", ")),
        " · ", el("strong", {}, api.money(booking.total_minor)))),
    el("div", { class: "muted small" }, "Loading QR…"));

  show(
    pageHead("You're in", "The ticket and its QR code have been emailed to you."),
    stub,
    el("p", { class: "small muted" },
      "Running in file mail mode? The email is sitting in the outbox/ folder as " +
      "a .eml file - open it in any mail client and the QR is inline."),
    el("p", {}, el("a", { href: "#/bookings" }, "See all my bookings")));

  try {
    const url = await api.blobUrl("/api/bookings/" + booking.booking_id + "/qr.png");
    stub.lastChild.replaceWith(el("img", { class: "qr", src: url, alt: "Ticket QR code" }));
    // Revoking matters: without it every QR viewed in a session pins its blob
    // in memory until the tab closes.
    onCleanup(() => URL.revokeObjectURL(url));
  } catch (error) {
    stub.lastChild.replaceWith(el("div", { class: "muted small" }, "QR unavailable."));
  }
}

// ---------------------------------------------------------------------------
// 4e. Booking history
// ---------------------------------------------------------------------------

async function bookingsView() {
  if (!requireRole("customer")) return;
  loading();

  let data;
  try {
    data = await api.get("/api/bookings");
  } catch (error) {
    return failure(error);
  }

  if (!data.bookings.length) {
    return show(
      pageHead("My bookings"),
      el("div", { class: "notice" },
        "Nothing booked yet. ", el("a", { href: "#/shows" }, "Find a show")));
  }

  const cards = data.bookings.map((booking) => {
    const qrHost = el("div", {});
    let qrUrl = null;

    const qrButton = el("button", {
      class: "ghost tiny",
      onclick: async () => {
        if (qrUrl) {
          qrHost.replaceChildren();
          URL.revokeObjectURL(qrUrl);
          qrUrl = null;
          qrButton.replaceChildren("Show QR");
          return;
        }
        try {
          qrUrl = await api.blobUrl("/api/bookings/" + booking.id + "/qr.png");
          qrHost.replaceChildren(el("img", { class: "qr", src: qrUrl, alt: "Ticket QR code" }));
          qrButton.replaceChildren("Hide QR");
          onCleanup(() => qrUrl && URL.revokeObjectURL(qrUrl));
        } catch (error) {
          toast(error.message, "bad");
        }
      },
    }, "Show QR");

    const cancelButton = el("button", {
      class: "ghost tiny",
      onclick: async () => {
        if (!window.confirm("Cancel " + booking.reference + "? The seats go to anyone waiting.")) return;
        cancelButton.disabled = true;
        try {
          const result = await api.post("/api/bookings/" + booking.id + "/cancel");
          toast(result.seats_offered_to_waitlist
            ? result.seats_released + " released, " + result.seats_offered_to_waitlist +
              " offered to people on the waitlist."
            : result.seats_released + " seat(s) released and back on sale.", "good");
          bookingsView();
        } catch (error) {
          toast(error.message, "bad");
          cancelButton.disabled = false;
        }
      },
    }, "Cancel booking");

    return el("div", { class: "card" },
      el("div", { class: "spread" },
        el("div", {},
          el("div", { class: "eyebrow" }, booking.reference),
          el("h3", {}, booking.show_title),
          el("p", { class: "muted small" },
            booking.venue_name, " · ", booking.city, " · ", api.dateTime(booking.starts_at))),
        el("span", { class: "pill " + (booking.state === "confirmed" ? "good" : "") }, booking.state)),
      el("hr", { class: "tear" }),
      el("div", { class: "spread" },
        el("span", { class: "mono" }, booking.seats.join(", ") || "—"),
        el("strong", { class: "mono" }, api.money(booking.total_minor))),
      el("hr", { class: "tear" }),
      el("div", { class: "row" },
        booking.state === "confirmed" && qrButton,
        booking.can_cancel && cancelButton,
        booking.state === "confirmed" && !booking.can_cancel &&
          el("span", { class: "small muted" }, "Too late to cancel — the show has started.")),
      qrHost);
  });

  show(
    pageHead("My bookings", "Newest first. Cancelling frees the seats — anyone on that section's waitlist is offered them first."),
    el("div", { class: "stack" }, cards));
}

// ---------------------------------------------------------------------------
// 4f. My waitlists
// ---------------------------------------------------------------------------

async function waitlistView() {
  if (!requireRole("customer")) return;
  loading();

  let data;
  try {
    data = await api.get("/api/waitlist/mine");
  } catch (error) {
    return failure(error);
  }

  if (!data.entries.length) {
    return show(
      pageHead("My waitlists"),
      el("div", { class: "notice" },
        "You are not waiting for anything. Open a sold-out section's seat map and " +
        "you can join its queue there."));
  }

  const cards = data.entries.map((entry) => {
    const body = [
      el("div", { class: "spread" },
        el("div", {},
          el("div", { class: "eyebrow" }, entry.section_name),
          el("h3", {}, entry.show_title),
          el("p", { class: "muted small" },
            entry.venue_name, " · ", api.dateTime(entry.starts_at))),
        entry.state === "offered"
          ? el("span", { class: "pill warn" }, "Seat offered")
          : el("span", { class: "pill" }, "Position " + entry.position)),
    ];

    if (entry.offer_token && entry.offer_seconds_remaining > 0) {
      // Live offer. The same countdown discipline as checkout: derive a deadline
      // from the server's remaining seconds rather than trusting the local clock.
      const deadline = Date.now() + entry.offer_seconds_remaining * 1000;
      const timerEl = el("span", { class: "mono" }, api.clock(entry.offer_seconds_remaining));
      const claimButton = el("button", {
        class: "primary tiny",
        onclick: async () => {
          claimButton.disabled = true;
          try {
            const booking = await api.post("/api/waitlist/offers/claim", { token: entry.offer_token });
            toast("Seat claimed. Reference " + booking.reference + ".", "good");
            go("#/bookings");
          } catch (error) {
            toast(error.message, "bad");
            waitlistView();
          }
        },
      }, "Claim this seat");

      const ticker = setInterval(() => {
        const left = Math.round((deadline - Date.now()) / 1000);
        timerEl.replaceChildren(api.clock(left));
        if (left <= 0) {
          clearInterval(ticker);
          claimButton.disabled = true;
          timerEl.replaceChildren("expired");
        }
      }, 1000);
      onCleanup(() => clearInterval(ticker));

      body.push(
        el("hr", { class: "tear" }),
        el("div", { class: "notice" },
          el("p", {}, el("strong", {}, "A seat has come free and it is yours to take.")),
          el("div", { class: "row" },
            claimButton,
            el("span", { class: "small" }, "Expires in ", timerEl),
            el("a", { class: "small", href: "claim.html?token=" + encodeURIComponent(entry.offer_token) },
              "open the emailed page"))));
    } else {
      body.push(
        el("hr", { class: "tear" }),
        el("div", { class: "row" },
          el("span", { class: "small muted" },
            "We will email you the moment a seat frees up, with a link that is " +
            "yours alone for a few minutes."),
          el("button", {
            class: "ghost tiny",
            onclick: async () => {
              try {
                await api.del("/api/waitlist/" + entry.entry_id);
                toast("Left the queue.");
                waitlistView();
              } catch (error) {
                toast(error.message, "bad");
              }
            },
          }, "Leave queue")));
    }

    return el("div", { class: "card" }, body);
  });

  show(
    pageHead("My waitlists", "Position 1 means you are next in line for that section."),
    el("div", { class: "stack" }, cards));
}

// ---------------------------------------------------------------------------
// 4g. Organiser
// ---------------------------------------------------------------------------

async function organiserView() {
  if (!requireRole("organiser")) return;
  loading();

  let venues, mine;
  try {
    [venues, mine] = await Promise.all([
      api.get("/api/venues"),
      api.get("/api/organiser/shows"),
    ]);
  } catch (error) {
    return failure(error);
  }

  // --- new show form ---
  const title = el("input", { required: true });
  const kind = el("select", {},
    el("option", { value: "movie" }, "Movie"),
    el("option", { value: "concert" }, "Concert"));
  const startsAt = el("input", { type: "datetime-local", required: true });
  const description = el("textarea", { rows: 2 });
  const venueSelect = el("select", {},
    ...venues.venues.map((venue) =>
      el("option", { value: venue.id },
        venue.name + " — " + venue.city + " (" + venue.total_seats + " seats)")));
  const priceHost = el("div", {});

  /* One price input per section of the chosen venue. The API rejects a show that
   * leaves any section unpriced, so the form is generated from the venue rather
   * than being a fixed pair of Premium/Standard boxes. */
  function renderPriceInputs() {
    const venue = venues.venues.find((item) => String(item.id) === venueSelect.value);
    if (!venue) return priceHost.replaceChildren();
    priceHost.replaceChildren(
      el("div", { class: "eyebrow" }, "Price per seat, in rupees"),
      el("div", { class: "grid3" },
        ...venue.sections.map((section) =>
          field(section.name + " (" + section.seat_count + " seats)",
            el("input", {
              type: "number",
              min: "0",
              step: "1",
              required: true,
              "data-section": section.id,
            })))));
  }

  venueSelect.addEventListener("change", renderPriceInputs);

  async function createShow(event) {
    event.preventDefault();

    const when = new Date(startsAt.value);
    if (Number.isNaN(when.getTime())) return toast("Pick a start date and time.", "bad");

    const prices = {};
    for (const input of priceHost.querySelectorAll("input[data-section]")) {
      // Rupees in the form, paise on the wire. The server stores minor units so
      // no total is ever a float.
      prices[input.dataset.section] = Math.round(Number(input.value) * 100);
    }

    try {
      const created = await api.post("/api/shows", {
        venue_id: Number(venueSelect.value),
        title: title.value,
        kind: kind.value,
        description: description.value,
        starts_at: Math.floor(when.getTime() / 1000),
        prices,
      });
      toast("Listed " + created.title + ".", "good");
      organiserView();
    } catch (error) {
      toast(error.message, "bad");
    }
  }

  // --- existing shows, each with a revenue drawer ---
  const rows = mine.shows.map((item) => {
    const reportHost = el("div", {});
    let open = false;

    const reportButton = el("button", {
      class: "ghost tiny",
      onclick: async () => {
        open = !open;
        reportButton.replaceChildren(open ? "Hide revenue" : "Revenue");
        if (!open) return reportHost.replaceChildren();
        try {
          const report = await api.get("/api/organiser/shows/" + item.id + "/report");
          reportHost.replaceChildren(renderReport(report));
        } catch (error) {
          toast(error.message, "bad");
        }
      },
    }, "Revenue");

    return el("div", { class: "card" },
      el("div", { class: "spread" },
        el("div", {},
          el("span", { class: "pill" }, item.kind),
          el("h3", {}, item.title),
          el("p", { class: "muted small" },
            item.venue_name, " · ", item.city, " · ", api.dateTime(item.starts_at))),
        el("div", { class: "right small" },
          el("div", { class: "mono" }, item.available_seats, " / ", item.total_seats),
          el("div", { class: "muted" }, "seats free"))),
      el("hr", { class: "tear" }),
      el("div", { class: "row" },
        reportButton,
        el("button", { class: "ghost tiny", onclick: () => go("#/show/" + item.id) }, "View seat map")),
      reportHost);
  });

  show(
    pageHead("My shows", "List a movie or concert at a venue, then watch the money and the waitlists."),
    el("form", { class: "card", onsubmit: createShow },
      el("h2", {}, "List a new show"),
      el("hr", { class: "tear" }),
      el("div", { class: "grid2" }, field("Title", title), field("Type", kind)),
      el("div", { class: "grid2" }, field("Venue", venueSelect), field("Starts at", startsAt)),
      field("Description", description),
      priceHost,
      el("button", { class: "primary", type: "submit" }, "List this show")),
    el("h2", { style: "margin-top:26px" }, rows.length ? "Listed" : "Nothing listed yet"),
    el("div", { class: "stack" }, rows));

  renderPriceInputs();
}

function renderReport(report) {
  return el("div", {},
    el("hr", { class: "tear" }),
    el("div", { class: "grid3" },
      el("div", {},
        el("div", { class: "eyebrow" }, "Revenue (confirmed)"),
        el("div", { class: "mono", style: "font-size:1.3rem" }, api.money(report.revenue_minor))),
      el("div", {},
        el("div", { class: "eyebrow" }, "Refunded (cancelled)"),
        el("div", { class: "mono", style: "font-size:1.3rem" }, api.money(report.refunded_minor))),
      el("div", {},
        el("div", { class: "eyebrow" }, "Seats sold"),
        el("div", { class: "mono", style: "font-size:1.3rem" },
          report.seats_sold, " / ", report.total_seats, " (", report.fill_percent, "%)"))),
    el("p", { class: "small muted" },
      report.confirmed_bookings, " confirmed booking(s), ",
      report.cancelled_bookings, " cancelled. Cancellations are shown separately " +
      "rather than netted off, because gross and net are different facts."),
    el("table", {},
      el("thead", {}, el("tr", {},
        el("th", {}, "Section"),
        el("th", { class: "num" }, "Price"),
        el("th", { class: "num" }, "Sold"),
        el("th", { class: "num" }, "Fill"),
        el("th", { class: "num" }, "Revenue"))),
      el("tbody", {},
        ...report.sections.map((section) =>
          el("tr", {},
            el("td", {}, section.section_name),
            el("td", { class: "num mono" }, api.money(section.price_minor)),
            el("td", { class: "num mono" }, section.seats_sold, " / ", section.total_seats),
            el("td", { class: "num mono" }, section.fill_percent, "%"),
            el("td", { class: "num mono" }, api.money(section.revenue_minor)))))),
    report.waitlist.length
      ? el("p", { class: "small" },
          el("strong", {}, "Waiting: "),
          report.waitlist.map((row) => row.waiting + " for " + row.section_name).join(", "),
          " — demand you could sell if you added a date.")
      : el("p", { class: "small muted" }, "Nobody on the waitlist."));
}

// ---------------------------------------------------------------------------
// 4h. Admin: venues
// ---------------------------------------------------------------------------

async function adminView() {
  if (!requireRole("admin")) return;
  loading();

  let venues;
  try {
    venues = await api.get("/api/venues");
  } catch (error) {
    return failure(error);
  }

  const name = el("input", { required: true });
  const city = el("input", { required: true });
  const sectionHost = el("div", {});

  /* Sections are added and removed in the form because a venue's categories are
   * part of its identity - a cinema with Recliner/Premium/Standard and an arena
   * with Golden Circle/Lower Tier cannot share a hardcoded pair of tiers. */
  function addSection(defaults) {
    const row = el("div", { class: "row", style: "align-items:end" },
      el("div", { style: "flex:2 1 160px" },
        field("Category name", el("input", { class: "s-name", required: true, value: defaults?.name || "" }))),
      el("div", { style: "flex:1 1 90px" },
        field("Rows", el("input", { class: "s-rows", type: "number", min: "1", max: "60", required: true, value: defaults?.rows || 5 }))),
      el("div", { style: "flex:1 1 90px" },
        field("Seats per row", el("input", { class: "s-per", type: "number", min: "1", max: "60", required: true, value: defaults?.per || 10 }))),
      el("div", { class: "field" },
        el("button", { type: "button", class: "ghost tiny", onclick: () => row.remove() }, "Remove")));
    sectionHost.append(row);
  }

  async function createVenue(event) {
    event.preventDefault();

    const sections = [...sectionHost.children].map((row) => ({
      name: row.querySelector(".s-name").value.trim(),
      rows: Number(row.querySelector(".s-rows").value),
      seats_per_row: Number(row.querySelector(".s-per").value),
    }));

    if (!sections.length) return toast("Add at least one seating category.", "bad");

    try {
      const created = await api.post("/api/venues", {
        name: name.value,
        city: city.value,
        sections,
      });
      toast("Built " + created.name + " with " + created.total_seats + " seats.", "good");
      adminView();
    } catch (error) {
      toast(error.message, "bad");
    }
  }

  addSection({ name: "Premium", rows: 4, per: 12 });
  addSection({ name: "Standard", rows: 6, per: 14 });

  show(
    pageHead("Venues", "A venue's seats are created once, here. Organisers then price them per show."),
    el("form", { class: "card", onsubmit: createVenue },
      el("h2", {}, "New venue"),
      el("hr", { class: "tear" }),
      el("div", { class: "grid2" }, field("Venue name", name), field("City", city)),
      el("div", { class: "eyebrow" }, "Seating categories, nearest the screen or stage first"),
      sectionHost,
      el("div", { class: "row" },
        el("button", { type: "button", class: "ghost", onclick: () => addSection() }, "Add a category"),
        el("button", { class: "primary", type: "submit" }, "Create venue")),
      el("p", { class: "small muted" },
        "Rows are labelled A, B, C … then AA, AB. Every seat becomes a real row in " +
        "the database, so a layout can later develop gaps without special cases.")),

    el("h2", { style: "margin-top:26px" }, "Existing venues"),
    el("div", { class: "stack" },
      ...venues.venues.map((venue) =>
        el("div", { class: "card" },
          el("div", { class: "spread" },
            el("div", {},
              el("h3", {}, venue.name),
              el("p", { class: "muted small" }, venue.city)),
            el("span", { class: "mono small" }, venue.total_seats, " seats")),
          el("hr", { class: "tear" }),
          el("div", { class: "row small" },
            ...venue.sections.map((section) =>
              el("span", { class: "pill" }, section.name, " · ", section.seat_count)))))));
}

// ---------------------------------------------------------------------------
// 4i. Gate check-in
// ---------------------------------------------------------------------------

function scanView() {
  const payload = el("textarea", { rows: 2, placeholder: "TKT1|TKT-4F2A9C|a1b2c3d4e5f6" });
  const resultHost = el("div", {});

  async function submit(event) {
    event.preventDefault();
    try {
      const result = await api.post("/api/tickets/check-in", { payload: payload.value.trim() });
      resultHost.replaceChildren(
        result.valid
          ? el("div", { class: "notice calm" },
              el("p", {}, el("strong", {}, "Valid — let them in.")),
              el("p", { class: "mono" }, result.reference, " · ", result.seats.join(", ")),
              el("p", { class: "small" }, result.holder, " · ", result.show_title, " · ",
                api.dateTime(result.starts_at)))
          : el("div", { class: "notice" },
              el("p", {}, el("strong", {}, "Not valid.")),
              el("p", { class: "small" }, result.reason)));
    } catch (error) {
      toast(error.message, "bad");
    }
  }

  show(
    pageHead("Gate check-in", "Paste what the QR scanner read. The signature is checked before the database is even touched."),
    el("form", { class: "card", onsubmit: submit },
      field("Scanned payload", payload),
      el("button", { class: "primary", type: "submit" }, "Check this ticket"),
      el("hr", { class: "tear" }),
      el("p", { class: "small muted" },
        "The QR encodes " + "TKT1|<reference>|<signature>" + ". The signature is an " +
        "HMAC over the reference using the server secret, so a made-up reference " +
        "fails without a lookup. Editing any character invalidates it."),
      el("p", { class: "small muted" },
        "This endpoint needs no account, which is realistic for a scanner at a " +
        "door but does leak whether a reference exists — see the README's " +
        "limitations.")),
    resultHost);
}

// ---------------------------------------------------------------------------
// 5. Router
// ---------------------------------------------------------------------------

function route() {
  runCleanups();
  setTray(null);
  renderHeader();

  const raw = (location.hash || "#/shows").replace(/^#\/?/, "");
  const [path, queryString] = raw.split("?");
  const parts = path.split("/").filter(Boolean);
  const params = new URLSearchParams(queryString || "");
  const [head, arg] = parts;

  window.scrollTo(0, 0);

  switch (head) {
    case undefined:
    case "shows":
      return browseView(params);
    case "show":
      return seatMapView(arg);
    case "checkout":
      return checkoutView(decodeURIComponent(arg || ""));
    case "bookings":
      return bookingsView();
    case "waitlist":
      return waitlistView();
    case "organiser":
      return organiserView();
    case "admin":
      return adminView();
    case "scan":
      return scanView();
    case "signin":
      return signInView();
    default:
      return show(
        pageHead("Not found"),
        el("p", {}, el("a", { href: "#/shows" }, "Back to what's on")));
  }
}

/* A stored token may have expired while the tab was closed. Checking it once on
 * boot means the header does not claim you are signed in only for the first
 * click to fail. */
async function start() {
  if (api.getSession()) {
    try {
      const user = await api.get("/api/auth/me");
      api.setSession({ token: api.getSession().token, user });
    } catch {
      api.clearSession();
      toast("Your session expired. Please sign in again.");
    }
  }
  window.addEventListener("hashchange", route);
  route();
}

start();

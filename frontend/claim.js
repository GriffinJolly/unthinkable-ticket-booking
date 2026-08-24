/*
 * The page a waitlisted customer lands on from the offer email.
 *
 * It has one job and a clock running against it, so it is deliberately not part
 * of the main app: no router, no nav, no browse data. Read the token, show what
 * is on offer, take the seat.
 *
 * The offer lookup is public (the token is 24 random bytes and is itself the
 * credential) which is what lets this page show the seat *before* asking anyone
 * to sign in. Landing on a bare login wall with five minutes on the clock is how
 * you lose the seat you were just offered.
 */

import * as api from "./api.js";

const view = document.getElementById("view");
const toastHost = document.getElementById("toasts");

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
  const id = "c" + Math.random().toString(36).slice(2, 8);
  control.id = id;
  return el("div", { class: "field" }, el("label", { for: id }, labelText), control);
}

const token = new URLSearchParams(location.search).get("token");

function offerSummary(offer) {
  return el("div", { class: "card" },
    el("div", { class: "eyebrow" }, "Seat on offer"),
    el("h1", {}, offer.show_title),
    el("p", { class: "muted small" },
      offer.venue_name, " · ", offer.city, " · ", api.dateTime(offer.starts_at)),
    el("hr", { class: "tear" }),
    el("div", { class: "spread" },
      el("div", {},
        el("div", { class: "mono", style: "font-size:1.5rem" }, offer.seat_label),
        el("div", { class: "small muted" }, offer.section_name)),
      el("div", { class: "right" },
        el("div", { class: "mono", style: "font-size:1.2rem" }, api.money(offer.price_minor)))));
}

async function claimed(booking) {
  const stub = el("div", { class: "stub" },
    el("div", {},
      el("div", { class: "eyebrow" }, "Booking reference"),
      el("div", { class: "ref" }, booking.reference),
      el("hr", { class: "tear" }),
      el("h2", {}, booking.show_title),
      el("p", {}, el("span", { class: "mono" }, booking.seats.join(", ")),
        " · ", el("strong", {}, api.money(booking.total_minor)))),
    el("div", { class: "muted small" }, "Loading QR…"));

  view.replaceChildren(
    el("div", { class: "page-head" },
      el("h1", {}, "The seat is yours"),
      el("p", {}, "Your ticket and its QR code are on the way by email.")),
    stub,
    el("p", { style: "margin-top:16px" },
      el("a", { href: "index.html#/bookings" }, "See all my bookings")));

  try {
    const url = await api.blobUrl("/api/bookings/" + booking.booking_id + "/qr.png");
    stub.lastChild.replaceWith(el("img", { class: "qr", src: url, alt: "Ticket QR code" }));
  } catch {
    stub.lastChild.replaceWith(el("div", { class: "muted small" }, "QR unavailable."));
  }
}

function renderLive(offer) {
  /* Deadline from the server's own seconds_remaining, so a wrong clock on this
   * machine cannot make a live offer look dead (or the reverse). */
  const deadline = Date.now() + offer.seconds_remaining * 1000;
  const timerEl = el("span", { class: "countdown" }, api.clock(offer.seconds_remaining));
  const actionHost = el("div", {});

  const ticker = setInterval(() => {
    const left = Math.round((deadline - Date.now()) / 1000);
    timerEl.replaceChildren(api.clock(left));
    timerEl.className = "countdown" + (left <= 60 ? " urgent" : "");
    if (left <= 0) {
      clearInterval(ticker);
      actionHost.replaceChildren(el("div", { class: "notice" },
        "This offer has just expired. The seat has gone to the next person in the " +
        "queue. ",
        el("a", { href: "index.html#/waitlist" }, "Check your waitlists")));
    }
  }, 1000);

  async function claim() {
    try {
      const booking = await api.post("/api/waitlist/offers/claim", { token });
      clearInterval(ticker);
      await claimed(booking);
    } catch (error) {
      toast(error.message, "bad");
    }
  }

  function renderAction() {
    const session = api.getSession();

    // Signed in as the right person: one button, nothing in the way.
    if (session && session.user.email === offer.offered_to) {
      return actionHost.replaceChildren(
        el("div", { class: "row" },
          el("button", { class: "primary", onclick: claim }, "Take this seat"),
          el("span", { class: "small muted" }, "Signed in as ", session.user.email)));
    }

    // Signed in as somebody else. The API rejects this anyway - the claim checks
    // that the offer's owner matches the caller - but saying so here beats
    // letting them press the button and read a 409.
    if (session) {
      return actionHost.replaceChildren(
        el("div", { class: "notice" },
          "This seat was offered to ", el("strong", {}, offer.offered_to),
          ", and you are signed in as ", el("strong", {}, session.user.email), ". ",
          el("button", {
            class: "link",
            onclick: () => {
              api.clearSession();
              renderAction();
            },
          }, "Sign in as the right account")));
    }

    // Not signed in. Email prefilled and read-only, because only that account
    // can take this seat and letting the field be edited only invites a failure.
    const password = el("input", { type: "password", autocomplete: "current-password", required: true });

    return actionHost.replaceChildren(
      el("form", {
        onsubmit: async (event) => {
          event.preventDefault();
          try {
            const payload = await api.post("/api/auth/login", {
              email: offer.offered_to,
              password: password.value,
            });
            api.setSession(payload);
            await claim();
          } catch (error) {
            toast(error.message, "bad");
          }
        },
      },
        el("p", { class: "small muted" }, "Sign in to take it."),
        field("Email", el("input", { value: offer.offered_to, readonly: true })),
        field("Password", password),
        el("button", { class: "primary", type: "submit" }, "Sign in and take the seat")));
  }

  view.replaceChildren(
    el("div", { class: "page-head" },
      el("h1", {}, "A seat has come free"),
      el("p", {}, "You were next in line. It is reserved for you — nobody else can " +
                  "take it — but only until the clock runs out.")),
    offerSummary(offer),
    el("div", { class: "card", style: "margin-top:14px" },
      el("div", { class: "eyebrow" }, "Time left"),
      timerEl,
      el("hr", { class: "tear" }),
      actionHost));

  renderAction();
}

async function start() {
  if (!token) {
    return view.replaceChildren(el("div", { class: "notice" },
      "This link is missing its token. Open the link from your email exactly as it " +
      "was sent."));
  }

  view.replaceChildren(el("p", { class: "muted" }, "Checking the offer…"));

  let offer;
  try {
    offer = await api.get("/api/waitlist/offers/" + encodeURIComponent(token));
  } catch (error) {
    return view.replaceChildren(el("div", { class: "notice" },
      error.status === 404
        ? "We do not recognise this offer link. It may have been retyped or truncated."
        : error.message));
  }

  if (offer.state === "claimed") {
    return view.replaceChildren(
      el("div", { class: "page-head" }, el("h1", {}, "Already claimed")),
      el("div", { class: "notice calm" },
        "You have taken this seat already. ",
        el("a", { href: "index.html#/bookings" }, "See your bookings")));
  }

  if (offer.state === "expired" || offer.seconds_remaining <= 0) {
    return view.replaceChildren(
      el("div", { class: "page-head" }, el("h1", {}, "This offer has expired")),
      offerSummary(offer),
      el("div", { class: "notice", style: "margin-top:14px" },
        "The seat went to the next person waiting. You can rejoin the queue from " +
        "the show's seat map — rejoining puts you at the back, which is the only " +
        "fair way to do it. ",
        el("a", { href: "index.html#/show/" + offer.show_id }, "Open the seat map")));
  }

  renderLive(offer);
}

start();

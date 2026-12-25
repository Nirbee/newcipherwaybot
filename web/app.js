"use strict";
/* Standalone web cabinet — buy a VPN subscription from a browser, no Telegram.
   Talks to /api/cabinet/auth/* (email/OAuth/guest) and /api/cabinet/* (me/plans/purchase). */

const $ = (sel) => document.querySelector(sel);
const app = () => $("#app");
const A = "/api/cabinet/auth";
const C = "/api/cabinet";

const store = {
  get access() { return localStorage.getItem("wc_access") || ""; },
  get refresh() { return localStorage.getItem("wc_refresh") || ""; },
  set(access, refresh) {
    if (access) localStorage.setItem("wc_access", access);
    if (refresh) localStorage.setItem("wc_refresh", refresh);
  },
  clear() { localStorage.removeItem("wc_access"); localStorage.removeItem("wc_refresh"); },
};

let toastTimer;
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), 3200);
}

function money(minor) {
  const v = (minor || 0) / 100;
  return (Number.isInteger(v) ? v : v.toFixed(2)).toLocaleString("ru-RU") + " ₽";
}

async function api(method, path, body, auth, _retried) {
  const headers = { "Content-Type": "application/json" };
  if (auth && store.access) headers.Authorization = "Bearer " + store.access;
  const res = await fetch(path, { method, headers, body: body ? JSON.stringify(body) : undefined });
  if (res.status === 401 && auth && store.refresh && !_retried) {
    // Refresh once. Without the _retried guard a still-401 response after a "successful"
    // refresh would loop forever (valid refresh token, but the request stays unauthorized).
    const ok = await tryRefresh();
    if (ok) return api(method, path, body, auth, true);
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.detail || `Ошибка ${res.status}`);
    err.status = res.status;  // callers distinguish auth failures from transient 5xx
    throw err;
  }
  return data;
}

async function tryRefresh() {
  try {
    const r = await fetch(`${A}/refresh`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ refresh_token: store.refresh }),
    });
    if (!r.ok) return false;
    const d = await r.json();
    store.set(d.access_token, d.refresh_token);
    return true;
  } catch { return false; }
}

function el(tag, attrs = {}, children = []) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") n.className = v;
    else if (k === "html") n.innerHTML = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (v != null) n.setAttribute(k, v);
  }
  for (const c of [].concat(children)) if (c != null) n.append(c.nodeType ? c : document.createTextNode(c));
  return n;
}

// Owner brand title from /api/cabinet/config (falls back to «CipherWay» until loaded / if unset).
let brandTitle = "";
function brand() {
  if (brandTitle) return el("div", { class: "brand" }, [el("span", {}, brandTitle)]);
  return el("div", { class: "brand" }, [el("span", {}, "Cipher"), el("span", { class: "b" }, "Way")]);
}
// Social logins the owner actually configured; until /config answers we show none (an
// unconfigured button used to 400 with "provider not configured" — a dead button).
let oauthProviders = [];
// Telegram username of support (bot or account) — «Написать в Telegram» in the support tab.
let supportTelegram = "";
// «Скачать для Windows» in «Подключение»: /download/windows or the owner's WINDOWS_APP_URL.
let windowsAppUrl = "";
async function loadBrand() {
  try {
    const c = await api("GET", `${C}/config`);
    if (c && c.title) {
      brandTitle = String(c.title);
      document.title = brandTitle;
    }
    if (c && c.support_telegram) supportTelegram = String(c.support_telegram).replace(/[^A-Za-z0-9_]/g, "");
    if (c && /^(\/(?![\/\\])|https:\/\/)/.test(String(c.windows_app_url || ""))) windowsAppUrl = String(c.windows_app_url);
    if (c && Array.isArray(c.oauth_providers)) {
      oauthProviders = c.oauth_providers;
      render();
    }
  } catch {}
}

/* ---------- auth screens ---------- */

let authTab = "login";

async function oauthGo(provider, link) {
  try {
    const d = await api("GET", `${A}/oauth/${provider}/authorize${link ? "?link=1" : ""}`, null, !!link);
    if (d.authorize_url) {
      // Remember which provider (and mode) we launched — the callback URL may not carry
      // ?provider=, and defaulting to "google" would exchange the code against the wrong endpoint.
      try {
        localStorage.setItem("wc_oauth_provider", provider);
        if (link) localStorage.setItem("wc_oauth_link", "1");
        else localStorage.removeItem("wc_oauth_link");
      } catch (e) {}
      window.location.href = d.authorize_url;
    }
  } catch (e) { toast(e.message); }
}

const OAUTH_LABELS = { google: "Google", yandex: "Яндекс", vk: "ВКонтакте" };

let tgPollTimer = null;

async function tgLoginGo(holder) {
  clearInterval(tgPollTimer);
  try {
    const d = await api("POST", `${A}/telegram/start`);
    holder.innerHTML = "";
    holder.append(
      el("div", { class: "hint" }, "Открой бота и нажми «Да, это я» — вход подтвердится сам."),
      el("a", { class: "btn primary", href: d.url, target: "_blank", rel: "noopener" }, "Открыть бота"),
      el("div", { class: "hint center" }, "Ждём подтверждение…"),
    );
    const deadline = Date.now() + (d.expires_in || 300) * 1000;
    tgPollTimer = setInterval(async () => {
      if (Date.now() > deadline) { clearInterval(tgPollTimer); holder.innerHTML = ""; toast("Время вышло — попробуй ещё раз"); return; }
      try {
        const r = await api("POST", `${A}/telegram/poll`, { code: d.code });
        if (r.access_token) {
          clearInterval(tgPollTimer);
          store.set(r.access_token, r.refresh_token);
          route("cabinet");
        }
      } catch (e) {
        // Only a real "code expired" (400) is terminal. A network blip or a 429 from the
        // shared-IP rate limiter must NOT kill the poll — the user may have already tapped
        // «Да, это я» in the bot, and giving up would waste that confirmation. Keep polling
        // until the deadline; those transient ticks just retry on the next interval.
        if (e && e.status === 400) {
          clearInterval(tgPollTimer);
          holder.innerHTML = "";
          toast(e.message);
        }
      }
    }, 2500);
  } catch (e) { toast(e.message); }
}

function oauthButtons() {
  const tgHolder = el("div", {});
  const labels = { vk: "Войти через ВКонтакте", yandex: "Войти через Яндекс", google: "Войти через Google" };
  const social = oauthProviders
    .filter((p) => labels[p])
    .map((p) => el("button", { class: "btn oauth", onclick: () => oauthGo(p) }, labels[p]));
  return el("div", {}, [
    el("div", { class: "divider" }, "или"),
    el("button", { class: "btn oauth", onclick: () => tgLoginGo(tgHolder) }, "Войти через Telegram"),
    tgHolder,
    ...social,
  ]);
}

function authView() {
  const root = el("div", {}, [brand()]);

  const tabs = el("div", { class: "tabs" }, [
    el("div", { class: `tab${authTab === "login" ? " on" : ""}`, onclick: () => { authTab = "login"; render(); } }, "Вход"),
    el("div", { class: `tab${authTab === "register" ? " on" : ""}`, onclick: () => { authTab = "register"; render(); } }, "Регистрация"),
    el("div", { class: `tab${authTab === "guest" ? " on" : ""}`, onclick: () => { authTab = "guest"; render(); } }, "Купить сразу"),
    el("div", { class: `tab${authTab === "renew" ? " on" : ""}`, onclick: () => { authTab = "renew"; render(); } }, "Продлить"),
  ]);
  root.append(tabs);
  if (wantsSupport() && (authTab === "login" || authTab === "register")) {
    root.append(el("div", { class: "card" }, [
      el("h2", {}, "Поддержка"),
      el("div", { class: "hint" }, "Войдите или зарегистрируйтесь — так мы увидим вашу подписку и ответим прямо в кабинете."),
      supportTelegram
        ? el("a", { class: "btn ghost", href: `https://t.me/${supportTelegram}`, target: "_blank", rel: "noopener" }, "Написать в Telegram")
        : null,
    ]));
  }

  if (authTab === "guest") { root.append(guestCard()); return root; }
  if (authTab === "renew") { root.append(renewCard()); return root; }
  if (authTab === "forgot") { root.append(forgotCard()); return root; }

  const email = el("input", { type: "email", placeholder: "you@example.com", autocomplete: "email" });
  const pass = el("input", { type: "password", placeholder: "Пароль", autocomplete: authTab === "login" ? "current-password" : "new-password" });
  const card = el("div", { class: "card" }, [
    el("label", {}, "E-mail"), email,
    el("label", {}, "Пароль"), pass,
  ]);

  if (authTab === "login") {
    card.append(el("button", {
      class: "btn primary",
      onclick: async () => {
        try {
          const d = await api("POST", `${A}/login`, { email: email.value.trim(), password: pass.value });
          store.set(d.access_token, d.refresh_token);
          route("cabinet");
        } catch (e) { toast(e.message); }
      },
    }, "Войти"));
    card.append(el("div", { class: "hint center", style: "margin-top:10px" }, [
      el("span", { class: "link", onclick: () => { authTab = "forgot"; render(); } }, "Забыли пароль?"),
    ]));
  } else {
    card.append(el("button", {
      class: "btn primary",
      onclick: async () => {
        if (pass.value.length < 8) return toast("Пароль от 8 символов");
        try {
          const d = await api("POST", `${A}/register`, { email: email.value.trim(), password: pass.value });
          if (d.requires_verification) {
            toast("Проверьте почту — отправили ссылку подтверждения");
          } else if (d.access_token) {
            store.set(d.access_token, d.refresh_token);
            route("cabinet");
          }
        } catch (e) { toast(e.message); }
      },
    }, "Создать аккаунт"));
  }
  card.append(oauthButtons());
  root.append(card);
  return root;
}

/* ---------- «Забыли пароль?» ----------
   Step 1 asks only for the e-mail; the answer is the same whether the address is registered
   or not. The letter carries a one-time link to /web/#reset=<token> (step 2, resetView). */

function forgotCard() {
  const email = el("input", { type: "email", placeholder: "you@example.com", autocomplete: "email" });
  const back = () => el("div", { class: "hint center", style: "margin-top:12px" }, [
    el("span", { class: "link", onclick: () => { authTab = "login"; render(); } }, "Вернуться ко входу"),
  ]);
  const card = el("div", { class: "card" }, [
    el("h2", {}, "Восстановление пароля"),
    el("div", { class: "hint" }, "Укажите e-mail аккаунта — пришлём ссылку, по которой можно задать новый пароль."),
    el("label", {}, "E-mail"), email,
  ]);
  const send = el("button", { class: "btn primary" }, "Отправить ссылку");
  send.onclick = async () => {
    const value = email.value.trim();
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(value)) return toast("Введите корректный e-mail");
    send.disabled = true;
    try {
      await api("POST", `${A}/password/forgot`, { email: value });
      card.innerHTML = "";
      card.append(
        el("h2", {}, "Проверьте почту"),
        el("div", { class: "hint" },
          `Если аккаунт с адресом ${value} есть, мы отправили на него письмо со ссылкой для смены пароля. ` +
          "Ссылка действует 1 час. Письма нет — загляните в «Спам»."),
        back(),
      );
    } catch (e) { toast(e.message); send.disabled = false; }
  };
  email.addEventListener("keydown", (e) => { if (e.key === "Enter") send.click(); });
  card.append(send, back());
  return card;
}

let resetToken = "";
let loginToken = "";

// A link from a letter can be forwarded or opened in someone else's browser: before using its
// token, say whose account it is (masked e-mail from a read-only preview) and ask.
function linkProblemCard(message) {
  return el("div", { class: "card" }, [
    el("h2", {}, "Ссылка не подходит"),
    el("div", { class: "hint" }, message),
    el("button", { class: "btn primary", onclick: () => { resetToken = ""; loginToken = ""; authTab = "forgot"; route("auth"); } }, "Запросить новую ссылку"),
    el("button", { class: "btn ghost", onclick: () => { resetToken = ""; loginToken = ""; authTab = "login"; route("auth"); } }, "Ко входу"),
  ]);
}

function askCard(question, yesLabel, onYes) {
  return el("div", { class: "card" }, [
    el("h2", {}, question),
    el("div", { class: "hint" }, "Если это не ваш адрес — нажмите «Нет» и закройте страницу."),
    el("button", { class: "btn primary", onclick: onYes }, yesLabel),
    el("button", { class: "btn ghost", onclick: () => { resetToken = ""; loginToken = ""; authTab = "login"; route("auth"); } }, "Нет, это не я"),
  ]);
}

async function resetView() {
  const root = el("div", {}, [brand()]);
  let who;
  try { who = (await api("POST", `${A}/password/reset/preview`, { token: resetToken })).email; }
  catch (e) { root.append(linkProblemCard(e.message)); return root; }

  const pass = el("input", { type: "password", placeholder: "Новый пароль", autocomplete: "new-password" });
  const pass2 = el("input", { type: "password", placeholder: "Ещё раз", autocomplete: "new-password" });
  const save = el("button", { class: "btn primary" }, "Сохранить пароль");
  save.onclick = async () => {
    if (pass.value.length < 8) return toast("Пароль от 8 символов");
    if (pass.value !== pass2.value) return toast("Пароли не совпадают");
    save.disabled = true;
    try {
      const d = await api("POST", `${A}/password/reset`, { token: resetToken, password: pass.value });
      resetToken = "";
      store.set(d.access_token, d.refresh_token);
      toast("Пароль изменён");
      route("cabinet");
    } catch (e) { toast(e.message); save.disabled = false; }
  };
  pass2.addEventListener("keydown", (e) => { if (e.key === "Enter") save.click(); });
  const form = el("div", { class: "card" }, [
    el("h2", {}, `Новый пароль для ${who}`),
    el("div", { class: "hint" }, "Придумайте новый пароль для входа в кабинет. После смены выйдем из аккаунта на остальных устройствах."),
    el("label", {}, "Пароль"), pass,
    el("label", {}, "Повторите пароль"), pass2,
    save,
  ]);
  const ask = askCard(`Задать пароль для ${who}?`, "Да, это мой адрес", () => { ask.replaceWith(form); pass.focus(); });
  root.append(ask);
  return root;
}

async function loginLinkView() {
  const root = el("div", {}, [brand()]);
  let who;
  try { who = (await api("POST", `${A}/login/auto/preview`, { token: loginToken })).email; }
  catch (e) {
    root.append(linkProblemCard("Ссылка для входа устарела или уже не действует. Войдите с паролем или задайте новый через «Забыли пароль?»."));
    return root;
  }
  root.append(askCard(`Войти как ${who}?`, "Да, войти", async () => {
    try {
      const d = await api("POST", `${A}/login/auto`, { token: loginToken });
      loginToken = "";
      store.set(d.access_token, d.refresh_token);
      route("cabinet");
    } catch (e) { toast(e.message); }
  }));
  return root;
}

function guestCard() {
  const email = el("input", { type: "email", placeholder: "you@example.com" });
  const card = el("div", { class: "card" }, [
    el("h2", {}, "Купить без регистрации"),
    el("div", { class: "hint" }, "Укажи e-mail — подписка придёт письмом, аккаунт создастся сам."),
    el("label", {}, "E-mail"), email,
  ]);
  const holder = el("div", {});
  card.append(holder);
  loadPlans(false).then((plans) => {
    if (!plans.length) { holder.append(el("div", { class: "hint" }, "Тарифы ещё не настроены.")); return; }
    holder.append(planPicker(plans, async (planId, days, method) => {
      if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email.value.trim())) return toast("Введите корректный e-mail");
      try {
        const d = await api("POST", `${A}/guest/purchase`, {
          email: email.value.trim(), plan_id: planId, days, method,
        });
        if (d.auto_login_token) localStorage.setItem("wc_auto", d.auto_login_token);
        if (d.redirect_url) window.location.href = d.redirect_url;
      } catch (e) { toast(e.message); }
    }, true));
  });
  return card;
}

/* ---------- renew by Telegram @username (no login) ----------
   For someone whose VPN ran out and who can't open Telegram: find the subscription by the
   Telegram @username (or ID), pay, and the SAME subscription is extended — the VPN app they
   already have starts working again by itself. Anyone may pay for someone; nothing about the
   account is shown beyond a masked handle and the plan. */

function renewCard() {
  const who = el("input", { type: "text", placeholder: "@username или Telegram ID", autocomplete: "off" });
  const card = el("div", { class: "card" }, [
    el("h2", {}, "Продлить подписку"),
    el("div", { class: "hint" },
      "Покупали подписку в Telegram-боте и она закончилась? Укажите свой @username в Telegram — " +
      "продлите её здесь, без входа и без Telegram. После оплаты VPN заработает в том же приложении."),
    el("label", {}, "Telegram"), who,
  ]);
  const found = el("div", {});
  const find = el("button", { class: "btn primary" }, "Найти подписку");
  find.onclick = async () => {
    const value = who.value.trim();
    if (value.length < 2) return toast("Введите @username или Telegram ID");
    find.disabled = true;
    found.innerHTML = "";
    try {
      const d = await api("POST", `${C}/public/renew/lookup`, { who: value });
      window.__pm__ = d.payment_methods || [];
      found.append(
        el("div", { class: "li", style: "margin-top:10px" }, [
          el("span", { class: "muted" }, d.who),
          el("span", { class: `pill ${d.active ? "ok" : "warn"}` }, d.active ? "Подписка активна" : "Подписка закончилась"),
        ]),
        d.plan_name ? el("div", { class: "hint" }, `Тариф: ${d.plan_name}. Выберите срок продления:`) : null,
      );
      if (!(d.items || []).length) {
        found.append(el("div", { class: "hint" }, "Тарифы ещё не настроены."));
      } else {
        found.append(planPicker(d.items, async (planId, days, method) => {
          try {
            const r = await api("POST", `${C}/public/renew/pay`, { token: d.token, plan_id: planId, days, method });
            if (r.redirect_url) window.location.href = r.redirect_url;
            else if (r.paid_with === "free") toast("Готово — подписка продлена");
          } catch (e) { toast(e.message); }
        }, true));
      }
    } catch (e) {
      found.append(el("div", { class: "hint", style: "color:var(--warn,#c98500)" }, e.message));
    } finally {
      find.disabled = false;
    }
  };
  who.addEventListener("keydown", (e) => { if (e.key === "Enter") find.click(); });
  card.append(find, found);
  return card;
}

function renewedCard() {
  return el("div", { class: "card" }, [
    el("h2", {}, "Оплата принята ✓"),
    el("div", { class: "hint" },
      "Подписка продлится в течение минуты. Откройте своё VPN-приложение и обновите подписку " +
      "(потяните список серверов вниз или нажмите «Обновить») — оно снова заработает."),
  ]);
}

/* ---------- plan picker (shared by guest + cabinet) ---------- */

async function loadPlans(auth) {
  const path = auth ? `${C}/plans` : `${C}/public/plans`;
  try {
    const d = await api("GET", path, null, auth);
    if (!auth && d.payment_methods) window.__pm__ = d.payment_methods;  // guests need methods too
    return d.items || [];
  } catch { return []; }
}

function planPicker(plans, onPay, guest) {
  const state = { plan: 0, dur: 0, method: "" };
  const wrap = el("div", {});
  function draw() {
    wrap.innerHTML = "";
    const plan = plans[state.plan];
    wrap.append(el("div", { class: "cap" }, "Тариф"));
    plans.forEach((p, i) => {
      wrap.append(el("div", {
        class: `plan${i === state.plan ? " on" : ""}`,
        onclick: () => { state.plan = i; state.dur = 0; draw(); },
      }, [el("span", { class: "name" }, p.name), el("span", { class: "muted" }, ((p.durations || [])[0] ? money(p.durations[0].price_minor) : ""))]));
    });
    const durs = el("div", { class: "durs" });
    (plan.durations || []).forEach((d, i) => {
      durs.append(el("div", {
        class: `dur${i === state.dur ? " on" : ""}`,
        onclick: () => { state.dur = i; draw(); },
      }, [el("div", { class: "m" }, `${d.months} мес`), el("div", { class: "p" }, money(d.price_minor))]));
    });
    wrap.append(durs);
    // payment method (guest & web users use online gateways)
    const methods = (window.__pm__ || []);
    wrap.append(el("div", { class: "cap", style: "margin-top:8px" }, "Оплата"));
    const chips = el("div", { class: "durs" });
    methods.forEach((m) => {
      chips.append(el("div", {
        class: `dur${state.method === m.id ? " on" : ""}`,
        onclick: () => { state.method = m.id; draw(); },
      }, m.label));
    });
    wrap.append(methods.length ? chips : el("div", { class: "hint" }, "Онлайн-оплата не настроена."));
    const sel = (plan.durations || [])[state.dur];
    wrap.append(el("button", {
      class: "btn primary",
      disabled: !state.method || !sel ? "" : null,
      onclick: () => sel && state.method && onPay(plan.id, sel.days, state.method),
    }, sel ? `Оплатить · ${money(sel.price_minor)}` : "Выбери срок"));
  }
  draw();
  return wrap;
}

/* ---------- cabinet ---------- */

function cabTabs(active) {
  const tab = (id, text) => el("div", { class: `tab${active === id ? " on" : ""}`, onclick: () => { if (active !== id) route(id); } }, text);
  return el("div", { class: "tabs" }, [tab("cabinet", "Кабинет"), tab("support", "Поддержка")]);
}

async function cabinetView() {
  const root = el("div", {}, [brand(), cabTabs("cabinet")]);
  let me;
  try { me = await api("GET", `${C}/me`, null, true); }
  catch (e) {
    // Only a real auth failure should destroy the session. A transient 5xx (e.g. backend
    // restart) must NOT wipe valid tokens and force a re-login — show a retry instead.
    if (e && (e.status === 401 || e.status === 403)) { store.clear(); route("auth"); return el("div", {}); }
    root.append(el("div", { class: "card" }, [
      el("div", { class: "hint" }, "Не удалось загрузить кабинет. Проверь соединение."),
      el("button", { class: "btn", onclick: () => route("cabinet") }, "Обновить"),
    ]));
    return root;
  }
  window.__pm__ = (me.app && me.app.payment_methods) || [];

  const sub = me.subscription;
  const usable = sub && ["active", "trial", "limited"].includes(sub.status);
  root.append(el("div", { class: "card" }, [
    el("div", { class: "li" }, [el("span", { class: "muted" }, me.user.username || me.user.first_name || "Аккаунт"),
      el("span", { class: `pill ${usable ? "ok" : "warn"}` }, usable ? "Подписка активна" : "Нет подписки")]),
    el("div", { class: "li" }, [el("span", { class: "muted" }, "Баланс"), el("b", {}, money(me.user.balance_minor))]),
    sub && sub.expire_at ? el("div", { class: "li" }, [el("span", { class: "muted" }, "Действует до"), el("b", {}, new Date(sub.expire_at).toLocaleDateString("ru-RU"))]) : null,
  ]));

  root.append(routersBlock(me.user.language));

  if (usable && sub.subscription_url) {
    root.append(el("div", { class: "card" }, [
      el("h2", {}, "Подключение"),
      el("div", { class: "hint" }, "Вставь ссылку в Happ / v2RayTun / Hiddify:"),
      el("div", { class: "sublink" }, sub.subscription_url),
      el("button", { class: "btn ghost", onclick: () => { navigator.clipboard.writeText(sub.subscription_url); toast("Ссылка скопирована"); } }, "Скопировать ссылку"),
      windowsAppUrl ? el("a", { class: "btn ghost", href: windowsAppUrl, target: "_blank", rel: "noopener" }, "Скачать для Windows") : null,
    ]));
  }

  const plans = await loadPlans(true);
  if (plans.length) {
    root.append(el("div", { class: "card" }, [
      el("h2", {}, usable ? "Продлить / сменить тариф" : "Купить подписку"),
      planPicker(plans, async (planId, days, method) => {
        try {
          const d = await api("POST", `${C}/purchase`, { plan_id: planId, days, method }, true);
          if (d.redirect_url) window.location.href = d.redirect_url;
          else if (d.paid_with) { toast("Оплачено!"); route("cabinet"); }
        } catch (e) { toast(e.message); }
      }),
    ]));
  }

  root.append(await linkedCard());

  root.append(el("div", { class: "center" }, [
    el("span", { class: "link", onclick: async () => { try { await api("POST", `${A}/logout`, { refresh_token: store.refresh }); } catch {} store.clear(); route("auth"); } }, "Выйти"),
  ]));
  return root;
}

/* ---------- «Мой роутер» ---------- */

const RT_TEXTS = {
  ru: {
    title: "Мой роутер", on: "на связи", off: "не на связи", vpn: "VPN", direct: "Напрямую",
    goFor: "Напрямую на:", d1h: "1 час", dToday: "До конца дня", dForever: "Пока не выключу",
    until: (t) => `VPN выключен, включится в ${t}`, forever: "VPN выключен, пока вы его не включите",
    home: (n, s) => `Роутер «${n}» — ${s}`,
    applying: "Применяется…", later: "Применится, когда роутер выйдет на связь",
    loc: "Локация", auto: "Авто (рекомендуем)", now: "сейчас",
    locWarn: "Смена локации на несколько секунд оборвёт интернет дома.",
    switchTo: (n) => `Переключить на «${n}»`,
    ms: "мс", noPing: "нет замера", unavailable: "недоступна",
    noSub: "Подписка закончилась — продлите её, чтобы управлять роутером.",
    forced: "Локацию этого роутера задаёт администратор.",
    noLocs: "Список локаций пока недоступен.", tooOften: "Слишком часто — попробуйте позже",
    lan: "Устройства без VPN", lanOpen: "Выбрать устройства", lanCount: (n) => `без VPN: ${n}`,
    lanHint: "Телевизор со стримингами (Okko, Кион, Wink) или игровой ПК — отметьте, и он будет работать без VPN. Сайты, которые без VPN не открываются (например, YouTube), на нём тоже не откроются. Остальные устройства — через VPN.",
    lanOld: "Функция появится, когда программа на роутере обновится. Обновление приходит само — делать ничего не нужно.",
    lanWait: "Роутер собирает список устройств — это займёт до 5 минут.",
    lanEmpty: "Роутер не нашёл устройств. Проверьте, что они подключены, и откройте список позже.",
    lanNoName: "Без имени", lanOnline: "в сети", lanOffline: "не в сети",
    lanRandom: "Телефон со случайным адресом: если он сменит адрес, отметьте его заново.",
    lanIpv6: "В домашней сети включён IPv6: часть трафика отмеченных устройств может идти через VPN. Если стриминг не работает, отключите IPv6 в настройках интернет-подключения роутера — это подействует на весь дом.",
    lanWarn: "Сохранение на несколько секунд оборвёт интернет дома.", lanSave: "Сохранить", lanSaved: "Сохранено",
  },
  en: {
    title: "My router", on: "online", off: "offline", vpn: "VPN", direct: "Direct",
    goFor: "Go direct for:", d1h: "1 hour", dToday: "Till end of day", dForever: "Until I turn it off",
    until: (t) => `VPN is off, turns back on at ${t}`, forever: "VPN is off until you turn it back on",
    home: (n, s) => `Router “${n}” — ${s}`,
    applying: "Applying…", later: "Will apply once the router comes online",
    loc: "Location", auto: "Auto (recommended)", now: "now",
    locWarn: "Changing location drops the home internet for a few seconds.",
    switchTo: (n) => `Switch to “${n}”`,
    ms: "ms", noPing: "not measured", unavailable: "unavailable",
    noSub: "Your subscription has ended — renew it to manage the router.",
    forced: "The location of this router is set by the administrator.",
    noLocs: "The location list is unavailable right now.", tooOften: "Too many changes — try again later",
    lan: "Devices without VPN", lanOpen: "Choose devices", lanCount: (n) => `without VPN: ${n}`,
    lanHint: "A TV with streaming apps or a gaming PC — tick it and it works without VPN. Sites blocked without VPN won't open on it. All other devices stay on VPN.",
    lanOld: "This appears once the router's software updates. The update comes by itself — nothing to do.",
    lanWait: "The router is collecting its device list — this takes up to 5 minutes.",
    lanEmpty: "The router found no devices. Check they are connected and open the list later.",
    lanNoName: "No name", lanOnline: "online", lanOffline: "offline",
    lanRandom: "A phone with a random address: if it changes the address, tick it again.",
    lanIpv6: "IPv6 is on in your home network: part of the ticked devices' traffic may still go via VPN. If streaming fails, turn IPv6 off in the router's internet connection settings — it applies to the whole home.",
    lanWarn: "Saving drops the home internet for a few seconds.", lanSave: "Save", lanSaved: "Saved",
  },
};
let RT = RT_TEXTS.ru;
const rt = { items: [], dur: "1h", pick: null, poll: null, pollUntil: 0, holder: null, lan: {} };

function rtClock(iso) {
  return new Date(iso).toLocaleTimeString(RT === RT_TEXTS.ru ? "ru-RU" : "en-GB", { hour: "2-digit", minute: "2-digit" });
}
function rtBanner(r) {
  if (r.vpn_mode !== "direct") return "";
  return r.direct_until && !r.direct_forever ? RT.until(rtClock(r.direct_until)) : RT.forever;
}
function rtError(e) { return e && e.status === 429 ? RT.tooOften : (e && e.message) || "Ошибка"; }

async function rtRefresh() {
  try {
    const d = await api("GET", `${C}/routers`, null, true);
    rt.items = d.items || [];
    rtDraw();
    if (rt.items.some((r) => !r.applied)) rtPollStart();
  } catch {}
}
// Until the agent reports back: every 5 s, for at most 6 minutes (a v7 agent takes up to 5).
function rtPollStart() {
  rt.pollUntil = Date.now() + 6 * 60 * 1000;
  if (rt.poll) return;
  rt.poll = setInterval(async () => {
    if (document.hidden) return;
    if (Date.now() > rt.pollUntil || !rt.items.some((r) => !r.applied)) {
      clearInterval(rt.poll);
      rt.poll = null;
      rtDraw();
      return;
    }
    await rtRefresh();
  }, 5000);
}
async function rtSetDirect(r, duration) {
  try {
    const d = await api("POST", `${C}/routers/${r.id}/direct`, { duration, tz_offset_minutes: -new Date().getTimezoneOffset() }, true);
    Object.assign(r, { vpn_mode: d.vpn_mode, direct_until: d.direct_until, direct_forever: d.direct_forever, applied: false });
    rtDraw();
    rtPollStart();
  } catch (e) { toast(rtError(e)); }
}
async function rtSetLocation(r, pick) {
  try {
    await api("POST", `${C}/routers/${r.id}/location`, { host: pick.id }, true);
    rt.pick = null;
    r.location = pick.id ? { auto: false, id: pick.id, name: pick.name } : { auto: true, id: null, name: null };
    r.applied = false;
    rtDraw();
    rtPollStart();
  } catch (e) { toast(rtError(e)); }
}
function rtLocations(r) {
  const cur = r.location || { auto: true };
  const pick = rt.pick && rt.pick.routerId === r.id ? rt.pick : null;
  const row = (id, name, meta, off, on) => el("div", {
    class: `plan rt-loc${on ? " on" : ""}${off ? " off" : ""}${pick && pick.id === id ? " pick" : ""}`,
    onclick: () => {
      if (off) return;
      rt.pick = on ? null : { routerId: r.id, id, name };
      rtDraw();
    },
  }, [el("span", { class: "name" }, name), el("span", { class: "muted" }, meta)]);
  const box = el("div", { style: "margin-top:14px" }, [el("div", { class: "cap" }, RT.loc)]);
  if (!(r.locations || []).length) box.append(el("div", { class: "hint" }, RT.noLocs));
  box.append(row(null, RT.auto, cur.auto && cur.name ? `${RT.now}: ${cur.name}` : "", false, cur.auto));
  (r.locations || []).forEach((l) => {
    const meta = !l.available ? RT.unavailable : l.ping_ms != null ? `${l.ping_ms} ${RT.ms}` : RT.noPing;
    box.append(row(l.id, l.name, meta, !l.available, !cur.auto && cur.id === l.id));
  });
  box.append(el("div", { class: "hint" }, RT.locWarn));
  if (pick) {
    box.append(el("button", { class: "btn primary", disabled: r.can_manage ? null : "", onclick: () => rtSetLocation(r, pick) }, RT.switchTo(pick.name)));
  }
  return box;
}
// «Устройства без VPN»: opening the block asks the router for its device list (up to 5 min);
// the ticks are sent together on «Сохранить» — every save restarts the router's VPN once.
async function rtLanLoad(r) {
  const st = rt.lan[r.id];
  if (!st) return;
  try {
    const d = await api("GET", `${C}/routers/${r.id}/lan`, null, true);
    const first = !st.data;
    st.data = d;
    if (first) st.draft = new Set((d.items || []).filter((i) => i.selected).map((i) => i.mac));
    rtDraw();
  } catch (e) { toast(rtError(e)); }
}
function rtLanOpen(r) {
  const st = (rt.lan[r.id] = { data: null, draft: new Set(), until: Date.now() + 6 * 60 * 1000 });
  rtLanLoad(r);
  st.timer = setInterval(() => {
    const cur = rt.lan[r.id];
    if (!cur || cur !== st || Date.now() > st.until) { clearInterval(st.timer); return; }
    if (!document.hidden) rtLanLoad(r);
  }, 15000);
  rtDraw();
}
async function rtLanSave(r) {
  const st = rt.lan[r.id];
  try {
    await api("PUT", `${C}/routers/${r.id}/lan`, { macs: [...st.draft] }, true);
    toast(RT.lanSaved);
    st.data = null;
    await rtLanLoad(r);
    r.applied = false;
    rtPollStart();
  } catch (e) { toast(rtError(e)); }
}
function rtLan(r) {
  const info = r.lan || { supported: false, selected: 0 };
  const box = el("div", { style: "margin-top:14px" }, [
    el("div", { class: "li" }, [el("div", { class: "cap" }, RT.lan), info.selected ? el("span", { class: "muted" }, RT.lanCount(info.selected)) : null]),
  ]);
  if (!info.supported) { box.append(el("div", { class: "hint" }, RT.lanOld)); return box; }
  const st = rt.lan[r.id];
  box.append(el("div", { class: "hint" }, RT.lanHint));
  if (!st) {
    box.append(el("button", { class: "btn ghost", disabled: r.can_manage ? null : "", onclick: () => rtLanOpen(r) }, RT.lanOpen));
    return box;
  }
  const d = st.data;
  if (!d) return box;
  const items = d.items || [];
  if (!items.length) box.append(el("div", { class: "hint" }, d.listed_at ? RT.lanEmpty : RT.lanWait));
  items.forEach((i) => {
    const on = st.draft.has(i.mac);
    const meta = [i.ip, i.online ? RT.lanOnline : RT.lanOffline].filter(Boolean).join(" · ");
    box.append(el("label", { class: `plan rt-loc${on ? " on" : ""}`, style: "display:flex;gap:10px;align-items:center;cursor:pointer" }, [
      el("input", { type: "checkbox", checked: on ? "" : null, onchange: (e) => { if (e.target.checked) st.draft.add(i.mac); else st.draft.delete(i.mac); rtDraw(); } }),
      el("span", { style: "flex:1;min-width:0" }, [
        el("span", { class: "name" }, i.name || `${RT.lanNoName} (${i.mac.slice(-5)})`),
        el("div", { class: "muted", style: "font-size:12px" }, meta),
        i.random_mac ? el("div", { class: "muted", style: "font-size:12px" }, RT.lanRandom) : null,
      ]),
    ]));
  });
  if (d.ipv6) box.append(el("div", { class: "hint", style: "color:var(--warn)" }, RT.lanIpv6));
  const saved = new Set(items.filter((i) => i.selected).map((i) => i.mac));
  const changed = saved.size !== st.draft.size || [...st.draft].some((m) => !saved.has(m));
  if (changed) {
    box.append(el("div", { class: "hint" }, RT.lanWarn));
    box.append(el("button", { class: "btn primary", disabled: r.can_manage ? null : "", onclick: () => rtLanSave(r) }, RT.lanSave));
  }
  return box;
}
function rtCard(r) {
  const direct = r.vpn_mode === "direct";
  const locked = !r.can_manage;
  const seg = (on, text, action) => el("div", { class: `tab rt-seg${on ? " on" : ""}${locked ? " rt-off" : ""}`, onclick: () => { if (!on && !locked) action(); } }, text);
  const card = el("div", { class: "card" }, [
    el("div", { class: "li" }, [el("b", {}, r.label), el("span", { class: `pill ${r.online ? "ok" : "warn"}` }, r.online ? RT.on : RT.off)]),
    el("div", { class: "tabs", style: "margin-top:10px" }, [
      seg(!direct, RT.vpn, () => rtSetDirect(r, "off")),
      seg(direct, RT.direct, () => rtSetDirect(r, rt.dur)),
    ]),
  ]);
  const banner = rtBanner(r);
  if (banner) card.append(el("div", { class: "rt-banner" }, banner));
  if (!direct && !locked) {
    const durs = el("div", { class: "durs" });
    [["1h", RT.d1h], ["today", RT.dToday], ["forever", RT.dForever]].forEach(([id, text]) => {
      durs.append(el("div", { class: `dur${rt.dur === id ? " on" : ""}`, onclick: () => { rt.dur = id; rtDraw(); } }, text));
    });
    card.append(el("div", { class: "cap", style: "margin-top:12px" }, RT.goFor), durs);
  }
  if (r.applied === false) card.append(el("div", { class: "rt-applying" }, rt.poll ? RT.applying : RT.later));
  if (locked) card.append(el("div", { class: "hint", style: "color:var(--warn)" }, RT.noSub));
  if (r.can_choose_location) card.append(rtLocations(r));
  else card.append(el("div", { class: "hint", style: "margin-top:12px" }, RT.forced + (r.location && r.location.name ? ` ${RT.now}: ${r.location.name}` : "")));
  card.append(rtLan(r));
  return card;
}
function rtDraw() {
  if (!rt.holder) return;
  rt.holder.innerHTML = "";
  if (!rt.items.length) return;
  rt.items.filter((r) => r.vpn_mode === "direct").forEach((r) => {
    rt.holder.append(el("div", { class: "rt-banner", style: "margin:0 0 14px" }, RT.home(r.label, rtBanner(r))));
  });
  rt.holder.append(el("h2", { style: "font-size:16px;margin:4px 0 10px" }, RT.title), ...rt.items.map(rtCard));
}
function routersBlock(language) {
  RT = language === "en" ? RT_TEXTS.en : RT_TEXTS.ru;
  rt.holder = el("div", {});
  rtRefresh();
  return rt.holder;
}

/* ---------- account & sign-in methods (linking) ---------- */

async function linkedCard() {
  let d;
  try { d = await api("GET", `${C}/linked`, null, true); }
  catch { return el("div", {}); }

  const card = el("div", { class: "card" }, [el("h2", {}, "Аккаунт и входы")]);

  // e-mail
  card.append(el("div", { class: "li" }, [
    el("span", { class: "muted" }, "Почта"),
    d.email
      ? el("b", {}, d.email + (d.email_verified ? "" : " (не подтверждена)"))
      : el("span", { class: "link", onclick: () => linkEmailForm(card) }, "Привязать"),
  ]));

  // telegram
  card.append(el("div", { class: "li" }, [
    el("span", { class: "muted" }, "Telegram"),
    d.telegram
      ? el("b", {}, d.telegram.username ? "@" + d.telegram.username : "привязан")
      : el("span", { class: "link", onclick: async () => {
          try {
            const r = await api("POST", `${C}/link/telegram`, null, true);
            card.append(el("div", { class: "hint" }, "Открой бота — аккаунты свяжутся автоматически. Ссылка одноразовая, живёт 15 минут."));
            card.append(el("a", { class: "btn primary", href: r.url, target: "_blank" }, "Открыть бота и привязать"));
          } catch (e) { toast(e.message); }
        } }, "Привязать"),
  ]));

  // oauth providers
  const linkedSet = new Set((d.oauth || []).map((o) => o.provider));
  (d.oauth || []).forEach((o) => {
    card.append(el("div", { class: "li" }, [
      el("span", { class: "muted" }, OAUTH_LABELS[o.provider] || o.provider),
      el("span", {}, [
        el("b", {}, o.display_name || o.email || "привязан"),
        el("span", { class: "link", style: "margin-left:10px", onclick: async () => {
          try { await api("DELETE", `${C}/link/oauth/${o.provider}`, null, true); toast("Отвязано"); route("cabinet"); }
          catch (e) { toast(e.message); }
        } }, "отвязать"),
      ]),
    ]));
  });
  (d.available_providers || []).filter((p) => !linkedSet.has(p)).forEach((p) => {
    card.append(el("div", { class: "li" }, [
      el("span", { class: "muted" }, OAUTH_LABELS[p] || p),
      el("span", { class: "link", onclick: () => oauthGo(p, true) }, "Привязать"),
    ]));
  });

  return card;
}

function linkEmailForm(card) {
  const email = el("input", { type: "email", placeholder: "you@example.com", autocomplete: "email" });
  const pass = el("input", { type: "password", placeholder: "Пароль для входа на сайте", autocomplete: "new-password" });
  const box = el("div", {}, [
    el("label", {}, "E-mail"), email,
    el("label", {}, "Пароль"), pass,
  ]);
  const send = el("button", { class: "btn primary", onclick: async () => {
    if (pass.value.length < 8) return toast("Пароль от 8 символов");
    try {
      await api("POST", `${C}/link/email`, { email: email.value.trim(), password: pass.value }, true);
      box.innerHTML = "";
      const code = el("input", { type: "text", inputmode: "numeric", placeholder: "Код из письма" });
      box.append(el("div", { class: "hint" }, `Отправили код на ${email.value.trim()}`), code,
        el("button", { class: "btn primary", onclick: async () => {
          try {
            await api("POST", `${C}/link/email/confirm`, { code: code.value.trim() }, true);
            toast("Почта привязана"); route("cabinet");
          } catch (e) { toast(e.message); }
        } }, "Подтвердить"));
    } catch (e) { toast(e.message); }
  } }, "Получить код");
  box.append(send);
  card.append(box);
}

/* ---------- «Поддержка» ----------
   The same chat as the mini-app (/api/cabinet/support): the AI answers at once, an operator
   replies here (and in Telegram, if it is linked). Logged-in users only — no anonymous
   tickets. The server tags these messages «Сайт» by the web session itself. */

const sup = { messages: [], status: null, sending: false, poll: null, list: null, note: null };

// /web/#support (the site's «Поддержка») — remembered for this tab until the visitor is in,
// so it survives the login form and an OAuth round-trip.
function wantsSupport() { try { return sessionStorage.getItem("wc_support") === "1"; } catch { return false; } }
function setWantsSupport(on) {
  try { if (on) sessionStorage.setItem("wc_support", "1"); else sessionStorage.removeItem("wc_support"); } catch {}
}

function supStop() { clearInterval(sup.poll); sup.poll = null; }

async function supLoad() {
  const d = await api("GET", `${C}/support`, null, true);
  const fresh = d.messages || [];
  const changed = fresh.length !== sup.messages.length || d.status !== sup.status;
  sup.messages = fresh;
  sup.status = d.status;
  return changed;
}

function supBubble(m) {
  const kids = [];
  // only server-built upload paths (defence in depth: never a javascript:/foreign URL)
  if (m.image && /^\/uploads\/[\w\/.-]+$/.test(m.image) && !m.image.includes("..")) kids.push(el("img", { src: m.image, alt: "скриншот", onclick: () => window.open(m.image, "_blank") }));
  if (m.text) kids.push(el("div", {}, m.text));
  if (m.at) kids.push(el("div", { class: "at" }, new Date(m.at).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })));
  return el("div", { class: `bubble ${m.from === "you" ? "you" : "them"}` }, kids);
}

function supDraw() {
  if (!sup.list) return;
  sup.list.innerHTML = "";
  if (!sup.messages.length) {
    sup.list.append(el("div", { class: "hint" }, "Опишите вопрос — ответим здесь. Можно приложить скриншот (📎)."));
  }
  sup.messages.forEach((m) => sup.list.append(supBubble(m)));
  sup.list.scrollTop = sup.list.scrollHeight;
  // The last word is the customer's and the thread is open — nobody (AI included) has
  // answered: an operator is on the way. Derived from the server, so it survives a reload.
  const last = sup.messages[sup.messages.length - 1];
  sup.note.innerHTML = "";
  if (sup.sending) sup.note.append(el("div", { class: "hint" }, "Отправляем…"));
  else if (last && last.from === "you" && sup.status === "open") {
    sup.note.append(el("div", { class: "sup-wait" }, "Подключаем оператора — ответ появится здесь. Можно закрыть страницу и вернуться позже."));
  }
}

// Operator replies arrive without a reload: a quiet poll while the tab is visible.
function supPollStart() {
  if (sup.poll) return;
  sup.poll = setInterval(async () => {
    if (view !== "support") { supStop(); return; }
    if (document.hidden || sup.sending) return;
    try { if (await supLoad()) supDraw(); } catch {}
  }, 10000);
}

// Multipart upload with the same one-shot token refresh as api().
async function supUpload(file, text, _retried) {
  const form = new FormData();
  form.append("file", file);
  if (text) form.append("text", text);
  const res = await fetch(`${C}/support/photo`, { method: "POST", headers: { Authorization: "Bearer " + store.access }, body: form });
  if (res.status === 401 && store.refresh && !_retried && await tryRefresh()) return supUpload(file, text, true);
  if (res.status === 413) throw new Error("Файл больше 10 МБ");
  if (res.status === 429) throw new Error("Слишком часто — попробуйте через минуту");
  if (!res.ok) throw new Error("Не удалось отправить картинку (jpg, png, webp)");
}

async function supportView() {
  const root = el("div", {}, [brand(), cabTabs("support")]);
  try { await supLoad(); }
  catch (e) {
    // Session gone: log in again and come straight back to the chat.
    if (e && (e.status === 401 || e.status === 403)) { store.clear(); setWantsSupport(true); route("auth"); return el("div", {}); }
    root.append(el("div", { class: "card" }, [
      el("div", { class: "hint" }, "Не удалось загрузить переписку. Проверь соединение."),
      el("button", { class: "btn", onclick: () => route("support") }, "Обновить"),
    ]));
    return root;
  }
  sup.list = el("div", { class: "sup-list" });
  sup.note = el("div", {});
  const input = el("textarea", { rows: "2", maxlength: "4000", placeholder: "Опишите вопрос…" });
  const file = el("input", { type: "file", accept: "image/jpeg,image/png,image/webp", style: "display:none" });
  const sendBtn = el("button", { class: "btn primary" }, "Отправить");
  const attachBtn = el("button", { class: "btn ghost", title: "Прикрепить скриншот" }, "📎");

  function busy(on) {
    sup.sending = on;
    sendBtn.disabled = on;
    attachBtn.disabled = on;
    supDraw();
  }
  async function sendText() {
    const text = input.value.trim();
    if (!text || sup.sending) return;
    sup.messages = sup.messages.concat([{ from: "you", text }]);
    input.value = "";
    busy(true);
    try {
      const r = await api("POST", `${C}/support`, { text }, true);
      if (r && r.ai_outcome === "escalate") toast("Подключаем оператора");
    } catch (e) {
      toast(e.message);
      input.value = text;
    }
    try { await supLoad(); } catch {}
    busy(false);
  }
  async function sendPhoto(f) {
    if (!f || sup.sending) return;
    if (f.size > 10 * 1024 * 1024) return toast("Файл больше 10 МБ");
    const caption = input.value.trim();
    busy(true);
    try {
      await supUpload(f, caption);
      input.value = "";
    } catch (e) { toast(e.message); }
    try { await supLoad(); } catch {}
    busy(false);
  }
  sendBtn.onclick = sendText;
  attachBtn.onclick = () => file.click();
  file.addEventListener("change", () => { const f = file.files && file.files[0]; file.value = ""; sendPhoto(f); });
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendText(); } });
  input.addEventListener("paste", (e) => {
    const f = Array.from((e.clipboardData && e.clipboardData.files) || []).find((x) => x.type.startsWith("image/"));
    if (f) { e.preventDefault(); sendPhoto(f); }
  });

  root.append(el("div", { class: "card" }, [
    el("h2", {}, "Поддержка"),
    sup.list,
    sup.note,
    el("div", { class: "sup-row" }, [file, attachBtn, input, sendBtn]),
    el("div", { class: "hint" }, "Enter — отправить, Shift+Enter — новая строка. Скриншот можно вставить из буфера."),
  ]));
  if (supportTelegram) {
    root.append(el("div", { class: "card" }, [
      el("div", { class: "hint", style: "margin-top:0" }, "Удобнее в Telegram? Напишите нам там:"),
      el("a", { class: "btn ghost", href: `https://t.me/${supportTelegram}`, target: "_blank", rel: "noopener" }, "Написать в Telegram"),
    ]));
  }
  supDraw();
  supPollStart();
  return root;
}

/* ---------- router ---------- */

let view = "auth";
let renderSeq = 0;
function route(v) { view = v; render(); }

async function render() {
  // A render is async (cabinetView awaits /me). If it fails auth mid-flight it calls
  // route("auth"), which starts a NESTED render; without this guard the outer render would
  // then overwrite the freshly drawn auth screen with cabinetView's empty fallback node —
  // a blank white page. The seq check makes a superseded render bail instead of clobbering.
  const seq = ++renderSeq;
  // Logged in after coming from the site's «Поддержка» → straight to the chat.
  if (view === "cabinet" && wantsSupport()) { setWantsSupport(false); view = "support"; }
  if (view !== "support") supStop();
  const a = app();
  a.innerHTML = "";
  a.append(el("div", { class: "muted center" }, "…"));
  let node;
  if (view === "cabinet") node = await cabinetView();
  else if (view === "support") node = await supportView();
  else if (view === "reset") node = await resetView();
  else if (view === "login-link") node = await loginLinkView();
  else node = authView();
  if (seq !== renderSeq) return;  // a newer render superseded us
  a.innerHTML = "";
  a.append(node);
}

async function boot() {
  const params = new URLSearchParams(location.search);
  // Links from our letters carry their token in the fragment (never sent to the server):
  // #reset=<token> — set a new password; #login=<token> — one-click login of a guest account.
  const frag = new URLSearchParams(location.hash.replace(/^#/, ""));
  if (frag.get("reset") || frag.get("login")) {
    history.replaceState({}, "", location.pathname + location.search);  // drop it from the address bar
    resetToken = frag.get("reset") || "";
    loginToken = resetToken ? "" : frag.get("login");
    await loadBrand();
    route(resetToken ? "reset" : "login-link");  // asks «это вы?» before using the token
    return;
  }
  // /web/#support or ?support — the site's «Поддержка»: the chat, after login if needed.
  if (params.get("support") !== null || location.hash === "#support") {
    setWantsSupport(true);
    history.replaceState({}, "", location.pathname);
  }
  // /web/?renew=1 — straight to «Продлить» (the site's button); ?renewed=1 — back from paying.
  if (params.get("renew") !== null || location.hash === "#renew") authTab = "renew";
  if (params.get("renewed") !== null) {
    await loadBrand();
    const a = app();
    a.innerHTML = "";
    a.append(el("div", {}, [brand(), renewedCard()]));
    history.replaceState({}, "", location.pathname);
    return;
  }
  // The provider can bounce back with an error instead of a code (user pressed «Отмена»,
  // redirect URI mismatch…). Say so — silently showing the login form again reads as
  // «авторизация не проходит».
  if (params.get("error") && !params.get("code")) {
    const desc = params.get("error_description") || params.get("error");
    toast(`Вход не удался: ${desc}`);
    history.replaceState({}, "", location.pathname);
  }
  // OAuth callback: /web?code=...&state=... (VK ID also appends &device_id=...)
  if (params.get("code") && params.get("state")) {
    const provider = params.get("provider") || localStorage.getItem("wc_oauth_provider") || "google";
    const linking = localStorage.getItem("wc_oauth_link") === "1";
    try {
      const d = await api("POST", `${A}/oauth/callback`, {
        provider,
        code: params.get("code"),
        state: params.get("state"),
        device_id: params.get("device_id") || null,
      });
      if (d.access_token) store.set(d.access_token, d.refresh_token);
      if (linking && d.ok) toast(`${OAUTH_LABELS[d.linked] || d.linked} привязан`);
    } catch (e) { toast(e.message); }
    localStorage.removeItem("wc_oauth_link");
    history.replaceState({}, "", location.pathname);
  }
  // guest success returns with an auto-login token stashed before redirect
  const auto = localStorage.getItem("wc_auto");
  if (auto && !store.access) {
    try {
      const d = await api("POST", `${A}/login/auto`, { token: auto });
      store.set(d.access_token, d.refresh_token);
      localStorage.removeItem("wc_auto");  // spent — remove only on success
    } catch (e) {
      // A guest has no password: wc_auto is their ONLY way into the freshly bought account.
      // Burn it only when the server says it's truly invalid (401); on a transient 5xx /
      // network error keep it so a reload can retry, instead of stranding a paying user.
      if (e && e.status === 401) localStorage.removeItem("wc_auto");
    }
  }
  await loadBrand();  // owner title before first paint (falls back to CipherWay)
  view = store.access ? "cabinet" : "auth";
  render();
}

boot();

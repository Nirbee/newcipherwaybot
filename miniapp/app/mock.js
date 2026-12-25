/* Standalone-preview data (used outside Telegram or with ?mock=1).
   Shapes match /api/cabinet/* exactly. Demo values from the design spec. */
window.__MOCK__ = {
  me: {
    user: {
      id: 1,
      first_name: "Алексей",
      username: "alex_k",
      language: "ru",
      currency: "RUB",
      balance_minor: 15000,
      referral_code: "AB12CD",
      personal_discount_pct: 0,
      is_trial_available: false,
    },
    subscription: {
      status: "active",
      is_trial: false,
      plan_id: 1,
      plan_name: "VPN",
      start_at: "2026-06-10T00:00:00Z",
      expire_at: new Date(Date.now() + 23 * 864e5).toISOString(),
      device_limit: 5,
      traffic: { used_bytes: 44238914560, limit_bytes: 0, unlimited: true },
      subscription_url: "https://sub.vpn.app/u/8fk2m3n9x7q1w5e8r4t6y2u9a3",
      crypto_link: null,
    },
    app: { template: "a", title: "VPN", greeting: null, accent_color: null, bot_username: "bot_vpn4_bot", sales_mode: "plans", payment_order: ["balance"], balance_enabled: true },
  },
  // Own key on purpose: without it __MOCK__["constructor"] resolves to Object.prototype.constructor.
  // Preview the constructor UI with ?mock=1&sales=constructor.
  constructor: {
    currency: "RUB",
    stars_rate: 200,
    periods: [
      { id: 1, days: 30, months: 1, price_minor: 9900 },
      { id: 2, days: 90, months: 3, price_minor: 24900 },
      { id: 3, days: 180, months: 6, price_minor: 44900 },
    ],
    traffic_packs: [
      { id: 1, gb: 50, price_minor: 0 },
      { id: 2, gb: 200, price_minor: 5000 },
      { id: 3, gb: 0, price_minor: 15000 },
    ],
  },
  // Preview of the Router tab's panel («Мой роутер»), same shape as GET /api/cabinet/routers.
  routers: {
    items: [{
      id: 1, label: "Дом", online: true, can_manage: true, can_choose_location: true,
      vpn_mode: "direct", direct_until: new Date(Date.now() + 36e5).toISOString(), direct_forever: false,
      applied: true,
      location: { auto: true, id: null, name: "Нидерланды" },
      locations: [
        { id: "aaa", name: "Нидерланды", ping_ms: 48, available: true, measured_at: new Date().toISOString() },
        { id: "bbb", name: "Германия", ping_ms: 61, available: true, measured_at: new Date().toISOString() },
        { id: "ccc", name: "Финляндия", ping_ms: null, available: false, measured_at: new Date().toISOString() },
      ],
      lan: { supported: true, selected: 1 },
    }],
  },
  // «Устройства без VPN» of that router, same shape as GET /api/cabinet/routers/{id}/lan.
  "routers/1/lan": {
    supported: true, applied: true, ipv6: false, listed_at: new Date().toISOString(),
    items: [
      { mac: "00:16:3e:00:00:01", name: "Телевизор", ip: "192.168.1.20", online: true, random_mac: false, selected: true },
      { mac: "00:16:3e:00:00:02", name: "Игровой ПК", ip: "192.168.1.30", online: false, random_mac: false, selected: false },
      { mac: "02:00:00:00:00:03", name: "", ip: "192.168.1.40", online: true, random_mac: true, selected: false },
    ],
  },
  plans: {
    currency: "RUB",
    items: [
      {
        id: 1,
        public_code: "vpn",
        name: "VPN",
        description: "Безлимитный трафик · до 5 устройств",
        traffic_limit_bytes: 0,
        device_limit: 5,
        category: "app",
        is_current: true,
        durations: [
          { days: 30, months: 1, price_minor: 19900, price_stars: 149 },
          { days: 90, months: 3, price_minor: 49900, price_stars: 379 },
          { days: 365, months: 12, price_minor: 149000, price_stars: 1090 },
        ],
      },
      {
        id: 2,
        public_code: "vpn-router",
        name: "VPN для роутера",
        description: "Один тариф на всю домашнюю сеть",
        traffic_limit_bytes: 0,
        device_limit: 1,
        category: "router",
        is_current: false,
        durations: [
          { days: 30, months: 1, price_minor: 29900, price_stars: 224 },
          { days: 365, months: 12, price_minor: 249000, price_stars: 1820 },
        ],
      },
    ],
  },
  referral: {
    code: "AB12CD",
    link: "https://t.me/bot_vpn4_bot?start=ref_AB12CD",
    bonus_days: 7,
    commission_percent: 10,
    invited_count: 3,
    earnings_minor: 0,
  },
  payments: {
    items: [
      { id: 3, type: "subscription_payment", status: "completed", amount_minor: 49900, currency: "RUB", method: "stars", created_at: "2026-06-10T09:30:00Z" },
      { id: 2, type: "deposit", status: "completed", amount_minor: 50000, currency: "RUB", method: "card", created_at: "2026-05-02T14:12:00Z" },
      { id: 1, type: "subscription_payment", status: "completed", amount_minor: 19900, currency: "RUB", method: "sbp", created_at: "2026-04-01T10:05:00Z" },
    ],
  },
  connection: {
    subscription_url: "https://sub.vpn.app/u/8fk2m3n9x7q1w5e8r4t6y2u9a3",
    expires_at: new Date(Date.now() + 23 * 864e5).toISOString(),
    deep_links: {
      happ: "happ://add/https://sub.vpn.app/u/8fk2...",
      v2raytun: "v2raytun://import/https://sub.vpn.app/u/8fk2...",
      hiddify: "hiddify://import/https://sub.vpn.app/u/8fk2...",
      streisand: "streisand://import/https://sub.vpn.app/u/8fk2...",
    },
    apps: [
      { key: "happ", label: "Happ", deep_link: "happ://add/https://sub.vpn.app/u/8fk2...", stores: { windows: "https://github.com/Happ-proxy/happ-desktop/releases/latest", default: "https://happ.su/" } },
      { key: "v2raytun", label: "v2RayTun", deep_link: "v2raytun://import/https://sub.vpn.app/u/8fk2...", stores: { default: "https://v2raytun.com/" } },
      { key: "hiddify", label: "Hiddify", deep_link: "hiddify://import/https://sub.vpn.app/u/8fk2...", stores: { default: "https://github.com/hiddify/hiddify-app/releases/latest" } },
      { key: "streisand", label: "Streisand", deep_link: "streisand://import/https://sub.vpn.app/u/8fk2...", stores: { default: "https://apps.apple.com/app/streisand/id6450534064" } },
    ],
  },
};

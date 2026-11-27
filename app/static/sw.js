// Service worker PhoneDrop.
// 1) Нужен, чтобы телефон считал сайт устанавливаемым приложением.
// 2) Показывает push-уведомления, когда приложение закрыто.
// 3) Принимает «Поделиться» из других приложений и даёт выбрать, куда отправить.
// Страницы и данные не кэширует — они всегда идут напрямую с сервера.

// Safari (iPhone, iPad, Mac): там push обязан всегда показывать уведомление.
const APPLE = /AppleWebKit/.test(self.navigator.userAgent) && !/Chrome|Chromium|CriOS|Android|Edg/.test(self.navigator.userAgent);

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

// «Поделиться» из другого приложения (Android): файлы и текст кладём во временный «ящик» на телефоне
// и открываем выбор — в какой чат или инструмент их отправить. На сервер ничего не уходит, пока не выбрал.
const SHARE_BOX = "pd-share-inbox";

async function acceptShare(request) {
  try {
    const form = await request.formData();
    const files = form.getAll("files").filter((f) => f && typeof f === "object" && f.size > 0);
    const text = ["title", "text", "url"].map((k) => form.get(k)).filter((v) => typeof v === "string" && v.trim())
      .map((v) => v.trim()).filter((v, i, all) => all.indexOf(v) === i).join("\n");
    await caches.delete(SHARE_BOX);
    const box = await caches.open(SHARE_BOX);
    for (let i = 0; i < files.length; i++) {
      const f = files[i];
      await box.put(`/__share/${i}`, new Response(f, { headers: {
        "Content-Type": f.type || "application/octet-stream", "X-Name": encodeURIComponent(f.name || "file") } }));
    }
    await box.put("/__share/meta", new Response(JSON.stringify({ text, count: files.length, at: Date.now() }),
      { headers: { "Content-Type": "application/json" } }));
    return Response.redirect("/chat?share=pick", 303);
  } catch {
    return Response.redirect("/chat?share=error", 303);
  }
}

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method === "POST" && url.pathname === "/share" && url.origin === self.location.origin) {
    event.respondWith(acceptShare(event.request));
    return;
  }
  // Остальные POST (отправка файлов) не трогаем — браузер обработает сам.
  if (event.request.method !== "GET" || event.request.mode !== "navigate") return;
  event.respondWith(
    fetch(event.request).catch(
      () =>
        new Response(
          "<meta name=viewport content='width=device-width'><p style='font:17px system-ui;padding:24px'>Нет интернета. PhoneDrop работает только онлайн.</p>",
          { headers: { "Content-Type": "text/html; charset=utf-8" } }
        )
    )
  );
});

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = {};
  }
  // Звонок повторяется каждые 5 секунд: прежнее уведомление убираем, чтобы в шторке не копилась
  // пачка одинаковых, а новое снова звенело (на iPhone это единственный способ «звонить»).
  const show = async (extra = {}) => {
    if (String(data.tag || "").startsWith("call-")) {
      try { (await self.registration.getNotifications({ tag: data.tag })).forEach((n) => n.close()); } catch { /* не важно */ }
    }
    return self.registration.showNotification(data.title || "PhoneDrop", {
      body: data.body || "Новое сообщение",
      tag: data.tag || "phonedrop",
      renotify: true,  // новое сообщение в том же чате снова звенит, а не тихо заменяет старое
      timestamp: Date.now(),
      icon: "/static/icons/icon-192.png",
      badge: "/static/icons/badge-96.png",
      data: { url: data.url || "/" },
      requireInteraction: !!data.ring,  // входящий звонок висит, пока не нажмёшь
      ...extra,
    });
  };
  event.waitUntil(
    (async () => {
      const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      const open = windows.filter((w) => w.visibilityState === "visible" && w.focused !== false);
      if (!open.length) return show();
      // PhoneDrop открыт на экране — пусть само приложение покажет баннер и сыграет звук.
      for (const w of open) w.postMessage({ type: "pd-push", data: { ...data, system: APPLE } });
      // iPhone/Safari отключает подписку, если push не показал уведомление (3 раза — и всё).
      // Поэтому там показываем его всегда, но без звука — звук играет приложение.
      if (APPLE) await show({ silent: true });
    })()
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const target = new URL(event.notification.data?.url || "/", self.location.origin);
  event.waitUntil(
    (async () => {
      const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      // Уже открытая вкладка нужной страницы — просто переключаемся на неё.
      const existing = windows.find((w) => new URL(w.url).pathname === target.pathname);
      if (existing) {
        await existing.focus();
        if (target.search) existing.navigate(target.href).catch(() => {});
        return;
      }
      await self.clients.openWindow(target.href);
    })()
  );
});

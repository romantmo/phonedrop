// PhoneDrop — компьютер: QR-код, режим «чужой/мой», уведомления и общий список чатов:
// телефон, другие мои компьютеры (большие файлы) и люди (чаты по коду, открываются в новой вкладке).
"use strict";

(() => {
  const { $, el, api, toast, Chat, push } = PD;
  const ROLE = "pc";
  let settingsFolded = false;
  let state = null;
  let pairTimer = null;
  let starting = false;

  const chat = new Chat({
    role: ROLE,
    enterSends: true, // на компьютере Enter — отправить, Shift+Enter — новая строка
    onEvent,
    onClosed,
    onResync: resync,
    onConnection: (ok) => { if (!ok) setPeer(tx("нет связи с сервером…")); },
  });

  const setPeer = (text) => ($("peerStatus").textContent = text);

  function render() {
    const linked = state.linked;
    const remember = state.device.mode === "remember";
    $("pairBox").hidden = linked;
    $("composer").hidden = !linked;
    $("logoutBtn").hidden = !linked;
    $("relinkBtn").hidden = !(linked && remember);
    $("usersBtn").hidden = !(linked && state.admin);
    // Настройки открыты, пока компьютер не подключён (выбрать режим до сканирования), потом сворачиваются.
    if (!linked) $("settingsBox").open = true;
    else if (!settingsFolded) { settingsFolded = true; $("settingsBox").open = false; }
    const place = state.device.place || "";
    for (const b of document.querySelectorAll("#placeSeg button")) b.classList.toggle("on", b.dataset.place === place);
    $("setSummary").textContent = [state.device.label, remember ? tx("🔒 постоянный") : tx("⏳ временный"),
      place === "home" ? tx("🏠 дом") : place === "work" ? tx("🏢 работа") : ""].filter(Boolean).join(" · ");
    $("tabs").hidden = !linked;  // чаты и инструменты — только для подключённого к телефону компьютера
    if (!linked) { showSection("chat"); selectChat("phone"); }
    $("chatsCard").hidden = !linked || section !== "chat";
    renderChats();
    if (document.activeElement !== $("deviceName")) {
      $("deviceName").value = state.device.label;
      $("saveNameBtn").hidden = true;
    }
    for (const radio of document.querySelectorAll("input[name=mode]")) radio.checked = radio.value === state.device.mode;
    $("rememberHint").textContent =
      tx("Запомнить компьютер. Переписка сохраняется, файлы хранятся {0} дней. Для своих компьютеров — дома или на работе", state.file_ttl_days);
    $("noteText").textContent = remember
      ? tx("🔒 Любой, кто сядет за этот компьютер, увидит переписку. Отключить можно кнопкой ниже или с телефона.")
      : tx("⏳ Когда закроешь вкладку, через минуту переписка и файлы удалятся с сервера. Скачанные файлы остаются в «Загрузках» — на чужом компьютере удаляй их сам.");
    $("emptyIcon").textContent = linked ? "💬" : "📷";
    $("emptyTitle").textContent = linked ? tx("Пока пусто") : tx("Отсканируй QR-код слева");
    $("emptyText").textContent = linked
      ? tx("Отправь с телефона фото, файл, текст или голосовое. Отсюда тоже можно: перетащи файл в окно или нажми Ctrl+V.")
      : tx("Наведи камеру телефона на код — и можно переписываться.");
    setPeer(!linked ? tx("не подключён") : state.phone_online ? tx("в сети") : tx("не в сети — сообщения дождутся"));
    renderPush();
  }

  function renderPush() {
    const status = push.status();
    const show = state.linked && status !== "unsupported";
    $("pushBtn").hidden = !show || status !== "default";
    $("pushText").hidden = !show || status === "default";
    $("pushText").textContent = status === "granted"
      ? tx("🔔 Уведомления включены — придут, даже когда вкладка свёрнута.")
      : tx("🔕 Уведомления запрещены в браузере. Разреши их через значок замка в адресной строке.");
  }

  function showPair(pair) {
    clearInterval(pairTimer);
    // SVG-код QR сгенерирован нашим же сервером из нашей ссылки — пользовательских данных в нём нет.
    $("qr").innerHTML = pair.qr_svg;
    const until = Date.now() + pair.expires_in * 1000;
    const tick = () => {
      const left = Math.max(0, Math.round((until - Date.now()) / 1000));
      $("pairExpires").textContent = tx("Код действует ещё {0}:{1}", Math.floor(left / 60), String(left % 60).padStart(2, "0"));
      if (left === 0) {
        clearInterval(pairTimer);
        newPairCode(); // пока телефон не подключён — код обновляется сам
      }
    };
    tick();
    pairTimer = setInterval(tick, 1000);
  }

  async function newPairCode() {
    try {
      const { pair } = await api(ROLE, "/api/pc/pair", { method: "POST" });
      showPair(pair);
    } catch (e) {
      if (e.status === 401 || e.status === 409) start();
      else toast(e.message, true);
    }
  }

  async function start() {
    if (starting) return;
    starting = true;
    try {
      state = await api(ROLE, "/api/pc/session", { method: "POST" });
      chat.chatId = state.chat_id;
      chat.maxUploadMb = state.max_upload_mb;
      chat.setMessages(state.messages || []);
      if (state.pair) showPair(state.pair);
      else clearInterval(pairTimer);
      $("pcGoogle").hidden = !(state.google && !state.linked);
      render();
      chat.connect();
      if (state.linked) { push.sync(ROLE, state.vapid_key); PDPcChat.refresh(); PDPeople.refresh(); }
    } catch (e) {
      toast(e.message, true);
      setTimeout(start, 5000);
    } finally {
      starting = false;
    }
  }

  async function resync() {
    if (!state || !state.linked) return start();
    try {
      Object.assign(state, await api(ROLE, "/api/state"));
      chat.setMessages(state.messages);
      render();
    } catch (e) {
      if (e.status === 401) onClosed("unauthorized");
    }
  }

  function onEvent(msg) {
    if (msg.type === "linked") {
      toast(tx("Телефон подключён"));
      start();
    } else if (msg.type === "transfers_changed") {
      PDPcChat.refresh();
    } else if (msg.type === "rooms_changed") {
      PDPeople.refreshSoon();
    } else if (msg.type === "relinked") {
      closeRelink();
      toast(tx("Телефон переподключён — все чаты на нём"));
    } else if (msg.type === "presence") {
      state.phone_online = msg.phone_online;
      render();
    } else if (msg.type === "place") {
      state.device.place = msg.place;  // поменяли с телефона
      render();
    } else if (msg.type === "renamed") {
      state.device.label = msg.label; // переименовали с телефона
      render();
    }
  }

  function onClosed(reason) {
    chat.stop();
    clearInterval(pairTimer);
    const texts = {
      phone_removed: tx("Телефон отключил этот компьютер — переписка удалена"),
      expired: tx("Компьютер долго не использовался и был отключён"),
      reattached: tx("Готово — переписка восстановлена"),
      moved: tx("Этот чат открыли в другом браузере — здесь он отключён"),
    };
    if (texts[reason]) toast(texts[reason]);
    start();
  }

  // ---------- режим «чужой / мой»
  for (const radio of document.querySelectorAll("input[name=mode]")) {
    radio.addEventListener("change", async () => {
      if (!radio.checked || !state) return;
      try {
        await api(ROLE, "/api/pc/mode", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode: radio.value }),
        });
        state.device.mode = radio.value;
        toast(radio.value === "remember" ? tx("Компьютер запомнен") : tx("Переписка удалится после закрытия вкладки"));
      } catch (e) {
        toast(e.message, true);
      }
      render();
    });
  }

  // ---------- название компьютера
  const nameInput = $("deviceName");
  nameInput.addEventListener("input", () => {
    $("saveNameBtn").hidden = !nameInput.value.trim() || nameInput.value.trim() === state.device.label;
  });
  async function saveName() {
    const name = nameInput.value.trim();
    if (!name || name === state.device.label) return;
    try {
      const { label } = await api(ROLE, "/api/pc/rename", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      state.device.label = label;
      nameInput.blur();
      toast(tx("Название сохранено"));
    } catch (e) {
      toast(e.message, true);
    }
    render();
  }
  $("saveNameBtn").addEventListener("click", saveName);
  nameInput.addEventListener("keydown", (e) => { if (e.key === "Enter") saveName(); });
  nameInput.addEventListener("blur", () => setTimeout(() => {
    if (document.activeElement !== $("saveNameBtn")) render();
  }, 150));

  for (const b of document.querySelectorAll("#placeSeg button")) {
    b.addEventListener("click", async () => {
      try {
        const { place } = await api(ROLE, "/api/pc/place", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ place: b.dataset.place }),
        });
        state.device.place = place;
      } catch (e) {
        toast(e.message, true);
      }
      render();
    });
  }
  $("usersBtn").addEventListener("click", () => PDAdmin.open());

  $("pushBtn").addEventListener("click", async () => {
    try {
      await push.enable(ROLE, state.vapid_key);
      toast(tx("Уведомления включены"));
    } catch (e) {
      toast(e.message, true);
    }
    renderPush();
  });

  // ---------- вкладки «Чаты | Инструменты»
  let section = "chat";
  let target = "phone";  // открытый чат: "phone" или id другого моего компьютера

  // Push пришёл, пока вкладка открыта: сообщение от телефона «на экране», только если открыт чат с ним.
  PD.alerts.isCurrent = (data) => !!state && data.tag === state.chat_id && target === "phone" && !$("chatsCard").hidden;
  PD.alerts.open = (url, data) => {
    if (state && data.tag === state.chat_id) selectChat("phone");
    else if (url.startsWith("/room/")) window.open(url, "_blank", "noopener");
    else PDPcChat.refresh();
  };
  function showSection(name) {
    section = name;
    $("dropZone").hidden = name !== "chat" || target !== "phone";
    $("pcMain").hidden = name !== "chat" || target === "phone";
    $("toolsMain").hidden = name !== "tools";
    $("chatsCard").hidden = !(state && state.linked) || name !== "chat";
    for (const [id, value] of [["tabChat", "chat"], ["tabTools", "tools"]]) {
      $(id).classList.toggle("on", section === value);
      $(id).setAttribute("aria-selected", String(section === value));
    }
    if (name === "tools" && $("toolView").hidden) showToolsHome();
  }

  function selectChat(id) {
    target = PDPcChat.devices().some((d) => d.id === id) ? id : "phone";
    if (target === "phone") PDPcChat.hide();
    else PDPcChat.show(target);
    showSection("chat");
    renderChats();
  }

  // Общий список чатов слева.
  const monitorIco = () => {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("class", "ico");
    svg.innerHTML = '<rect x="2.5" y="4" width="19" height="12.5" rx="2" fill="none" stroke="currentColor" stroke-width="2"/><path d="M8.5 20.5h7M12 16.5v4" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>';
    return svg;
  };
  function row(attrs, ava, title, sub, online, badge) {
    return el(attrs.href ? "a" : "button", Object.assign({ class: "pc-row" + (attrs.on ? " on" : "") }, attrs.href
      ? { href: attrs.href, target: "_blank", rel: "noopener" } : { type: "button", onclick: attrs.onclick }),
    el("span", { class: "pc-ava" }, ava, online ? el("span", { class: "online" }) : null),
    el("span", { class: "pc-txt" }, el("b", {}, title), el("small", {}, sub)),
    badge ? el("span", { class: "pc-badge" }, badge) : null);
  }
  const phoneIco = () => {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("class", "ico");
    svg.innerHTML = '<rect x="7" y="2.5" width="10" height="19" rx="2.5" fill="none" stroke="currentColor" stroke-width="2"/><path d="M11 18.5h2" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>';
    return svg;
  };
  const PLACES = [["home", tx("🏠 Дом")], ["work", tx("🏢 Работа")], ["", tx("💻 Другие компьютеры")]];
  function renderChats() {
    if (!state || !state.linked) return;
    const pcs = PDPcChat.devices();
    const rooms = PDPeople.rooms();
    const items = [
      el("div", { class: "pc-sec" }, tx("Телефон")),
      row({ on: target === "phone", onclick: () => selectChat("phone") }, phoneIco(), tx("Мой телефон"),
        state.phone_online ? tx("в сети") : tx("не в сети"), state.phone_online),
    ];
    if (!pcs.length) {
      items.push(el("div", { class: "pc-sec" }, tx("💻 Мои компьютеры")),
        el("p", { class: "pc-hint" }, tx("Открой PhoneDrop на другом компьютере и подключи тем же телефоном — сможешь кидать файлы до 10 ГБ.")));
    }
    const groups = PLACES.filter(([key]) => pcs.some((d) => (d.place || "") === key));
    for (const [key, title] of groups) {
      items.push(el("div", { class: "pc-sec" }, groups.length === 1 && !key ? tx("💻 Мои компьютеры") : title));
      for (const d of pcs.filter((x) => (x.place || "") === key)) {
        items.push(row({ on: target === d.id, onclick: () => selectChat(d.id) }, monitorIco(), d.label,
          d.online ? tx("в сети") : tx("не в сети"), d.online, PDPcChat.unread(d.id) ? "•" : ""));
      }
    }
    items.push(el("div", { class: "pc-sec" }, tx("👥 Люди")));
    if (!rooms.length) items.push(el("p", { class: "pc-hint" }, tx("Переписка и файлы с кем угодно — по коду, без регистрации.")));
    for (const r of rooms) {
      items.push(row({ href: PDPeople.url(r.id) }, (r.title.trim()[0] || "?").toUpperCase(), r.title,
        PDPeople.preview(r), r.online, r.unread ? String(r.unread) : ""));
    }
    $("pcList").replaceChildren(...items);
  }
  PDPcChat.onChange(() => {
    if (target !== "phone" && !PDPcChat.devices().some((d) => d.id === target)) selectChat("phone");
    else renderChats();
  });
  PDPeople.onChange(renderChats);
  PDPcChat.onIncoming((t) => toast(tx("📦 Пришёл файл «{0}» с «{1}»", t.name, t.from_label)));
  $("pcNewPerson").addEventListener("click", () => PDPeople.askNewChat());
  // Статусы «в сети» у других компьютеров и людей обновляем раз в 30 секунд.
  setInterval(() => {
    if (state && state.linked && !document.hidden) { PDPcChat.refresh(); PDPeople.refresh(); }
  }, 30000);

  function showToolsHome() {
    $("toolView").hidden = true;
    $("toolsHome").hidden = false;
    $("toolBack").hidden = true;
    $("toolIcon").textContent = "🛠";
    $("toolTitle").textContent = tx("Инструменты");
    $("toolSub").textContent = tx("Сканер и конвертеры. Готовый файл можно скачать или отправить на телефон");
    PDTools.renderHome($("toolsHome"), openTool);
  }
  // Другие модули (например, «✍️ Заполнить» у готового скана) открывают инструмент через PDNav.
  window.PDNav = { openTool: (id) => openTool(id) };
  function openTool(id) {
    if (!PDTools.open(id)) return;
    $("toolsHome").hidden = true;
    $("toolView").hidden = false;
    $("toolBack").hidden = false;
  }
  $("tabChat").addEventListener("click", () => showSection("chat"));
  $("tabTools").addEventListener("click", () => showSection("tools"));
  $("toolBack").addEventListener("click", showToolsHome);

  // ---------- «Переподключить телефон» (телефон переустановили или сменили)
  let relinkTimer = null;
  function closeRelink() {
    clearInterval(relinkTimer);
    $("relinkModal").hidden = true;
    $("relinkQr").replaceChildren();
  }
  $("relinkBtn").addEventListener("click", async () => {
    let pair;
    try {
      ({ pair } = await api(ROLE, "/api/pc/relink", { method: "POST" }));
    } catch (e) {
      return toast(e.message, true);
    }
    // SVG-код QR сгенерирован нашим же сервером из нашей ссылки — пользовательских данных в нём нет.
    $("relinkQr").innerHTML = pair.qr_svg;
    $("relinkModal").hidden = false;
    const until = Date.now() + pair.expires_in * 1000;
    const tick = () => {
      const left = Math.max(0, Math.round((until - Date.now()) / 1000));
      $("relinkExpires").textContent = left
        ? tx("Код действует ещё {0}:{1}", Math.floor(left / 60), String(left % 60).padStart(2, "0"))
        : tx("Код истёк — закрой и нажми кнопку ещё раз");
      if (!left) clearInterval(relinkTimer);
    };
    clearInterval(relinkTimer);
    tick();
    relinkTimer = setInterval(tick, 1000);
  });
  $("relinkClose").addEventListener("click", closeRelink);
  $("relinkModal").addEventListener("click", (e) => { if (e.target === $("relinkModal")) closeRelink(); });

  $("logoutBtn").addEventListener("click", async () => {
    if (!confirm(tx("Отключить этот компьютер? Переписка с телефоном и файлы удалятся с сервера."))) return;
    chat.stop();
    try { await api(ROLE, "/api/pc/logout", { method: "POST" }); } catch { /* уже отключён */ }
    toast(tx("Компьютер отключён, всё удалено"));
    start();
  });

  // После входа через Google сервер возвращает сюда с ?login=ok или ?login_error=…
  const q = new URLSearchParams(location.search);
  if (q.get("login_error")) toast(q.get("login_error"), true);
  else if (q.get("login") === "ok") toast(tx("Вход выполнен — компьютер подключён ✅"));
  if (q.has("login") || q.has("login_error")) history.replaceState(null, "", "/");

  start();
})();

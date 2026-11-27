// PhoneDrop — «Заполнить и подписать» (v2.6): редактор поверх страниц PDF.
//
// Как это работает (для чайника):
// - Сервер присылает крупные картинки страниц и список настоящих полей формы (если они есть в PDF).
// - Поля формы показываются прямо на странице: печатаешь в них, отмечаешь галочки.
// - Свои надписи: выбираешь «Текст», «✓», «✗», «Дата» или «Подпись» и нажимаешь на место на странице.
//   Надпись можно перетащить пальцем, увеличить/уменьшить, исправить или удалить.
// - На сервер уходят только координаты (доли страницы 0…1) и текст; сервер «впечатывает» их в PDF.
"use strict";

window.PDFill = (() => {
  const { el, toast } = PD;
  const LINE = 1.17;        // высота строки как у шрифта на сервере (DejaVu Sans)
  const TEXT_H = 0.022;     // размер текста по умолчанию — доля ширины страницы (~13 пт на A4)
  const MARK_H = 0.03;
  const SIGN_W = 0.3;

  const today = () => new Date().toLocaleDateString(PDI18N.locale, { day: "2-digit", month: "2-digit", year: "numeric" });

  function askText(initial) {
    return new Promise((resolve) => {
      const area = el("textarea", { class: "opt-input fl-textarea", rows: "3", dir: "auto",
        placeholder: tx("Что написать?") });
      area.value = initial || "";
      const done = (v) => { node.remove(); resolve(v); };
      const node = el("div", { class: "sg-ov fl-ask", role: "dialog" },
        el("div", { class: "sg-box" },
          el("h3", { class: "sg-title" }, tx("Текст")), area,
          el("div", { class: "sg-actions" },
            el("button", { class: "btn", type: "button", onclick: () => done(null) }, tx("Отмена")),
            el("button", { class: "btn primary", type: "button", onclick: () => done(area.value.trim() ? area.value : null) },
              tx("Готово")))));
      document.body.append(node);
      setTimeout(() => area.focus(), 50);
    });
  }

  /**
   * Открыть редактор.
   * pages — [{i, url}], fields — список полей формы (с сервера), state — {items, fields} прошлых правок.
   * Возвращает Promise: новое состояние {items, fields} или null (отмена).
   */
  function edit(pages, fields, state, startPage = 0) {
    return new Promise((resolve) => {
      let items = (state && state.items ? state.items : []).map((it) => ({ ...it }));
      const values = { ...(state && state.fields ? state.fields : {}) };
      for (const f of fields) {
        if (!(f.name in values)) {
          if (f.type === "check") values[f.name] = !!f.value;
          else if (f.type === "radio") { if (f.value) values[f.name] = f.on; }
          else if (f.value) values[f.name] = f.value;
        }
      }
      let mode = null;          // какой инструмент выбран: text, check, cross, date, sign
      let selected = null;      // выбранная надпись

      const hint = el("div", { class: "fl-hint" });
      const toolBtn = (id, label) => el("button", { type: "button", class: "fl-tool", "data-tool": id,
        onclick: () => setMode(mode === id ? null : id) }, label);
      const tools = el("div", { class: "fl-tools" },
        toolBtn("text", tx("Aa Текст")), toolBtn("check", "✓"), toolBtn("cross", "✗"),
        toolBtn("date", tx("📅 Дата")), toolBtn("sign", tx("✍️ Подпись")));
      const body = el("div", { class: "fl-body" });
      const finish = (value) => { node.remove(); document.removeEventListener("keydown", onKey); resolve(value); };
      const node = el("div", { class: "fl-ov", role: "dialog", "aria-label": tx("Заполнить и подписать") },
        el("div", { class: "fl-head" },
          el("button", { type: "button", class: "btn", onclick: () => finish(null) }, tx("Отмена")),
          el("b", {}, tx("Заполнить и подписать")),
          el("button", { type: "button", class: "btn primary", onclick: () => finish({ items, fields: values }) }, tx("Готово"))),
        body, el("div", { class: "fl-foot" }, hint, tools));
      const onKey = (e) => {
        if (e.key === "Escape") { if (selected) select(null); else if (mode) setMode(null); }
        if ((e.key === "Delete" || e.key === "Backspace") && selected && document.activeElement === document.body) remove(selected);
      };
      document.addEventListener("keydown", onKey);

      function setMode(m) {
        mode = m;
        for (const b of tools.children) b.classList.toggle("on", b.dataset.tool === m);
        hint.textContent = m ? tx("Нажми на место на странице") : tx("Выбери, что добавить, или заполни поля на странице");
        body.classList.toggle("placing", !!m);
      }

      // ---------- страницы
      const layers = [];
      for (const pg of pages) {
        const img = el("img", { src: pg.url, alt: tx("Страница {0}", pg.i + 1), draggable: "false" });
        const layer = el("div", { class: "fl-layer" });
        const wrap = el("div", { class: "fl-page", "data-page": String(pg.i) }, img, layer);
        layers[pg.i] = layer;
        wrap.addEventListener("click", (e) => {
          if (e.target.closest(".fl-item, .fl-field, .fl-menu")) return;
          if (!mode) { select(null); return; }
          const r = wrap.getBoundingClientRect();
          placeAt(pg.i, (e.clientX - r.left) / r.width, (e.clientY - r.top) / r.height);
        });
        body.append(el("div", { class: "fl-num" }, tx("Страница {0}", pg.i + 1)), wrap);
      }

      // ---------- поля формы
      function drawFields() {
        for (const f of fields) {
          const layer = layers[f.page];
          if (!layer) continue;
          // размер шрифта как в готовом PDF: ~62% высоты поля, но не больше 11 пт (1,85% ширины A4)
          const pos = `left:${f.x * 100}%;top:${f.y * 100}%;width:${f.w * 100}%;height:${f.h * 100}%;` +
            `font-size:min(${(f.h * 62).toFixed(3)}cqh,1.85cqw)`;
          let ctrl;
          if (f.type === "check" || f.type === "radio") {
            const on = f.type === "check" ? !!values[f.name] : values[f.name] === f.on;
            ctrl = el("button", { type: "button", class: "fl-field fl-box" + (on ? " on" : ""), style: pos,
              "aria-pressed": on ? "true" : "false", title: f.name,
              onclick: () => {
                if (f.type === "check") values[f.name] = !values[f.name];
                else values[f.name] = values[f.name] === f.on ? null : f.on;
                if (values[f.name] === null) delete values[f.name];
                drawAll();
              } }, on ? (f.type === "check" ? "✓" : "●") : "");
          } else if (f.type === "choice" && f.options && f.options.length) {
            ctrl = el("select", { class: "fl-field", style: pos, title: f.name },
              el("option", { value: "" }, ""), ...f.options.map((o) => el("option", { value: o }, o)));
            ctrl.value = values[f.name] || "";
            ctrl.addEventListener("change", () => { values[f.name] = ctrl.value; });
          } else {
            ctrl = el(f.multiline ? "textarea" : "input", { class: "fl-field", style: pos, dir: "auto", title: f.name,
              "aria-label": f.name });
            ctrl.value = values[f.name] || "";
            ctrl.addEventListener("input", () => { values[f.name] = ctrl.value; });
          }
          layer.append(ctrl);
        }
      }

      // ---------- свои надписи
      function itemNode(it) {
        const style = `left:${it.x * 100}%;top:${it.y * 100}%;`;
        let n;
        if (it.kind === "sign") {
          n = el("img", { class: "fl-item fl-sign", src: PDSign.image(), alt: tx("Подпись"), draggable: "false",
            style: style + `width:${it.w * 100}%` });
        } else {
          const text = it.kind === "check" ? "✓" : it.kind === "cross" ? "✗" : it.text;
          n = el("div", { class: "fl-item", dir: "auto",
            // cqw — проценты от ширины страницы: размер текста как в готовом PDF при любом экране
            style: style + `font-size:${it.h * 100}cqw;line-height:${LINE}` }, text);
        }
        if (it === selected) n.classList.add("sel");
        drag(n, it);
        return n;
      }

      function drag(n, it) {
        let start = null;
        n.addEventListener("pointerdown", (e) => {
          e.preventDefault();
          e.stopPropagation();
          n.setPointerCapture(e.pointerId);
          const r = layers[it.page].getBoundingClientRect();
          start = { x: e.clientX, y: e.clientY, ix: it.x, iy: it.y, w: r.width, h: r.height, moved: false };
        });
        n.addEventListener("pointermove", (e) => {
          if (!start) return;
          const dx = e.clientX - start.x, dy = e.clientY - start.y;
          if (!start.moved && Math.hypot(dx, dy) < 4) return;
          start.moved = true;
          it.x = Math.min(0.98, Math.max(0, start.ix + dx / start.w));
          it.y = Math.min(0.98, Math.max(0, start.iy + dy / start.h));
          n.style.left = it.x * 100 + "%";
          n.style.top = it.y * 100 + "%";
        });
        const up = () => {
          if (!start) return;
          const moved = start.moved;
          start = null;
          if (!moved) select(it); else drawAll();
        };
        n.addEventListener("pointerup", up);
        n.addEventListener("pointercancel", up);
        n.addEventListener("click", (e) => e.stopPropagation());
      }

      function menu(it) {
        const bigger = () => resize(it, 1.15), smaller = () => resize(it, 1 / 1.15);
        const btn = (label, fn, aria) => el("button", { type: "button", "aria-label": aria || label,
          onclick: (e) => { e.stopPropagation(); fn(); } }, label);
        const m = el("div", { class: "fl-menu", style: `left:${it.x * 100}%;top:${it.y * 100}%` },
          btn("A−", smaller, tx("Меньше")), btn("A+", bigger, tx("Больше")),
          it.kind === "text" ? btn("✏️", () => editText(it), tx("Исправить")) : null,
          btn("🗑", () => remove(it), tx("Удалить")));
        return m;
      }

      function resize(it, k) {
        if (it.kind === "sign") it.w = Math.min(1, Math.max(0.05, it.w * k));
        else it.h = Math.min(0.3, Math.max(0.006, it.h * k));
        drawAll();
      }

      async function editText(it) {
        const text = await askText(it.text);
        if (text) { it.text = text; drawAll(); }
      }

      function remove(it) {
        items = items.filter((x) => x !== it);
        selected = null;
        drawAll();
      }

      function select(it) {
        selected = it;
        drawAll();
      }

      async function placeAt(page, x, y) {
        const kind = mode;
        let it = null;
        if (kind === "text") {
          const text = await askText("");
          if (!text) return;
          it = { page, kind: "text", x, y: Math.max(0, y - TEXT_H * 0.7), h: TEXT_H, text };
        } else if (kind === "date") {
          it = { page, kind: "text", x, y: Math.max(0, y - TEXT_H * 0.7), h: TEXT_H, text: today() };
        } else if (kind === "check" || kind === "cross") {
          it = { page, kind, x: Math.max(0, x - MARK_H * 0.3), y: Math.max(0, y - MARK_H * 0.8), h: MARK_H };
        } else if (kind === "sign") {
          if (!PDSign.image() && !(await PDSign.draw())) return;
          it = { page, kind: "sign", x: Math.max(0, x - SIGN_W / 2), y: Math.max(0, y - 0.03), w: SIGN_W };
        }
        if (!it) return;
        items.push(it);
        setMode(null);
        select(it);
      }

      function drawAll() {
        for (const layer of layers) if (layer) layer.replaceChildren();
        drawFields();
        for (const it of items) {
          if (!layers[it.page]) continue;
          layers[it.page].append(itemNode(it));
          if (it === selected) layers[it.page].append(menu(it));
        }
      }

      document.body.append(node);
      setMode(null);
      drawAll();
      const first = body.querySelector(`.fl-page[data-page="${startPage}"]`);
      if (first && startPage) setTimeout(() => first.scrollIntoView({ block: "start" }), 50);
    });
  }

  // Сколько всего добавлено — для подписи под страницами.
  function summary(state) {
    if (!state) return "";
    const texts = state.items.filter((i) => i.kind === "text").length;
    const marks = state.items.filter((i) => i.kind === "check" || i.kind === "cross").length;
    const signs = state.items.filter((i) => i.kind === "sign").length;
    const fields = Object.values(state.fields || {}).filter((v) => v !== "" && v !== false && v != null).length;
    const parts = [];
    if (texts) parts.push(tx("надписей: {0}", texts));
    if (marks) parts.push(tx("отметок: {0}", marks));
    if (signs) parts.push(tx("подписей: {0}", signs));
    if (fields) parts.push(tx("полей: {0}", fields));
    return parts.join(" · ");
  }

  return { edit, summary };
})();

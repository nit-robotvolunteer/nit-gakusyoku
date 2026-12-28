"use strict";

const DAY_KEYS = ["月", "火", "水", "木", "金", "土"];
// URL の # 以降に使う英字（#wed = 今週水曜、#next-wed = 来週水曜）
const DAY_SLUGS = { 月: "mon", 火: "tue", 水: "wed", 木: "thu", 金: "fri", 土: "sat" };
const NEXT_PREFIX = "next-";
const ALLERGENS = ["卵", "乳", "小麦", "えび", "かに", "そば", "落花生"];
const STORE_KEY = "kondate.avoid";

const state = {
  data: null,
  closures: [], // closures.json（年末年始などの休業期間）
  day: null,
  week: "this", // "this"（今週）か "next"（来週）
  avoid: new Set(loadAvoid()),
};

function loadAvoid() {
  try {
    return JSON.parse(localStorage.getItem(STORE_KEY) || "[]");
  } catch {
    return [];
  }
}
function saveAvoid() {
  try {
    localStorage.setItem(STORE_KEY, JSON.stringify([...state.avoid]));
  } catch {
    /* 保存できない環境では何もしない */
  }
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

function todayKey() {
  const idx = new Date().getDay(); // 0=日
  return idx === 0 ? null : DAY_KEYS[idx - 1];
}

function hasNextWeek() {
  return state.data.cafeterias.some((c) => c.next_week && c.next_week.days.length);
}

// 選択中の週のデータ（今週は食堂データそのもの、来週は next_week）
function weekOf(caf) {
  return state.week === "next" ? caf.next_week : caf;
}

// 曜日タブの日付は献立表ではなく今日の日付から決める
// （献立表が先週分のままでも、タブの日付と「今日」がずれないように）
function dayDate(key, week = state.week) {
  const now = new Date();
  const mon = new Date(now.getFullYear(), now.getMonth(), now.getDate() - ((now.getDay() + 6) % 7));
  return new Date(mon.getFullYear(), mon.getMonth(), mon.getDate() + DAY_KEYS.indexOf(key) + (week === "next" ? 7 : 0));
}
function dateFor(key) {
  const d = dayDate(key);
  return `${d.getMonth() + 1}/${d.getDate()}`;
}
function isoOf(d) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}
function mdOf(iso) {
  const [, m, d] = iso.split("-").map(Number);
  return `${m}/${d}`;
}

/* ---------- 休業期間（closures.json） ---------- */
function closureOn(iso, cafId) {
  return state.closures.find((c) => c.from <= iso && iso <= c.to && (!c.cafeterias.length || c.cafeterias.includes(cafId))) || null;
}
function normClosures(raw) {
  const list = Array.isArray(raw) ? raw : (raw && raw.closures) || [];
  const iso = /^\d{4}-\d{2}-\d{2}$/;
  return list
    .filter((c) => c && iso.test(c.from) && iso.test(c.to))
    .map((c) => ({ from: c.from, to: c.to, name: c.name || "休業", cafeterias: c.cafeterias || [] }));
}

/* ---------- 曜日タブ ---------- */
function renderDayTabs() {
  const wrap = document.getElementById("day-tabs");
  wrap.replaceChildren();
  const tk = state.week === "this" ? todayKey() : null;
  DAY_KEYS.forEach((key) => {
    const selected = key === state.day;
    const date = dateFor(key);
    const btn = el(
      "button",
      {
        type: "button",
        role: "tab",
        class: "day-tab" + (key === tk ? " is-today" : ""),
        "aria-selected": selected ? "true" : "false",
        tabindex: selected ? "0" : "-1",
        "data-key": key,
        onclick: () => selectDay(key, true),
        onkeydown: onTabKey,
      },
      el("span", { class: "day-tab-key", text: key }),
      el("span", { class: "day-tab-date", text: date ? date.split("/")[1] : "" }),
      key === tk ? el("span", { class: "day-tab-today", text: "今日" }) : null
    );
    btn.setAttribute("aria-label", `${date || ""}（${key}）${key === tk ? " 今日" : ""}`);
    wrap.append(btn);
  });
}

function onTabKey(e) {
  const i = DAY_KEYS.indexOf(state.day);
  let next = null;
  if (e.key === "ArrowRight") next = DAY_KEYS[(i + 1) % DAY_KEYS.length];
  if (e.key === "ArrowLeft") next = DAY_KEYS[(i - 1 + DAY_KEYS.length) % DAY_KEYS.length];
  if (e.key === "Home") next = DAY_KEYS[0];
  if (e.key === "End") next = DAY_KEYS[DAY_KEYS.length - 1];
  if (!next) return;
  e.preventDefault();
  selectDay(next, true);
  document.querySelector(`.day-tab[data-key="${next}"]`)?.focus();
}

function hashFor(week, key) {
  return `#${week === "next" ? NEXT_PREFIX : ""}${DAY_SLUGS[key]}`;
}

// "#next-wed" / "#wed"（旧形式の "#来週水" / "#水" も読む）→ { week, day }
function parseHash(raw) {
  let h = decodeURIComponent(raw.replace(/^#/, "")).toLowerCase();
  let week = "this";
  if (h.startsWith(NEXT_PREFIX)) {
    week = "next";
    h = h.slice(NEXT_PREFIX.length);
  } else if (h.startsWith("来週")) {
    week = "next";
    h = h.slice(2);
  }
  const day = DAY_KEYS.find((k) => DAY_SLUGS[k] === h || k === h) || null;
  return { week, day };
}

function prefersReducedMotion() {
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

// 週の切り替えで「変わる中身」だけを動かす。
// 曜日タブの枠や食堂の見出しは動かさない。ただしスマホなど縦並びの画面で
// 上の食堂のメニュー数が変わって位置がずれる要素は、元の位置から滑らかに移動させる（FLIP）。
const SLIDE = { duration: 240, easing: "cubic-bezier(0.2, 0.7, 0.2, 1)" };
const MOVE = { duration: 320, easing: "cubic-bezier(0.3, 0.7, 0.2, 1)" };

function blockTops() {
  const tops = new Map();
  document.querySelectorAll(".caf, .foot").forEach((n) => tops.set(n.dataset.caf || "foot", n.getBoundingClientRect().top));
  return tops;
}

function animateWeekChange(dir, beforeTops) {
  if (prefersReducedMotion() || !Element.prototype.animate) return;
  const slideIn = (node, dist) =>
    node.animate(
      [
        { opacity: 0, transform: `translateX(${dir * dist}px)` },
        { opacity: 1, transform: "none" },
      ],
      SLIDE
    );

  // 曜日タブ: 枠はそのまま、曜日・日付だけ入れ替える。「今日」タグはふわっと付け外し
  document.querySelectorAll(".day-tab-key, .day-tab-date").forEach((n) => slideIn(n, 10));
  document.querySelectorAll(".day-tab-today").forEach((n) => n.animate([{ opacity: 0 }, { opacity: 1 }], SLIDE));

  // 食堂: 見出しの下の中身だけ入れ替え、ブロック自体は位置が変わったときだけ縦に滑らせる
  document.querySelectorAll(".caf, .foot").forEach((block) => {
    const before = beforeTops.get(block.dataset.caf || "foot");
    const dy = before === undefined ? 0 : before - block.getBoundingClientRect().top;
    if (Math.abs(dy) > 1) block.animate([{ transform: `translateY(${dy}px)` }, { transform: "none" }], MOVE);
    if (block.classList.contains("caf")) {
      [...block.children].filter((c) => !c.classList.contains("caf-head")).forEach((c) => slideIn(c, 28));
    }
  });
}

function selectDay(key, push) {
  state.day = key;
  if (push) {
    history.replaceState(null, "", hashFor(state.week, key));
  }
  renderWeekSwitch();
  renderDayTabs();
  renderCafeterias();
}

function changeWeek(week, day) {
  if (state.week === week) return;
  const beforeTops = blockTops();
  state.week = week;
  selectDay(day, true);
  animateWeekChange(week === "next" ? 1 : -1, beforeTops);
}

/* ---------- 今週／来週 ---------- */
function renderWeekSwitch() {
  const wrap = document.getElementById("week-switch");
  if (!hasNextWeek()) {
    wrap.hidden = true;
    return;
  }
  if (!wrap.childElementCount) {
    wrap.append(
      el("span", { class: "week-indicator", "aria-hidden": "true" }),
      ...[
        ["this", "今週"],
        ["next", "来週"],
      ].map(([w, label]) =>
        el("button", {
          type: "button",
          class: "week-btn",
          "data-week": w,
          text: label,
          // 来週に切り替えたら月曜から、今週に戻したら今日から
          onclick: () => changeWeek(w, w === "next" ? "月" : todayKey() || "月"),
        })
      )
    );
  }
  wrap.hidden = false;
  wrap.dataset.week = state.week;
  wrap.querySelectorAll(".week-btn").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.week === state.week)));
}

/* ---------- 食券カード ---------- */
// 縦書きの半券では半角英数字が横倒しになるので全角にする（「週替わりパスタA」→「週替わりパスタＡ」）
function toFullWidth(text) {
  return text.replace(/[A-Za-z0-9]/g, (c) => String.fromCharCode(c.charCodeAt(0) + 0xfee0));
}

function ticket(sec, cafId) {
  const hits = sec.allergens.filter((a) => state.avoid.has(a));
  const off = Boolean(sec.status);
  const changed = sec.changed;
  const allergensUnknown = Boolean(changed && changed.allergens_unknown);
  const cls = ["ticket", off ? "is-off" : "", hits.length ? "is-avoided" : "", changed ? "is-changed" : ""].join(" ").trim();

  const stub = el("div", { class: "ticket-stub", "aria-hidden": "true" }, el("span", { text: toFullWidth(sec.category) }));

  const body = el("div", { class: "ticket-body" });
  body.append(el("p", { class: "ticket-cat", text: sec.category }));

  // 当日変更: 印と、変更前のメニュー（取り消し線）
  if (changed) {
    const orig = changed.original || {};
    // 料理の区切りが分かるよう「／」でつなぐ（長いと折り返して1品に見えるため）
    const before = (orig.items || []).join(" ／ ") || orig.status || "記載なし";
    body.append(
      el("p", { class: "ticket-changed" }, el("span", { class: "ticket-changed-badge", text: "当日変更" })),
      el("p", { class: "ticket-was" }, el("span", { class: "ticket-was-label", text: "変更前" }), el("s", { text: before }))
    );
  }

  if (off) {
    body.append(el("p", { class: "ticket-off", text: sec.status }));
    if (changed && changed.note) body.append(el("p", { class: "ticket-note", text: changed.note }));
  } else {
    const [main, ...sides] = sec.items;
    body.append(el("p", { class: "ticket-main", text: main }));
    if (sides.length) {
      body.append(el("ul", { class: "ticket-sides" }, sides.map((s) => el("li", { text: s }))));
    }
    sec.notes.forEach((n) => body.append(el("p", { class: "ticket-note", text: n })));
    if (changed && changed.note) body.append(el("p", { class: "ticket-note", text: changed.note }));

    const meta = el("div", { class: "ticket-meta" });
    if (sec.kcal) meta.append(el("span", { class: "kcal" }, el("b", { text: sec.kcal.toLocaleString("ja-JP") }), " kcal"));
    if (allergensUnknown) {
      // 献立表に残っているアレルゲン・カロリーは変更前のメニューのものなので出さない
      meta.append(el("span", { class: "allergen-unknown", text: "アレルゲン・カロリー未確認" }));
    } else if (sec.allergens.length) {
      meta.append(
        el(
          "span",
          { class: "allergens", "aria-label": `アレルゲン: ${sec.allergens.join("、")}` },
          sec.allergens.map((a) => el("span", { class: "allergen" + (state.avoid.has(a) ? " is-hit" : ""), text: a }))
        )
      );
    }
    if (meta.childNodes.length) body.append(meta);
    if (hits.length) body.append(el("p", { class: "ticket-warn", text: `${hits.join("・")}を含みます` }));
    if (allergensUnknown && state.avoid.size) {
      body.append(el("p", { class: "ticket-warn", text: "アレルゲンを確認できていません。食堂でご確認ください" }));
    }
  }

  return el("article", { class: cls, "data-caf": cafId }, stub, body);
}

function cafeteriaBlock(caf) {
  const w = weekOf(caf) || { days: [], weekly: [] };
  const day = (w.days || []).find((d) => d.key === state.day);
  const secs = [...(day ? day.sections : []), ...(w.weekly || [])].filter(
    (s) => s.items.length || s.status || s.notes.length || s.changed
  );
  // 当日変更のある欄は、休売になった場合も見落とさないよう食券として表示する
  const serving = secs.filter((s) => s.items.length || s.changed);
  const off = secs.filter((s) => !s.items.length && !s.changed);

  const head = el(
    "header",
    { class: "caf-head" },
    el("h2", { class: "caf-name", text: caf.name }),
    el("a", {
      class: "caf-source",
      href: caf.image_url,
      target: "_blank",
      rel: "noopener",
      // 公開中の献立表がすでに来週分なら、リンク名もそれに合わせる
      text: caf.next_week && caf.next_week.image_hash && caf.next_week.image_hash !== caf.image_hash ? "来週の献立" : "今週の献立",
    })
  );

  const block = el("section", { class: "caf", "data-caf": caf.id, "aria-label": caf.name }, head);

  const closure = closureOn(isoOf(dayDate(state.day)), caf.id);
  if (closure) {
    const box = el("div", { class: "caf-empty" }, el("p", { text: `${closure.name}です（${mdOf(closure.from)}〜${mdOf(closure.to)}）。` }));
    if (state.week === "this" && caf.next_week && caf.next_week.days.length) {
      box.append(
        el("button", {
          type: "button",
          class: "caf-empty-action",
          text: "来週の献立を見る",
          onclick: () => {
            changeWeek("next", "月");
            window.scrollTo({ top: 0, behavior: prefersReducedMotion() ? "auto" : "smooth" });
          },
        })
      );
    }
    block.append(box);
    return block;
  }

  if ((caf.closed_days || []).includes(state.day)) {
    block.append(el("p", { class: "caf-empty", text: `${state.day}曜日は休業日です。` }));
    return block;
  }
  // 献立表の欄に「休業日」と書かれた日は、週替わりパスタなども出さずに休業日とだけ表示する
  // （以前の読み取りで「休業日」が料理名として保存されている場合も同じ扱い）
  const closedMark = (s) => ["休業日", "休業"].includes(s.status) || (s.items.length === 1 && ["休業日", "休業"].includes(s.items[0]));
  if (day && caf.week_status !== "stale" && day.sections.some(closedMark)) {
    block.append(el("p", { class: "caf-empty", text: "この日は休業日です。" }));
    return block;
  }

  if (!w.days.length) {
    const text =
      state.week === "next"
        ? "来週の献立表はまだ掲載されていません。"
        : caf.week_status === "missing"
          ? "公開中の献立表がすでに来週分のため、今週の献立は表示できません。"
          : caf.week_status === "outdated"
            ? "献立表がまだ今週分に更新されていません。"
          : caf.week_status === "pending"
            ? "今週の献立はまだ取得できていません。毎朝8時ごろに更新されます。"
            : "今週の献立を取得できませんでした。";
    const box = el("div", { class: "caf-empty" }, el("p", { text }));
    if (state.week === "this" && caf.week_status === "missing" && caf.next_week) {
      box.append(
        el("button", {
          type: "button",
          class: "caf-empty-action",
          text: "来週の献立を見る",
          onclick: () => {
            changeWeek("next", "月");
            window.scrollTo({ top: 0, behavior: prefersReducedMotion() ? "auto" : "smooth" });
          },
        })
      );
    }
    block.append(box);
    return block;
  }

  if (w.method && w.method !== "gemini") {
    block.append(
      el(
        "p",
        { class: "caf-caution" },
        "簡易読み取りのため、料理名に誤字があるかもしれません。",
        el("a", { href: caf.image_url, target: "_blank", rel: "noopener", text: "献立表で確認する" })
      )
    );
  }
  if (state.week === "this" && caf.week_status === "stale") {
    // タブの日付は今週なので、先週の献立であることをどの曜日でもはっきり書く
    block.append(el("p", { class: "caf-caution", text: "献立表が先週分のままです。先週の献立を表示しています。" }));
  }

  if (!serving.length && !off.length) {
    block.append(
      el(
        "p",
        { class: "caf-empty" },
        state.day === "土" ? "この日の提供情報はありません。" : "この日のメニューを読み取れませんでした。",
        " ",
        el("a", { href: caf.image_url, target: "_blank", rel: "noopener", text: "献立表を開く" })
      )
    );
    return block;
  }

  const list = el("div", { class: "tickets" });
  serving.forEach((s) => list.append(ticket(s, caf.id)));
  block.append(list);

  if (off.length) {
    const byStatus = new Map();
    off.forEach((s) => {
      const k = s.status || "お知らせあり";
      byStatus.set(k, [...(byStatus.get(k) || []), s.category]);
    });
    const text = [...byStatus].map(([st, cats]) => `${cats.join("・")}は${st}`).join("、");
    block.append(el("p", { class: "caf-closed", text: `${text}です。` }));
  }
  return block;
}

function renderCafeterias() {
  const app = document.getElementById("app");
  app.replaceChildren(...state.data.cafeterias.map(cafeteriaBlock));
}

/* ---------- アレルゲン絞り込み ---------- */
function renderFilter() {
  const opts = document.getElementById("allergen-options");
  opts.replaceChildren(
    ...ALLERGENS.map((a) => {
      const id = `avoid-${a}`;
      return el(
        "label",
        { class: "chip", for: id },
        el("input", {
          type: "checkbox",
          id,
          checked: state.avoid.has(a),
          onchange: (e) => {
            e.target.checked ? state.avoid.add(a) : state.avoid.delete(a);
            saveAvoid();
            updateFilterCount();
            renderCafeterias();
          },
        }),
        el("span", { text: a })
      );
    })
  );
  updateFilterCount();
  if (state.avoid.size) document.getElementById("allergen-filter").open = true;
}
function updateFilterCount() {
  document.getElementById("filter-count").textContent = state.avoid.size ? `（${state.avoid.size}件）` : "";
}

/* ---------- 起動 ---------- */
function showNotice(text) {
  const n = document.getElementById("notice");
  n.textContent = text;
  n.hidden = false;
}

function normalize(data) {
  // 旧形式(menu_parsed)のデータが来た場合も落ちないようにする
  const normWeek = (w) => ({
    ...w,
    days: (w.days || []).map((d) => ({ ...d, sections: (d.sections || []).map(normSec) })),
    weekly: (w.weekly || []).map(normSec),
  });
  const thisMon = mondayISO(new Date());
  const ranThisWeek = (data.updated_at || "").slice(0, 10) >= thisMon;
  data.cafeterias = (data.cafeterias || []).map((c) => assignWeeks(normWeek(c), c.next_week ? normWeek(c.next_week) : null, thisMon, ranThisWeek));
  return data;
}

const WEEK_FIELDS = ["week_start", "image_hash", "method", "model", "parsed_at", "days", "weekly"];

// ブラウザの今日の日付を基準に「今週」「来週」を振り分け直す。
// （月曜の朝、その週の自動更新が走る前に開いても、先週分を今週として見せないため）
function assignWeeks(cur, next, thisMon, ranThisWeek) {
  const slots = [cur, next].filter((s) => s && s.days.length);
  if (!slots.some((s) => s.week_start)) return { ...cur, next_week: next }; // 古い形式のデータ
  const meta = { ...cur };
  WEEK_FIELDS.forEach((k) => delete meta[k]);
  const empty = { days: [], weekly: [] };
  const thisWeek = slots.find((s) => s.week_start === thisMon);
  const nextWeek = slots.find((s) => s.week_start && s.week_start > thisMon) || null;
  if (thisWeek) return { ...meta, ...thisWeek, week_status: "ok", next_week: nextWeek };
  const older = slots.find((s) => s.week_start && s.week_start < thisMon);
  if (nextWeek) return { ...meta, ...empty, week_status: "missing", next_week: nextWeek };
  // 先週分の表だけ「古いかもしれない」と断って見せる。2週間以上前の表は見せない
  if (older && ranThisWeek && older.week_start === shiftISO(thisMon, -7)) return { ...meta, ...older, week_status: "stale", next_week: null };
  if (older && ranThisWeek) return { ...meta, ...empty, week_status: "outdated", next_week: null };
  // 今週の自動更新がまだ（月曜の早朝など）
  return { ...meta, ...empty, week_status: "pending", next_week: null };
}

function shiftISO(iso, days) {
  const [y, m, d] = iso.split("-").map(Number);
  return isoOf(new Date(y, m - 1, d + days));
}

function mondayISO(d) {
  const m = new Date(d.getFullYear(), d.getMonth(), d.getDate() - ((d.getDay() + 6) % 7));
  const pad = (n) => String(n).padStart(2, "0");
  return `${m.getFullYear()}-${pad(m.getMonth() + 1)}-${pad(m.getDate())}`;
}

function normSec(s) {
  return {
    category: s.category || "メニュー",
    items: s.items || [],
    status: s.status || null,
    notes: s.notes || [],
    kcal: s.kcal || null,
    allergens: s.allergens || [],
    changed: s.changed || null, // 当日変更（overrides.json）
  };
}

async function init() {
  const updated = document.getElementById("updated-at");
  try {
    // 休業期間は、ファイルを保存した直後からサイトに反映されるよう menu.json とは別に読む
    const closuresReq = fetch(`./closures.json?t=${Date.now()}`)
      .then((r) => (r.ok ? r.json() : []))
      .catch(() => []);
    const res = await fetch(`./menu.json?t=${Date.now()}`);
    if (!res.ok) throw new Error(`menu.json を取得できませんでした（${res.status}）`);
    state.data = normalize(await res.json());
    state.closures = normClosures(await closuresReq);
    if (!state.data.cafeterias.some((c) => c.days.length || (c.next_week && c.next_week.days.length))) {
      throw new Error("メニューのデータがまだありません。次の自動更新をお待ちください。");
    }

    const [d, t] = (state.data.updated_at || "").split(" ");
    updated.textContent = d ? `${d.slice(5).replace("-", "/")} ${t || ""} 更新` : "";

    const fromHash = parseHash(location.hash);
    if (fromHash.week === "next" && hasNextWeek()) state.week = "next";
    const tk = todayKey();
    if (fromHash.day) {
      state.day = fromHash.day;
    } else if (tk) {
      state.day = tk;
    } else {
      // 日曜は来週分があれば来週月曜、なければ今週月曜から表示
      if (hasNextWeek()) state.week = "next";
      state.day = "月";
    }
    // 日曜の案内は、どの週・曜日を見ていても正しい文言にして、日曜のあいだは出したままにする
    const todayISO = isoOf(new Date());
    const closedToday = state.data.cafeterias.map((c) => closureOn(todayISO, c.id));
    if (closedToday.every(Boolean)) {
      const c = closedToday[0];
      const end = new Date(...c.to.split("-").map((n, i) => (i === 1 ? Number(n) - 1 : Number(n))));
      showNotice(`${mdOf(c.to)}（${"日月火水木金土"[end.getDay()]}）まで${c.name}です。`);
    } else if (!tk) {
      showNotice("日曜日は献立がありません。");
    }

    renderFilter();
    selectDay(state.day, false);
    // 旧形式（#来週水 など）で開かれたら英字のURLに置き換える
    if (location.hash && location.hash !== hashFor(state.week, state.day)) {
      history.replaceState(null, "", hashFor(state.week, state.day));
    }
    // アドレスバーで # 以降を書き換えたときも表示を合わせる
    window.addEventListener("hashchange", () => {
      const h = parseHash(location.hash);
      if (!h.day) return;
      const week = h.week === "next" && hasNextWeek() ? "next" : "this";
      if (week !== state.week) changeWeek(week, h.day);
      else selectDay(h.day, false);
    });
  } catch (err) {
    updated.textContent = "";
    document.getElementById("app").replaceChildren(
      el(
        "div",
        { class: "load-error" },
        el("p", { text: err.message }),
        el("a", { href: "https://nitsc.co.jp/cafeteria/", target: "_blank", rel: "noopener", text: "公式の献立表を開く" })
      )
    );
  }
}

document.addEventListener("DOMContentLoaded", init);

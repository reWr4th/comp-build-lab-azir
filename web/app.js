"use strict";

const CDN = "https://ddragon.leagueoflegends.com";
const STATES = ["even", "fed", "behind"];
const STATE_LABEL = { even: "Even", fed: "Fed", behind: "Behind" };
const LIVE_EVERY_MS = 5000;

const S = {
  meta: null,
  champByKey: {},
  me: { champ: null, role: null },
  enemies: [null, null, null, null, null],
  laner: -1,
  lanerManual: false,
  tower: [],          // [{champ, laner, state, locked, live}]
  bought: [],         // legendary item ids, in buy order
  bootsBought: null,
  live: false,
  liveTimer: null,
  rec: null,
  recSeq: 0,
  pickerTarget: null,
};

const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// ---------- images (with a letter fallback when Data Dragon can't be reached) ----------
function initials(name) {
  const words = String(name || "?").replace(/[^A-Za-z' ]/g, " ").split(/\s+/).filter(Boolean);
  if (words.length > 1) return (words[0][0] + words[1][0]).toUpperCase();
  return (words[0] || "?").slice(0, 2);
}
function img(src, name, cls = "") {
  return `<img class="${cls}" src="${esc(src)}" alt="${esc(name)}" data-fallback="${esc(initials(name))}" loading="lazy">`;
}
function mono(text, cls = "") { return `<span class="mono ${cls}" aria-hidden="true">${esc(text)}</span>`; }
document.addEventListener("error", (e) => {
  const t = e.target;
  if (t && t.tagName === "IMG" && t.dataset.fallback !== undefined) {
    const span = document.createElement("span");
    span.className = "mono " + t.className;
    span.textContent = t.dataset.fallback;
    span.title = t.alt;
    t.replaceWith(span);
  }
}, true);

const champ = (key) => S.champByKey[key];
const champName = (key) => (champ(key) ? champ(key).name : "Unknown");
function champImg(key, cls = "icon") {
  const c = champ(key);
  return c ? img(`${CDN}/cdn/${S.meta.version}/img/champion/${c.image}`, c.name, cls) : mono("?", cls);
}
function itemName(id) { const it = S.meta.items[id]; return it ? it.name : `Item ${id}`; }
function itemImg(id, cls = "") {
  if (!id) return mono("—", cls);
  return img(`${CDN}/cdn/${S.meta.version}/img/item/${id}.png`, itemName(id), cls);
}
function spellImg(key) {
  const sp = S.meta.spells[key];
  return sp ? img(`${CDN}/cdn/${S.meta.version}/img/spell/${sp.image}`, sp.name) : mono("?");
}
function runeImg(id) {
  const r = S.meta.runes[id] || S.meta.trees[id];
  return r ? img(`${CDN}/cdn/img/${r.icon}`, r.name) : mono("?");
}

// ---------- formatting ----------
function pct(x) {
  if (x === null || x === undefined) return "";
  const v = x * 100;
  const a = Math.abs(v).toFixed(1);
  if (a === "0.0") return `<span class="gain zero">±0.0%</span>`;
  return `<span class="gain ${v > 0 ? "pos" : "neg"}">${v > 0 ? "+" : "−"}${a}%</span>`;
}
function pctText(x) {
  const v = x * 100;
  const a = Math.abs(v).toFixed(1);
  return a === "0.0" ? "±0.0%" : `${v > 0 ? "+" : "−"}${a}%`;
}
function conf(o) {
  if (!o || o.n === undefined) return "";
  const n = Number(o.n).toLocaleString();
  return `<span class="conf ${o.confidence}" title="${n} games (${o.confidence} confidence)" aria-label="${n} games"></span>`;
}
function reasonsHtml(o) {
  if (!o.reasons || !o.reasons.length) return "";
  return o.reasons.map((r) => {
    const tag = r.state && r.state !== "even" ? ` (${r.state})` : r.laner ? " (laner)" : "";
    return `vs <b>${esc(r.name)}</b>${tag} ${esc(pctText(r.delta))}`;
  }).join(", ");
}
function joinNames(list) {
  if (list.length <= 1) return list.join("");
  return list.slice(0, -1).join(", ") + " and " + list[list.length - 1];
}
function roleLabel(id) { const r = (S.meta.roles || []).find((x) => x.id === id); return r ? r.label : id; }
function mainRole(key) {
  const cov = (S.meta.coverage || {})[key];
  if (!cov) return null;
  return Object.keys(cov).sort((a, b) => cov[b] - cov[a])[0] || null;
}
function fmtTime(sec) {
  const s = Math.max(0, Math.round(sec || 0));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

// ---------- api ----------
async function api(path, body) {
  const res = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok && data.ok !== false) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

// ---------- persistence (light convenience only) ----------
function save() {
  try {
    localStorage.setItem("cbl-setup", JSON.stringify({
      me: S.me, enemies: S.enemies, laner: S.laner, lanerManual: S.lanerManual,
    }));
  } catch (e) { /* storage unavailable */ }
}
function restore() {
  try {
    const d = JSON.parse(localStorage.getItem("cbl-setup") || "null");
    if (!d) return;
    const ok = (k) => k && S.champByKey[k];
    if (d.me && ok(d.me.champ)) S.me.champ = d.me.champ;
    if (d.me && d.me.role) S.me.role = d.me.role;
    if (Array.isArray(d.enemies)) S.enemies = [0, 1, 2, 3, 4].map((i) => (ok(d.enemies[i]) ? d.enemies[i] : null));
    S.laner = Number.isInteger(d.laner) ? d.laner : -1;
    S.lanerManual = !!d.lanerManual;
  } catch (e) { /* ignore */ }
}

// ---------- setup page ----------
function renderSetup() {
  const slot = $("#mySlot");
  const focus = S.meta.focus;
  if (focus) {
    S.me.champ = focus.key;
    slot.className = "champ-slot filled locked";
    slot.disabled = true;
    const cov = (S.meta.coverage || {})[focus.key] || {};
    const total = Object.values(cov).reduce((a, b) => a + b, 0);
    slot.innerHTML = `${champImg(focus.key)}<span><span class="label">${esc(focus.name)}</span>
      <span class="sub" style="display:block">This version is made for ${esc(focus.name)}${total ? `: ${total.toLocaleString()} games so far` : ""}</span></span>`;
  } else if (S.me.champ) {
    slot.className = "champ-slot filled";
    const cov = (S.meta.coverage || {})[S.me.champ] || {};
    const total = Object.values(cov).reduce((a, b) => a + b, 0);
    slot.innerHTML = `${champImg(S.me.champ)}<span><span class="label">${esc(champName(S.me.champ))}</span>
      <span class="sub" style="display:block">${total ? `${total.toLocaleString()} games in the data` : "No games in the data yet"}</span></span>`;
  } else {
    slot.className = "champ-slot empty";
    slot.innerHTML = `<span class="placeholder"></span><span class="label">Choose your champion</span>`;
  }

  const cov = S.me.champ ? (S.meta.coverage || {})[S.me.champ] || {} : {};
  $("#roles").innerHTML = (S.meta.roles || []).map((r) => {
    const n = cov[r.id] || 0;
    const ready = (S.meta.files || {})[`${S.me.champ}_${r.id}`];
    return `<button type="button" class="role" role="radio" data-role="${r.id}" aria-checked="${S.me.role === r.id}">
      ${esc(r.label)}<span class="n">${S.me.champ ? (ready ? n.toLocaleString() : n ? `${n} (few)` : "no data") : "&nbsp;"}</span></button>`;
  }).join("");

  $("#enemyList").innerHTML = S.enemies.map((key, i) => {
    const slotHtml = key
      ? `${champImg(key)}<span><span class="label">${esc(champName(key))}</span>
         <span class="sub" style="display:block">${mainRole(key) ? `Usually ${esc(roleLabel(mainRole(key)))}` : "&nbsp;"}</span></span>`
      : `<span class="placeholder"></span><span class="label">Choose enemy ${i + 1}</span>`;
    return `<li class="enemy-row">
      <button type="button" class="champ-slot ${key ? "filled" : "empty"}" data-enemy="${i}">${slotHtml}</button>
      <label class="laner"><input type="radio" name="laner" value="${i}" ${S.laner === i ? "checked" : ""} ${key ? "" : "disabled"}> My laner</label>
    </li>`;
  }).join("");
}

function autoLaner() {
  if (S.lanerManual || !S.me.role) return;
  const idx = S.enemies.findIndex((k) => k && mainRole(k) === S.me.role);
  S.laner = idx;
}

function setupMsg(text, error = false) {
  const m = $("#setupMsg");
  m.textContent = text || "";
  m.classList.toggle("error", !!error);
}

// ---------- champion picker ----------
function openPicker(target) {
  S.pickerTarget = target;
  const dlg = $("#picker");
  $("#pickerSearch").value = "";
  renderPickerGrid("");
  if (typeof dlg.showModal === "function") dlg.showModal(); else dlg.setAttribute("open", "");
  setTimeout(() => $("#pickerSearch").focus(), 0);
}
function closePicker() {
  const dlg = $("#picker");
  if (typeof dlg.close === "function") dlg.close(); else dlg.removeAttribute("open");
}
const norm = (s) => String(s).toLowerCase().replace(/[^a-z0-9]/g, "");
function renderPickerGrid(q) {
  const nq = norm(q);
  const current = S.pickerTarget === "me" ? S.me.champ : S.enemies[S.pickerTarget];
  const taken = new Set([S.me.champ, ...S.enemies].filter((k) => k && k !== current));
  const list = S.meta.champions.filter((c) => !nq || norm(c.name).includes(nq) || norm(c.id).includes(nq));
  list.sort((a, b) => {
    const as = norm(a.name).startsWith(nq) ? 0 : 1;
    const bs = norm(b.name).startsWith(nq) ? 0 : 1;
    return as - bs || a.name.localeCompare(b.name);
  });
  $("#pickerGrid").innerHTML = list.map((c) =>
    `<button type="button" class="pick" data-key="${c.key}" ${taken.has(c.key) ? "disabled" : ""}>
      ${img(`${CDN}/cdn/${S.meta.version}/img/champion/${c.image}`, c.name)}<span>${esc(c.name)}</span></button>`).join("")
    || `<p class="hint" style="padding:8px">No champion matches “${esc(q)}”.</p>`;
}
function pickChampion(key) {
  key = Number(key);
  if (S.pickerTarget === "me") {
    S.me.champ = key;
    if (!S.me.role || !((S.meta.coverage || {})[key] || {})[S.me.role]) {
      const r = mainRole(key);
      if (r) S.me.role = r;
    }
  } else {
    S.enemies[S.pickerTarget] = key;
  }
  closePicker();
  autoLaner();
  save();
  renderSetup();
}

// ---------- plan page ----------
function shuffle(a) {
  for (let i = a.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [a[i], a[j]] = [a[j], a[i]];
  }
  return a;
}

function optimize() {
  if (!S.me.champ) return setupMsg("Choose your champion first.", true);
  if (!S.me.role) return setupMsg("Choose the role you're playing.", true);
  const picked = S.enemies.filter(Boolean);
  if (!picked.length) return setupMsg("Add at least one enemy champion.", true);
  setupMsg("");
  // Your laner starts on top; the other enemies start in random order.
  const others = shuffle(S.enemies.map((c, i) => ({ c, i })).filter((x) => x.c && x.i !== S.laner));
  S.tower = [];
  if (S.laner >= 0 && S.enemies[S.laner]) {
    S.tower.push({ champ: S.enemies[S.laner], laner: true, state: "even", locked: false });
  }
  others.forEach((x) => S.tower.push({ champ: x.c, laner: false, state: "even", locked: false }));
  S.bought = [];
  S.bootsBought = null;
  S.rec = null;
  $("#setup").hidden = true;
  $("#plan").hidden = false;
  window.scrollTo(0, 0);
  renderHead();
  renderTower(false);
  $("#pre").innerHTML = "";
  $("#steps").innerHTML = "";
  requestRec();
}

function backToSetup() {
  setLive(false);
  $("#plan").hidden = true;
  $("#setup").hidden = false;
  renderSetup();
}

function renderHead() {
  $("#planTitle").textContent = `${champName(S.me.champ)} ${roleLabel(S.me.role)}`;
  const names = S.tower.map((t) => champName(t.champ));
  let sub = names.length ? `Against ${joinNames(names)}.` : "";
  if (S.rec && S.rec.ok) {
    const who = `${champName(S.me.champ)} ${roleLabel(S.me.role)}`;
    const any = S.rec.support ? S.rec.support.any : null;
    sub += ` ${S.rec.games.toLocaleString()} ${who} games in the data` +
      (any !== null && any !== undefined ? `, ${any.toLocaleString()} of them against at least one of these enemies.` : ".") +
      ` ${(S.rec.winrate * 100).toFixed(1)}% win rate.`;
  }
  $("#planSub").textContent = sub;
  const note = $("#matchNote");
  if (S.rec && S.rec.ok && S.rec.support && !S.rec.support.active) {
    note.hidden = false;
    note.textContent = `Not enough games yet to tell which choices work better against these enemies, so this is ` +
      `the general ${champName(S.me.champ)} build. It starts to change with the enemy team at around ` +
      `15,000 ${champName(S.me.champ)} games (you have ${S.rec.games.toLocaleString()}).`;
  } else {
    note.hidden = true;
  }
}

let recTimer = null;
function scheduleRec() {
  clearTimeout(recTimer);
  recTimer = setTimeout(requestRec, 120);
}
async function requestRec() {
  const seq = ++S.recSeq;
  const grid = $("#planGrid");
  grid.classList.add("updating");
  const body = {
    champ: S.me.champ, role: S.me.role,
    enemies: S.tower.map((t) => ({ champ: t.champ, laner: t.laner, state: t.state })),
    bought: S.bought, boots_bought: S.bootsBought,
  };
  try {
    const r = await api("/api/recommend", body);
    if (seq !== S.recSeq) return;
    S.rec = r;
    renderPlan();
  } catch (e) {
    if (seq !== S.recSeq) return;
    showPlanEmpty(`Couldn't get recommendations: ${esc(e.message)}. Is the app still running in the terminal?`);
  } finally {
    if (seq === S.recSeq) grid.classList.remove("updating");
  }
}

function showPlanEmpty(html) {
  $("#planEmpty").innerHTML = html;
  $("#planEmpty").hidden = false;
  $("#planGrid").hidden = true;
}

function renderPlan() {
  const r = S.rec;
  renderHead();
  if (!r.ok) {
    const cov = r.coverage || {};
    const other = Object.keys(cov).filter((k) => (S.meta.files || {})[`${S.me.champ}_${k}`]);
    showPlanEmpty(`<p style="margin-top:0">${esc(r.message || r.error || "No recommendations.")}</p>` +
      (other.length ? `<p style="margin-bottom:0">There is enough data for ${esc(champName(S.me.champ))} as ${esc(joinNames(other.map(roleLabel)))}.</p>` : ""));
    return;
  }
  $("#planEmpty").hidden = true;
  $("#planGrid").hidden = false;
  renderPre(r.phase1);
  renderTower(false);
  renderBuild(r.build);
}

function choiceHtml({ icons, name, o, extra = "", alts = [], big = false }) {
  const altHtml = alts.length
    ? `<div class="alts">Or ${alts.map((a) => `${esc(a.name)} ${esc(pctText(a.score))}`).join(", ")}</div>` : "";
  const why = o && o.reasons && o.reasons.length ? `<div class="alts">${reasonsHtml(o)}</div>` : "";
  return `<div class="choice"><div class="icons ${big ? "big" : ""}">${icons}</div>
    <div class="what"><div class="name">${esc(name)} ${o ? pct(o.score) + conf(o) : ""}</div>${extra}${why}${altHtml}</div></div>`;
}

function bootsTiming(after) {
  if (after <= 0) return "Buy before your first item.";
  if (after === 1) return "Buy after your first item.";
  return `Buy after item ${after}.`;
}

function renderPre(p) {
  const out = [];
  const ks = p.keystone || [];
  if (ks.length) {
    const ru = p.runes || {};
    const rows = (ru.primary || []).map((row) => row[0]).filter(Boolean);
    const sec = (ru.sstyle || [])[0];
    const pair = (ru.secondary || [])[0];
    const shards = (ru.shards || []).map((row) => row[0]).filter(Boolean);
    out.push(`<div class="block"><h3>Runes</h3>
      ${choiceHtml({ icons: runeImg(ks[0].id), name: ks[0].name, o: ks[0], alts: ks.slice(1), big: true })}
      <div class="rune-rows">${rows.map((o) => `<div class="rune-row">${runeImg(o.id)}<span>${esc(o.name)}</span></div>`).join("")}</div>
      ${sec ? `<div class="rune-sub">Secondary: ${esc(sec.name)} ${pct(sec.score)}${conf(sec)}</div>
        <div class="rune-rows">${pair ? String(pair.id).split(",").map((id) =>
          `<div class="rune-row">${runeImg(Number(id))}<span>${esc((S.meta.runes[id] || {}).name || id)}</span></div>`).join("") : ""}</div>` : ""}
      ${shards.length ? `<div class="shards">${shards.map((o) => `<span class="shard">${esc(o.name)}</span>`).join("")}</div>` : ""}
    </div>`);
  }
  const sp = (p.spells || [])[0];
  if (sp) {
    out.push(`<div class="block"><h3>Summoner spells</h3>${choiceHtml({
      icons: String(sp.id).split(",").map((k) => spellImg(k)).join(""), name: sp.name, o: sp, alts: p.spells.slice(1),
    })}</div>`);
  }
  const st = (p.starter || [])[0];
  if (st) {
    const ids = String(st.id).split(",").filter((x) => /^\d+$/.test(x));
    const uniq = [...new Set(ids)];
    out.push(`<div class="block"><h3>Starter</h3>${choiceHtml({
      icons: uniq.map((id) => itemImg(Number(id))).join(""), name: st.name, o: st, alts: p.starter.slice(1),
    })}</div>`);
  }
  const fi = (p.first_item || [])[0];
  if (fi) {
    out.push(`<div class="block"><h3>First item</h3>${choiceHtml({
      icons: itemImg(fi.id), name: fi.name, o: fi, alts: p.first_item.slice(1),
    })}</div>`);
  }
  const bo = (p.boots || [])[0];
  if (bo) {
    out.push(`<div class="block"><h3>Boots</h3>${choiceHtml({
      icons: itemImg(bo.id), name: bo.name, o: bo, alts: p.boots.slice(1),
      extra: bo.id ? `<div class="alts">${bootsTiming(p.boots_after)}</div>` : "",
    })}</div>`);
  }
  $("#pre").innerHTML = out.join("") || `<p class="hint">Not enough data for these choices yet.</p>`;
}

// ---------- the tower ----------
const ICON_UP = `<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M2 8l4-4 4 4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const ICON_DOWN = `<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M2 4l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const ICON_LOCK = `<svg viewBox="0 0 12 12" aria-hidden="true"><rect x="2" y="5.5" width="8" height="5.5" rx="1.2" fill="currentColor"/><path d="M4 5.5V4a2 2 0 014 0v1.5" fill="none" stroke="currentColor" stroke-width="1.4"/></svg>`;

function renderTower(animate) {
  const ol = $("#tower");
  const before = new Map();
  if (animate) for (const li of ol.children) before.set(li.dataset.champ, li.getBoundingClientRect().top);
  const weights = S.meta.position_weights || [1.6, 1.25, 1, 0.75, 0.4];
  ol.innerHTML = S.tower.map((t, i) => {
    const name = champName(t.champ);
    const w = weights[Math.min(i, weights.length - 1)];
    const lv = t.live;
    return `<li class="floor ${t.state}" draggable="true" data-i="${i}" data-champ="${t.champ}">
      <span class="grip" aria-hidden="true" title="Drag to move"></span>
      ${champImg(t.champ, "")}
      <div class="who"><div class="champ-name">${esc(name)}</div>
        <div class="meta"><span class="weight" title="This enemy counts ×${w} in the build">×${w}</span>${t.laner ? `<span class="laner-tag" title="Your lane opponent">laner</span>` : ""}
          ${gamesVs(t.champ)}
          ${lv ? `<span title="Kills/deaths/assists">${lv.kills}/${lv.deaths}/${lv.assists}</span><span>lvl ${lv.level}</span>` : ""}</div></div>
      <button type="button" class="state" data-act="state" aria-label="${esc(name)} is ${STATE_LABEL[t.state]}. Click to change">${STATE_LABEL[t.state]}</button>
      <div class="moves">
        <button type="button" data-act="up" aria-label="Move ${esc(name)} up" ${i === 0 ? "disabled" : ""}>${ICON_UP}</button>
        <button type="button" data-act="down" aria-label="Move ${esc(name)} down" ${i === S.tower.length - 1 ? "disabled" : ""}>${ICON_DOWN}</button>
      </div>
      ${S.live ? `<button type="button" class="lock ${t.locked ? "on" : ""}" data-act="lock"
        aria-pressed="${t.locked}" aria-label="${t.locked ? `Unlock ${esc(name)}: live updates can move them again` : `Lock ${esc(name)} in place`}"
        title="${t.locked ? "Locked: live updates won't move this enemy" : "Lock in place"}">${ICON_LOCK}</button>` : ""}
    </li>`;
  }).join("");
  if (animate && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    for (const li of ol.children) {
      const old = before.get(li.dataset.champ);
      if (old === undefined) continue;
      const dy = old - li.getBoundingClientRect().top;
      if (!dy) continue;
      li.style.transform = `translateY(${dy}px)`;
      li.style.transition = "none";
      requestAnimationFrame(() => {
        li.style.transition = "transform 220ms cubic-bezier(.2,.7,.2,1)";
        li.style.transform = "";
      });
    }
  }
}

function gamesVs(key) {
  const sup = S.rec && S.rec.ok && S.rec.support;
  if (!sup || !sup.enemy_games) return "";
  const n = sup.enemy_games[key] || 0;
  const tip = `${n.toLocaleString()} ${champName(S.me.champ)} games with ${champName(key)} on the enemy team. ` +
    `${champName(key)}'s effect on your build comes only from these games` +
    (n < 100 ? ", so with this few it stays small (unproven matchups are kept near zero)." : ".");
  return `<span class="${n < 100 ? "few" : ""}" title="${esc(tip)}">${n.toLocaleString()} games</span>`;
}

function moveFloor(from, to) {
  if (to < 0 || to >= S.tower.length || from === to) return;
  const [t] = S.tower.splice(from, 1);
  S.tower.splice(to, 0, t);
  if (S.live) t.locked = true;
  renderTower(true);
  renderHead();
  scheduleRec();
}

function onTowerClick(e) {
  const btn = e.target.closest("[data-act]");
  if (!btn) return;
  const li = btn.closest(".floor");
  const i = Number(li.dataset.i);
  const t = S.tower[i];
  const act = btn.dataset.act;
  if (act === "up") moveFloor(i, i - 1);
  else if (act === "down") moveFloor(i, i + 1);
  else if (act === "state") {
    t.state = STATES[(STATES.indexOf(t.state) + 1) % STATES.length];
    if (S.live) t.locked = true;
    renderTower(false);
    scheduleRec();
  } else if (act === "lock") {
    t.locked = !t.locked;
    renderTower(false);
  }
}

let dragFrom = null;
function onDragStart(e) {
  const li = e.target.closest(".floor");
  if (!li) return;
  dragFrom = Number(li.dataset.i);
  li.classList.add("dragging");
  e.dataTransfer.effectAllowed = "move";
  try { e.dataTransfer.setData("text/plain", String(dragFrom)); } catch (err) { /* old browsers */ }
}
function onDragOver(e) {
  if (dragFrom === null) return;
  const li = e.target.closest(".floor");
  if (!li) return;
  e.preventDefault();
  for (const x of $("#tower").children) x.classList.toggle("drop-target", x === li && Number(li.dataset.i) !== dragFrom);
}
function onDrop(e) {
  const li = e.target.closest(".floor");
  if (dragFrom === null || !li) return;
  e.preventDefault();
  const to = Number(li.dataset.i);
  const from = dragFrom;
  dragFrom = null;
  moveFloor(from, to);
}
function onDragEnd() {
  dragFrom = null;
  for (const x of $("#tower").children) x.classList.remove("dragging", "drop-target");
}

// ---------- build order ----------
function renderBuild(build) {
  const rows = [];
  const bootsRow = () => {
    const b = build.boots;
    if (!b || !b.pick || !b.pick.id) return "";
    const p = b.pick;
    return `<li class="step boots ${b.bought ? "is-bought" : ""}">
      <div class="num b" aria-hidden="true"></div>
      <div class="icon">${itemImg(p.id)}</div>
      <div><div class="item-name">${esc(p.name)}</div>
        <div class="why">${b.bought ? "Bought" : `${bootsTiming(build.boots_after)} ${pct(p.score)}${conf(p)}`}</div>
      </div>
      <button type="button" class="buy" data-act="boots" aria-pressed="${!!b.bought}">${b.bought ? "Bought" : "Mark bought"}</button>
      ${!b.bought && b.alts && b.alts.filter((a) => a.id).length ? `<div class="alt-row"><span class="n">Or</span>${b.alts.filter((a) => a.id)
        .map((a) => `<button type="button" class="alt" data-act="boots-alt" data-item="${a.id}" title="I bought ${esc(a.name)} instead">${itemImg(a.id)}${esc(a.name)} ${esc(pctText(a.score))}</button>`).join("")}</div>` : ""}
    </li>`;
  };
  const after = Math.max(0, build.boots_after);
  if (after === 0) rows.push(bootsRow());
  for (const s of build.slots) {
    const p = s.pick;
    rows.push(`<li class="step ${s.bought ? "is-bought" : ""}">
      <div class="num">${s.slot}</div>
      <div class="icon">${itemImg(p.id)}</div>
      <div><div class="item-name">${esc(p.name)}</div>
        <div class="why">${s.bought ? "Bought" : `${pct(p.score)}${conf(p)} ${reasonsHtml(p)}`}</div>
      </div>
      <button type="button" class="buy" data-act="buy" data-slot="${s.slot}" aria-pressed="${!!s.bought}">${s.bought ? "Bought" : "Mark bought"}</button>
      ${!s.bought && s.alts.length ? `<div class="alt-row"><span class="n">Or</span>${s.alts.map((a) =>
        `<button type="button" class="alt" data-act="alt" data-slot="${s.slot}" data-item="${a.id}" title="I bought ${esc(a.name)} instead">${itemImg(a.id)}${esc(a.name)} ${esc(pctText(a.score))}</button>`).join("")}</div>` : ""}
    </li>`);
    if (s.slot === after) rows.push(bootsRow());
  }
  if (after > build.slots.length) rows.push(bootsRow());
  $("#steps").innerHTML = rows.join("") || `<li class="empty">Not enough item data yet.</li>`;
  $("#buildNote").textContent = build.note || "";
}

function markBought(slot, itemId) {
  const slots = S.rec.build.slots;
  const list = [];
  for (const s of slots) if (s.slot < slot) list.push(s.pick.id);
  list.push(itemId);
  S.bought = list;
  scheduleRec();
}

function onStepsClick(e) {
  const btn = e.target.closest("[data-act]");
  if (!btn || !S.rec) return;
  const act = btn.dataset.act;
  if (act === "buy") {
    const slot = Number(btn.dataset.slot);
    const s = S.rec.build.slots.find((x) => x.slot === slot);
    if (s.bought) S.bought = S.bought.slice(0, slot - 1);
    else return markBought(slot, s.pick.id);
    scheduleRec();
  } else if (act === "alt") {
    markBought(Number(btn.dataset.slot), Number(btn.dataset.item));
  } else if (act === "boots") {
    const b = S.rec.build.boots;
    S.bootsBought = b.bought ? null : b.pick.id;
    scheduleRec();
  } else if (act === "boots-alt") {
    S.bootsBought = Number(btn.dataset.item);
    scheduleRec();
  }
}

// ---------- live mode ----------
function setLiveStatus(text, on = false) {
  const el = $("#liveStatus");
  el.textContent = text;
  el.classList.toggle("on", on);
}
function setLive(on) {
  S.live = on;
  $("#liveToggle").checked = on;
  clearInterval(S.liveTimer);
  S.liveTimer = null;
  if (on) {
    setLiveStatus("Looking for a game…");
    pollLive();
    S.liveTimer = setInterval(pollLive, LIVE_EVERY_MS);
  } else {
    setLiveStatus("");
    S.tower.forEach((t) => { t.locked = false; t.live = null; });
  }
  if (!$("#plan").hidden) renderTower(false);
}
async function pollLive() {
  let r;
  try { r = await api("/api/live"); } catch (e) { return setLiveStatus("Can't reach the app. Is it still running?"); }
  if (!S.live) return;
  if (!r.in_game) return setLiveStatus(r.error || "No game running. Waiting for one to start…");
  if (r.error) return setLiveStatus(r.error);
  const live = new Map((r.enemies || []).map((e) => [e.champ, e]));
  const matched = S.tower.filter((t) => live.has(t.champ)).length;
  if (!matched) {
    return setLiveStatus(`Game found (${fmtTime(r.game_time)}), but its enemies aren't the ones in this plan. Use "${$("#back").textContent}", then "Load from current game".`);
  }
  let changed = false;
  for (const t of S.tower) {
    const e = live.get(t.champ);
    t.live = e || null;
    if (e && !t.locked && t.state !== e.state) { t.state = e.state; changed = true; }
  }
  const threat = (t) => (live.get(t.champ) ? live.get(t.champ).threat : -99);
  const unlocked = S.tower.filter((t) => !t.locked).sort((a, b) => threat(b) - threat(a));
  const next = S.tower.map((t) => (t.locked ? t : null));
  let u = 0;
  for (let i = 0; i < next.length; i++) if (!next[i]) next[i] = unlocked[u++];
  const reordered = next.some((t, i) => t !== S.tower[i]);
  S.tower = next;

  const mine = (r.me && r.me.legendaries) || [];
  const bought = S.bought.filter((id) => mine.includes(id));
  for (const id of mine) if (!bought.includes(id)) bought.push(id);
  const boots = (r.me && r.me.boots) || null;
  if (bought.join() !== S.bought.join() || boots !== S.bootsBought) changed = true;
  S.bought = bought;
  S.bootsBought = boots;

  renderTower(reordered);
  if (changed || reordered) { renderHead(); scheduleRec(); }
  setLiveStatus(`Live: ${fmtTime(r.game_time)} into the game`, true);
}

async function loadFromLive() {
  setupMsg("Looking for a game…");
  let r;
  try { r = await api("/api/live"); } catch (e) { return setupMsg("Can't reach the app. Is it still running?", true); }
  if (!r.in_game) return setupMsg(r.error || "No game running right now. This works once the game has loaded (Practice Tool too).", true);
  if (r.error || !r.me) return setupMsg(r.error || "Couldn't read the game.", true);
  const f = S.meta.focus;
  const otherChamp = f && r.me.champ && r.me.champ !== f.key;
  if (r.me.champ && !f) S.me.champ = r.me.champ;
  if (r.me.position && (S.meta.roles || []).some((x) => x.id === r.me.position)) S.me.role = r.me.position;
  const enemies = (r.enemies || []).map((e) => e.champ).filter(Boolean).slice(0, 5);
  S.enemies = [0, 1, 2, 3, 4].map((i) => enemies[i] || null);
  const li = (r.enemies || []).findIndex((e) => e.laner);
  S.laner = li;
  S.lanerManual = li >= 0;
  if (li < 0) autoLaner();
  save();
  renderSetup();
  if (otherChamp) {
    setupMsg(`Loaded the enemies from your game. You're playing ${champName(r.me.champ)} there, but this version only has data for ${f.name}.`, true);
  } else {
    setupMsg(`Loaded from your game (${fmtTime(r.game_time)} in).`);
  }
}

// ---------- start ----------
function renderDataInfo() {
  const m = S.meta;
  const el = $("#dataInfo");
  if (!m.games) {
    el.textContent = "No stats yet: crawl some games, then run the build.";
    return;
  }
  const patches = m.patches || [];
  const what = m.focus ? `games with ${m.focus.name}` : "games";
  el.textContent = `${m.games.toLocaleString()} ${what} from patch${patches.length > 1 ? "es" : ""} ${joinNames(patches)}`;
}

function applyFocus() {
  const f = S.meta.focus;
  if (!f) return;
  document.title = `Comp Build Lab for ${f.name}`;
  $("#brandFor").textContent = ` for ${f.name}`;
  $("#lead").innerHTML = `Pick your role and the enemy team. You get <strong>runes, spells, starter, first item and boots</strong>
    for champ select, then a build that changes as enemies get fed, all from games with ${esc(f.name)}.`;
  $("#back").textContent = "Change enemies";
  S.me.champ = f.key;
  if (!S.me.role || !((S.meta.coverage || {})[f.key] || {})[S.me.role]) S.me.role = mainRole(f.key) || S.me.role || "MIDDLE";
}

async function init() {
  try {
    S.meta = await api("/api/meta");
  } catch (e) {
    $("#dataInfo").textContent = "Can't reach the app. Start it with: python -m cbl serve";
    return;
  }
  for (const c of S.meta.champions) S.champByKey[c.key] = c;
  $("#demoBanner").hidden = !S.meta.demo;
  renderDataInfo();
  restore();
  applyFocus();
  autoLaner();
  renderSetup();

  $("#mySlot").addEventListener("click", () => { if (!S.meta.focus) openPicker("me"); });
  $("#enemyList").addEventListener("click", (e) => {
    const b = e.target.closest("[data-enemy]");
    if (b) openPicker(Number(b.dataset.enemy));
  });
  $("#enemyList").addEventListener("change", (e) => {
    if (e.target.name === "laner") {
      S.laner = Number(e.target.value);
      S.lanerManual = true;
      save();
      renderSetup();
    }
  });
  $("#roles").addEventListener("click", (e) => {
    const b = e.target.closest("[data-role]");
    if (!b) return;
    S.me.role = b.dataset.role;
    autoLaner();
    save();
    renderSetup();
  });
  $("#pickerSearch").addEventListener("input", (e) => renderPickerGrid(e.target.value));
  $("#pickerSearch").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      // Without this, the Enter press would also "click" the slot button that gets focus
      // back when the dialog closes, which reopens the picker.
      e.preventDefault();
      const first = $("#pickerGrid .pick:not([disabled])");
      if (first) pickChampion(first.dataset.key);
    }
  });
  $("#pickerGrid").addEventListener("click", (e) => {
    const b = e.target.closest(".pick");
    if (b && !b.disabled) pickChampion(b.dataset.key);
  });
  $("#pickerClose").addEventListener("click", closePicker);
  $("#optimize").addEventListener("click", optimize);
  $("#loadLive").addEventListener("click", loadFromLive);
  $("#back").addEventListener("click", backToSetup);
  $("#liveToggle").addEventListener("change", (e) => setLive(e.target.checked));
  const tower = $("#tower");
  tower.addEventListener("click", onTowerClick);
  tower.addEventListener("dragstart", onDragStart);
  tower.addEventListener("dragover", onDragOver);
  tower.addEventListener("drop", onDrop);
  tower.addEventListener("dragend", onDragEnd);
  $("#steps").addEventListener("click", onStepsClick);
}

init();

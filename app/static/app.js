// 画面の動き。外部のライブラリは使わず、波形はcanvasに直接描く
const $ = id => document.getElementById(id);
const NAVY = "#17365d", RED = "#9b2335", FILL = ["rgba(91,123,163,.38)", "rgba(155,120,60,.38)", "rgba(80,130,110,.38)"], SUB = ["#c9a86a", "#86b3a0", "#b59ac0", "#a9b0b8"];
let st = {files: [], molecules: []}, mol = null, molId = null, sel = null, mode = "grid", clickMode = "redetect", allFiles = false, bigOpen = false;
let allX = null, firstClick = null, loadNo = 0, tm = 0, sending = false;
const esc = s => String(s).replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";");
const fmt = v => v >= 1e5 ? v.toExponential(2) : v.toFixed(v < 100 ? 1 : 0);

// ---- サーバーとのやりとり ----
async function api(url, body) {
  const opt = body === undefined ? {} : body instanceof FormData ? {method: "POST", body}
    : {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)};
  const r = await fetch(url, opt), j = await r.json().catch(() => ({}));
  if (!r.ok) throw Error(typeof j.detail === "string" ? j.detail : "処理できませんでした（" + r.status + "）");
  return j;
}
function toast(text, err) { $("toast").textContent = text; $("toast").className = "on" + (err ? " err" : ""); clearTimeout(tm); tm = setTimeout(() => $("toast").className = "", err ? 5000 : 1800); }
const guard = f => async (...a) => { try { return await f(...a); } catch (e) { toast(e.message, true); } };

// ---- 左の分子一覧 ----
async function loadState() {
  st = await api("/api/state");
  $("ver").textContent = "v" + st.version; $("folder").textContent = st.folder;
  const bad = st.files.filter(f => f.error);
  $("fileSel").innerHTML = st.files.map(f => `<option value="${f.id}">${esc(f.name)}</option>`).join("");
  if (sel) $("fileSel").value = sel;
  if (bad.length) toast(`読めないファイルが${bad.length}件：${bad[0].name}（${bad[0].error}）`, true);
  drawList();
}
const shown = () => st.molecules.filter(m => m.name.toLowerCase().includes($("search").value.trim().toLowerCase()) && (!$("todoOnly").checked || m.todo || m.id === molId));
function drawList() {
  $("mols").innerHTML = shown().map(m => `<li data-id="${m.id}" class="${m.id === molId ? "on" : ""}" title="${esc(m.name)}  Q1 ${m.q1} / Q3 ${m.q3}"><span>${esc(m.name)}${m.own ? " *" : ""}</span><span class="n">${m.todo || ""}</span></li>`).join("");
  const n = st.molecules.reduce((a, m) => a + m.todo, 0);
  $("summary").textContent = `${st.molecules.length}分子 × ${st.files.length}ファイル / 要確認 ${n}`;
}
$("mols").onclick = e => { const li = e.target.closest("li"); if (li) openMol(+li.dataset.id); };
$("search").oninput = $("todoOnly").onchange = drawList;

async function openMol(id, keep) {
  const no = ++loadNo, m = await api("/api/molecule/" + id);
  if (no !== loadNo) return;                       // 後から選んだ分子を優先する
  mol = m; molId = id; firstClick = null;
  if (!keep || !mol.files.some(f => f.file === sel)) { const f = sorted().find(isFlag) || mol.files[0]; sel = f ? f.file : null; }
  if (mode === "all") setMode("grid"); else render(!keep);
  drawList();
  $("mols").querySelector(".on")?.scrollIntoView({block: "nearest"});
}
const isFlag = f => f.flags.length > 0 && !f.approved;
const sorted = () => $("order").value === "flag" ? [...mol.files].sort((a, b) => isFlag(b) - isFlag(a)) : mol.files;

// ---- 波形を描く ----
function setup(c) {
  const d = devicePixelRatio || 1, w = c.clientWidth, h = c.clientHeight, g = c.getContext("2d");
  c.width = w * d; c.height = h * d; g.setTransform(d, 0, 0, d, 0, 0); g.clearRect(0, 0, w, h);
  return [g, w, h];
}
function xRange(files) {
  if (!$("fullX").checked) return [mol.range[0] - .1, mol.range[1] + .1];
  const t = files.filter(f => f.t.length);
  return t.length ? [Math.min(...t.map(f => f.t[0])), Math.max(...t.map(f => f.t.at(-1)))] : mol.range;
}
function yMax(files, [a, b]) { let m = 1; for (const f of files) for (let i = 0; i < f.t.length; i++) if (f.t[i] >= a && f.t[i] <= b && f.y[i] > m) m = f.y[i]; return m; }
function axes(g, w, h, [a, b], ym, big) {
  const L = big ? 62 : 40, B = big ? 26 : 16, T = big ? 22 : 12, R = 6;
  const s = {L, B, T, R, w, h, a, b, x: v => L + (v - a) / (b - a) * (w - L - R), y: v => h - B - Math.max(v, 0) / ym * (h - B - T), inv: p => a + (p - L) / (w - L - R) * (b - a)};
  g.strokeStyle = "#aab6c5"; g.lineWidth = 1; g.beginPath(); g.moveTo(L, T); g.lineTo(L, h - B); g.lineTo(w - R, h - B); g.stroke();
  g.fillStyle = "#566273"; g.font = (big ? 12 : 10) + "px system-ui"; g.textAlign = "center";
  const raw = (b - a) / (big ? 8 : 3), p = 10 ** Math.floor(Math.log10(raw)), step = [1, 2, 5, 10].map(k => k * p).find(k => k >= raw);
  for (let v = Math.ceil(a / step) * step; v <= b; v += step) g.fillText(v.toFixed(step < .1 ? 2 : 1), s.x(v), h - (big ? 9 : 4));
  g.textAlign = "right"; g.fillText(ym >= 1e4 ? ym.toExponential(1) : ym.toFixed(0), L - 4, T + 7); g.fillText("0", L - 4, h - B);
  return s;
}
function line(g, s, t, y, color, width = 1.2) {
  g.save(); g.beginPath(); g.rect(s.L, 0, s.w - s.L - s.R, s.h); g.clip();
  g.beginPath(); for (let i = 0; i < t.length; i++) g.lineTo(s.x(t[i]), s.y(y[i]));
  g.strokeStyle = color; g.lineWidth = width; g.lineJoin = "round"; g.stroke(); g.restore();
}
const gauss = (t, c, w) => Math.exp(-.5 * ((t - c) / w) ** 2);
const baseAt = (pk, t) => pk.base_start + (t - pk.start) / (pk.end - pk.start) * (pk.base_end - pk.base_start);
function area(g, s, t, y, pk, color) {
  const X = v => Math.min(s.w - s.R, Math.max(s.L, s.x(v)));
  if (pk.split === "gauss") {
    // 肩を分けたピーク：波形から相手側のガウス曲線を引いた形を塗り、復元した2本の曲線を点線で重ねる
    y = y.map((v, i) => v - pk.other_height * gauss(t[i], pk.other_rt, pk.width));
    [[pk.rt, pk.height, NAVY], [pk.other_rt, pk.other_height, "#8a94a0"]].forEach(([c, h, col]) => {
      g.beginPath(); for (let k = 0; k <= 80; k++) { const v = pk.start + (pk.end - pk.start) * k / 80; g.lineTo(X(v), s.y(baseAt(pk, v) + h * gauss(v, c, pk.width))); }
      g.setLineDash([4, 3]); g.strokeStyle = col; g.lineWidth = 1; g.stroke(); g.setLineDash([]);
    });
  }
  g.beginPath(); g.moveTo(X(pk.start), s.y(pk.base_start));
  for (let i = 0; i < t.length; i++) if (t[i] >= pk.start - 1e-4 && t[i] <= pk.end + 1e-4) g.lineTo(X(t[i]), s.y(y[i]));
  g.lineTo(X(pk.end), s.y(pk.base_end)); g.closePath(); g.fillStyle = color; g.fill();
  g.beginPath(); g.moveTo(X(pk.start), s.y(pk.base_start)); g.lineTo(X(pk.end), s.y(pk.base_end)); g.strokeStyle = RED; g.lineWidth = 1; g.stroke();
}
function plot(c, f, ym, big) {
  const [g, w, h] = setup(c), xr = xRange([f]), subs = subLines(f, xr), s = axes(g, w, h, xr, (ym || yMax([f, ...subs], xr)) * 1.05, big);
  c.scale = s;
  mol.slots.forEach(k => { g.setLineDash([3, 3]); g.strokeStyle = "#aab6c5"; g.beginPath(); g.moveTo(s.x(k.rt), s.T); g.lineTo(s.x(k.rt), h - s.B); g.stroke(); g.setLineDash([]); });
  drawSubs(g, s, subs, big ? 1.4 : 1);
  f.peaks.forEach(p => area(g, s, f.t, f.y, p, FILL[(p.slot - 1) % 3]));
  line(g, s, f.t, f.y, NAVY, big ? 1.6 : 1.1);
  g.fillStyle = NAVY; g.textAlign = "center"; g.font = (big ? 13 : 10) + "px system-ui";
  f.peaks.forEach(p => { if (p.rt > xr[0] && p.rt < xr[1]) g.fillText((mol.slots.length > 1 || f.peaks.length > 1 ? "P" + p.slot + " " : "") + p.rt.toFixed(2), s.x(p.rt), Math.max(big ? 14 : 9, s.y(p.split === "gauss" ? baseAt(p, p.rt) + p.height : f.y.reduce((m, v, i) => f.t[i] >= p.start && f.t[i] <= p.end ? Math.max(m, v) : m, 0)) - 4)); });
}

// 確認チャネル：背景に薄く描くだけで、面積は出さない
function subLines(f, xr) {
  const how = $("subMode").value; if (how === "off") return [];
  const top = (t, y, a, b) => { let m = 0; for (let i = 0; i < t.length; i++) if (t[i] >= a && t[i] <= b && y[i] > m) m = y[i]; return m; };
  const [a, b] = f.peaks.length ? [f.peaks[0].start, f.peaks.at(-1).end] : xr;    // メインのピークの範囲で高さを合わせる
  return f.subs.map(u => { const m = top(u.t, u.y, a, b), k = how === "fit" && f.t.length && m ? top(f.t, f.y, a, b) / m : 1; return {ch: u.ch, t: u.t, y: k === 1 ? u.y : u.y.map(v => v * k)}; });
}
const drawSubs = (g, s, subs, w) => subs.forEach(u => line(g, s, u.t, u.y, SUB[u.ch % SUB.length], w));

// ---- 画面の切り替え ----
function setMode(m) {
  mode = m; document.querySelectorAll("#modes button").forEach(b => b.classList.toggle("on", b.dataset.m === m));
  $("gridTools").hidden = $("clickMode").hidden = $("scopeMode").hidden = m !== "grid"; $("rangeTool").hidden = m === "all"; $("subTool").hidden = m === "all" || !mol?.subs.length; $("allTools").hidden = m !== "all";
  render(true);
}
function render(top) {
  if (!st.files.length) { $("title").textContent = $("help").textContent = ""; $("view").innerHTML = '<div class="empty">「ファイルを読み込む」から、波形データと分子リストを選んでください。<br>練習用データでも試せます。</div>'; return; }
  if (mode === "all") return drawAll();
  if (!mol) return;
  $("subTool").hidden = !mol.subs.length;
  $("title").innerHTML = `${esc(mol.name)}<small>${mol.subs.length ? "メイン " : ""}Q1 ${mol.q1} / Q3 ${mol.q3}　登録RT ${mol.rt}　共通RT ${mol.slots.map(s => s.rt.toFixed(2)).join("、") || "なし"}${mol.subs.map((u, i) => `　<i class="key" style="background:${SUB[i % SUB.length]}"></i>確認 ${u[0]} / ${u[1]}`).join("")}</small>`;
  mode === "grid" ? drawGrid(top) : drawOverlay();
}
function drawGrid(top) {
  $("help").textContent = "波形の上で左端と右端をクリック（またはドラッグ）すると、" + (allFiles ? "この分子の全ファイルを同じ幅でやり直します（手で直した結果も置き換わります。元に戻せます）。" : "そのファイルだけやり直します。") + "ダブルクリックで拡大。";
  const y0 = top ? 0 : $("view").scrollTop, fs = sorted(), xa = xRange(mol.files), ym = $("sameY").checked ? yMax(mol.files.flatMap(f => [f, ...subLines(f, xa)]), xa) : 0;
  $("view").innerHTML = `<div class="grid" style="grid-template-columns:repeat(${$("cols").value},minmax(0,1fr))">` + fs.map(f =>
    `<div class="panel${isFlag(f) ? " flag" : ""}${f.file === sel ? " sel" : ""}" data-f="${f.file}"><div class="ph"><b title="${esc(f.name)}">${esc(f.name)}</b><span>${{manual: "修正済み", none: "なし", auto: ""}[f.status]}${f.approved ? " ✓" : ""}</span></div><canvas></canvas><div class="why">${esc(why(f))}</div></div>`).join("") + "</div>";
  $("view").querySelectorAll(".panel").forEach(p => { const c = p.querySelector("canvas"), f = byFile(+p.dataset.f); plot(c, f, ym); bindRange(c, f, () => plot(c, f, ym)); });
  $("view").scrollTop = y0;
  if (top) $("view").querySelector(".sel")?.scrollIntoView({block: "nearest"});
}
const byFile = id => mol.files.find(f => f.file === id);
const why = f => isFlag(f) ? f.flags.join("・") : f.peaks.length ? "面積 " + f.peaks.map(p => fmt(p.area)).join(" / ") : "ピークなし";
function drawOverlay() {
  $("help").textContent = "全ファイルを重ねています。線に近づけるとファイル名が出ます。クリックすると、そのファイルを拡大します。";
  $("view").innerHTML = "<canvas></canvas>";
  const c = $("view").firstChild; let hot = null;
  const draw = () => {
    const [g, w, h] = setup(c), xr = xRange(mol.files), s = c.scale = axes(g, w, h, xr, yMax(mol.files, xr) * 1.05, true);
    mol.files.forEach(f => line(g, s, f.t, f.y, isFlag(f) ? "rgba(155,35,53,.45)" : "rgba(23,54,93,.35)"));
    if (hot) { drawSubs(g, s, subLines(hot, xr), 1.6); hot.peaks.forEach(p => area(g, s, hot.t, hot.y, p, FILL[(p.slot - 1) % 3])); line(g, s, hot.t, hot.y, "#000", 2.2); }
  };
  draw();
  c.onmousemove = e => {
    const r = c.getBoundingClientRect(), s = c.scale, t = s.inv(e.clientX - r.left), py = e.clientY - r.top; let best = 14, f0 = null;
    for (const f of mol.files) { if (!f.t.length || t < f.t[0] || t > f.t.at(-1)) continue; const i = Math.min(f.t.length - 1, near(f.t, t)), d = Math.abs(s.y(f.y[i]) - py); if (d < best) { best = d; f0 = f; } }
    if (f0 !== hot) { hot = f0; draw(); } tip(e, f0 && f0.name + (isFlag(f0) ? "（" + f0.flags.join("・") + "）" : ""));
  };
  c.onmouseleave = () => { hot = null; tip(); draw(); };
  c.onclick = () => { if (hot) { sel = hot.file; tip(); openBig(); } };
}
function near(t, v) { let a = 0, b = t.length - 1; while (b - a > 1) { const m = (a + b) >> 1; t[m] < v ? a = m : b = m; } return v - t[a] < t[b] - v ? a : b; }
function tip(e, text) { const d = $("tip"); d.style.display = text ? "block" : "none"; if (text) { d.textContent = text; d.style.left = Math.min(e.clientX + 14, innerWidth - 260) + "px"; d.style.top = e.clientY + 14 + "px"; } }
const drawAll = guard(async () => {
  const fid = +$("fileSel").value, no = ++loadNo, d = await api("/api/overview/" + fid);
  if (no !== loadNo || mode !== "all") return;
  $("title").innerHTML = `${esc(st.files.find(f => f.id === fid).name)}<small>検出したピークのある ${d.length}分子</small>`;
  $("help").textContent = "1ファイルの全ピークを並べています。赤は要確認。ドラッグで拡大、ダブルクリックで全体に戻ります。クリックするとその分子を開きます。";
  $("view").innerHTML = "<canvas></canvas>";
  if (!d.length) { $("view").innerHTML = '<div class="empty">検出したピークがありません</div>'; return; }
  const c = $("view").firstChild, whole = [Math.min(...d.map(m => m.t[0])) - .2, Math.max(...d.map(m => m.t.at(-1))) + .2]; let hot = null, xr = allX || whole, from = null, dragged = false, wait = 0;
  d.forEach(m => m.max = $("norm").checked ? m.y.reduce((a, b) => Math.max(a, b), 1) : 1);
  const ym = $("norm").checked ? 1 : Math.max(...d.map(m => m.y.reduce((a, b) => Math.max(a, b), 1)));
  const draw = () => {
    const [g, w, h] = setup(c), s = c.scale = axes(g, w, h, xr, ym * 1.08, true), vis = d.filter(m => m.t.at(-1) > xr[0] && m.t[0] < xr[1]);
    [...vis.filter(m => m !== hot), ...(hot ? [hot] : [])].forEach(m => { const y = m.y.map(v => v / m.max), col = m === hot ? "#000" : m.flag ? RED : NAVY;
      m.peaks.forEach(p => area(g, s, m.t, y, {...p, base_start: p.base_start / m.max, base_end: p.base_end / m.max, height: p.height / m.max, other_height: p.other_height / m.max}, m.flag ? "rgba(155,35,53,.22)" : FILL[0])); line(g, s, m.t, y, col, m === hot ? 2.2 : 1); });
    if (vis.length <= 40) { g.fillStyle = NAVY; g.font = "11px system-ui"; g.textAlign = "left"; vis.forEach(m => { const p = m.peaks.reduce((a, b) => a.height > b.height ? a : b); if (p.rt < xr[0] || p.rt > xr[1]) return; g.save(); g.translate(s.x(p.rt) + 4, s.h - s.B - 4); g.rotate(-Math.PI / 2); g.fillText(m.name.slice(0, 24), 6, 0); g.restore(); }); }
  };
  draw();
  c.onmousemove = e => {
    const r = c.getBoundingClientRect(), s = c.scale, t = s.inv(e.clientX - r.left), py = e.clientY - r.top; let best = 1e9, m0 = null;
    if (from !== null && Math.abs(s.x(from) - s.x(t)) > 5) { dragged = true; hot = null; tip(); draw(); const g = c.getContext("2d"), x = s.x(Math.min(from, t)); g.fillStyle = "rgba(91,123,163,.25)"; g.fillRect(x, 0, Math.abs(s.x(from) - s.x(t)), s.h - s.B); return; }
    for (const m of d) if (t >= m.t[0] && t <= m.t.at(-1)) { const q = Math.abs(s.y(m.y[near(m.t, t)] / m.max) - py); if (q < best) { best = q; m0 = m; } }
    if (m0 !== hot) { hot = m0; draw(); } tip(e, m0 && m0.name + "　" + m0.peaks.map(p => "RT " + p.rt.toFixed(2) + " 面積 " + fmt(p.area)).join(" / "));
  };
  c.onmousedown = e => { from = c.scale.inv(e.clientX - c.getBoundingClientRect().left); dragged = false; };
  c.onmouseleave = () => { from = null; hot = null; tip(); draw(); };
  c.onmouseup = e => {
    if (from !== null && dragged) { const t = c.scale.inv(e.clientX - c.getBoundingClientRect().left); xr = allX = [Math.max(whole[0], Math.min(from, t)), Math.min(whole[1], Math.max(from, t))]; draw(); }
    from = null;
  };
  c.ondblclick = () => { clearTimeout(wait); allX = null; xr = whole; draw(); };
  c.onclick = e => {                       // ダブルクリックと区別するため、少し待ってから開く
    if (dragged || !hot || e.detail > 1) return; const id = hot.id;
    wait = setTimeout(guard(async () => { tip(); sel = fid; await openMol(id, true); $("view").querySelector(".sel")?.scrollIntoView({block: "center"}); }), 250);
  };
});

// ---- 幅を選んで再検出 ----
function bindRange(c, f, redraw) {
  let down = null;
  const pos = e => { const s = c.scale, p = Math.min(s.w - s.R, Math.max(s.L, e.clientX - c.getBoundingClientRect().left)); return s.inv(p); };
  const band = (a, b) => { redraw(); const s = c.scale, g = c.getContext("2d"), x = s.x(Math.min(a, b)), w = Math.abs(s.x(a) - s.x(b)); g.fillStyle = "rgba(155,35,53,.13)"; g.fillRect(x, 0, w, s.h - s.B); g.fillStyle = RED; g.fillRect(x, 0, 1, s.h - s.B); g.fillRect(x + w, 0, 1, s.h - s.B); };
  const px = (a, b) => Math.abs(c.scale.x(a) - c.scale.x(b));
  c.onpointerdown = e => { if (e.button) return; c.setPointerCapture(e.pointerId); down = pos(e); select(f.file); };
  c.onpointermove = e => { const from = down ?? (firstClick?.c === c ? firstClick.t : null); if (from !== null) band(from, pos(e)); };
  c.onpointercancel = () => { down = null; redraw(); };
  c.onpointerup = e => {
    if (down === null) return; const t = pos(e), d = down; down = null;
    if (px(t, d) > 5) { firstClick = null; return edit(clickMode, d, t); }     // ドラッグで両端を指定
    if (firstClick?.c === c && px(t, firstClick.t) > 5) { const a = firstClick.t; firstClick = null; return edit(clickMode, a, t); }
    if (firstClick && firstClick.c !== c) firstClick.redraw();
    firstClick = {c, t, redraw}; band(t, t);
  };
  c.ondblclick = () => { firstClick = null; if (!bigOpen) openBig(); };
}
function select(id) { sel = id; document.querySelectorAll(".panel").forEach(p => p.classList.toggle("sel", +p.dataset.f === id)); }
const edit = guard(async (action, a = 0, b = 0) => {
  if (!sel || !molId || sending) return;
  sending = true;
  const range = action === "redetect" || action === "exact"; let r;
  try { r = await api("/api/edit", {mol: molId, file: sel, action, start: a, end: b, user: $("user").value.trim(), all_files: range && allFiles}); }
  catch (e) { refresh(); throw e; } finally { sending = false; }
  await Promise.all([openMol(molId, true), loadState()]); if (bigOpen) drawBig();
  if (range) toast(!allFiles ? "ピークを更新しました" : `${r.changed}ファイルを更新しました` + (r.missed ? `。${r.missed}ファイルは見つからず、変えていません` : ""), r.missed > 0);
});
function refresh() { firstClick = null; if (bigOpen) drawBig(); else if (mode === "grid" && mol) drawGrid(); }
$("view").addEventListener("click", e => { const h = e.target.closest(".ph"); if (h) select(+h.parentElement.dataset.f); });
$("view").addEventListener("dblclick", e => { if (e.target.closest(".ph")) openBig(); });

// ---- 拡大画面 ----
function openBig() { bigOpen = true; $("big").hidden = false; drawBig(); }
function closeBig() { bigOpen = false; $("big").hidden = true; firstClick = null; render(); }
function drawBig() {
  const f = byFile(sel), c = $("bigCanvas"); firstClick = null;
  $("bigHead").innerHTML = `<b>${esc(mol.name)}　${esc(f.name)}</b>　${esc(isFlag(f) ? "要確認：" + f.flags.join("・") : f.approved ? "確認済み" : "")}${allFiles ? "　<b>幅を選ぶと全ファイルに適用</b>" : ""}<br>` + (f.peaks.map(p => `P${p.slot}　RT ${p.rt.toFixed(3)}　面積 ${fmt(p.area)}　S/N ${p.sn.toFixed(0)}　ガウス一致度 ${p.shape.toFixed(2)}${p.split === "gauss" ? `　（重なった相手 RT ${p.other_rt.toFixed(3)} を差し引き）` : ""}`).join("<br>") || "ピークなし");
  const d = () => plot(c, f, 0, true); d(); bindRange(c, f, d);
}
$("bigClose").onclick = closeBig;
document.querySelectorAll("#big [data-a]").forEach(b => b.onclick = () => b.dataset.a === "approve" ? approveNext() : edit(b.dataset.a));

// 承認して、次の要確認へ進む
const approveNext = guard(async () => {
  if (!mol || sending) return; await edit("approve");
  const next = sorted().find(isFlag);
  if (next) { sel = next.file; if (bigOpen) drawBig(); else { select(sel); $("view").querySelector(".sel")?.scrollIntoView({block: "nearest"}); } return; }
  const ms = shown(), i = ms.findIndex(m => m.id === molId), m = [...ms.slice(i + 1), ...ms.slice(0, i)].find(m => m.todo);
  if (m) { await openMol(m.id); if (bigOpen) drawBig(); } else toast("要確認のピークはすべて終わりました");
});
const undo = guard(async () => { const r = await api("/api/undo?user=" + encodeURIComponent($("user").value.trim()), {}); sel = r.file; await openMol(r.mol, true); await loadState(); if (bigOpen) drawBig(); toast(r.count > 1 ? `${r.count}ファイルを元に戻しました` : "元に戻しました"); });
$("btnUndo").onclick = undo;

document.addEventListener("keydown", e => {
  if (document.querySelector("dialog[open]") || !$("busy").hidden || /INPUT|SELECT|TEXTAREA/.test(e.target.tagName) && e.target.type !== "checkbox") return;
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") { e.preventDefault(); return undo(); }
  if (e.ctrlKey || e.metaKey || e.altKey || e.repeat && /^(Enter|n)$/i.test(e.key)) return;
  if (e.key === "Escape") return firstClick ? refresh() : bigOpen && closeBig();
  if (!mol || mode === "all") return;
  const step = {ArrowRight: 1, ArrowLeft: -1}[e.key], ud = {ArrowDown: 1, ArrowUp: -1}[e.key];
  if (e.key === "Enter") { e.preventDefault(); approveNext(); }
  else if (e.key.toLowerCase() === "n") edit("none");
  else if (step) { e.preventDefault(); const fs = sorted(), f = fs[fs.findIndex(f => f.file === sel) + step]; if (f) { if (bigOpen) { sel = f.file; drawBig(); } else { refresh(); select(f.file); $("view").querySelector(".sel")?.scrollIntoView({block: "nearest"}); } } }
  else if (ud) { e.preventDefault(); const ms = shown(), m = ms[ms.findIndex(m => m.id === molId) + ud]; if (m) guard(openMol)(m.id).then(() => bigOpen && drawBig()); }
});

// ---- 表示の設定 ----
document.querySelectorAll("#modes button").forEach(b => b.onclick = () => { if (b.dataset.m === "all" && sel) $("fileSel").value = sel; setMode(b.dataset.m); });
document.querySelectorAll("#clickMode button").forEach(b => b.onclick = () => { clickMode = b.dataset.c; document.querySelectorAll("#clickMode button").forEach(x => x.classList.toggle("on", x === b)); });
document.querySelectorAll("#scopeMode button").forEach(b => b.onclick = () => { allFiles = b.dataset.s === "all"; document.querySelectorAll("#scopeMode button").forEach(x => x.classList.toggle("on", x === b)); render(); });
["cols", "order", "subMode", "sameY", "fullX", "fileSel", "norm"].forEach(i => $(i).onchange = e => { render(); e.target.blur(); });
let rz; addEventListener("resize", () => { clearTimeout(rz); rz = setTimeout(() => { render(); if (bigOpen) drawBig(); }, 120); });
$("user").value = localStorage.getItem("mrm_user") || ""; $("user").onchange = () => localStorage.setItem("mrm_user", $("user").value);
document.addEventListener("click", e => { if (!e.target.closest("#exp") || e.target.closest(".menu a")) $("exp").open = false; });

// ---- 読み込み ----
async function waitJob(reset) {
  $("busy").hidden = false;
  for (;;) {
    const j = await api("/api/progress"); $("busyText").textContent = j.text + (j.total ? `（${j.done} / ${j.total}）` : ""); $("busyBar").max = j.total || 1; $("busyBar").value = j.done;
    if (!j.running) { $("busy").hidden = true; if (j.error) toast(j.error, true); break; }
    await new Promise(r => setTimeout(r, 400));
  }
  if (reset) { sel = molId = mol = allX = null; }
  await loadState();
  if (st.molecules.length) await openMol(molId || st.molecules[0].id, !reset); else render();
}
$("btnImport").onclick = () => $("dlgImport").showModal();
$("doImport").onclick = guard(async e => {
  const fs = $("fMzml").files, l = $("fList").files[0];
  if (!fs.length || !l) { e.preventDefault(); return toast("波形データと分子リストの両方を選んでください", true); }
  const d = new FormData(); for (const f of fs) d.append("files", f); d.append("mol_list", l);
  $("busyText").textContent = "ファイルを送っています"; $("busyBar").removeAttribute("value"); $("busy").hidden = false;
  try { await api("/api/import", d); } catch (x) { $("busy").hidden = true; throw x; }
  await waitJob(true);
});
$("doDemo").onclick = guard(async () => { await api("/api/demo", {}); await waitJob(true); });

// ---- パラメーター ----
const PARAMS = [["検出", [["rt_window", "探す範囲：登録RT ±分", .05], ["common_tol", "共通RTとみなす幅 ±分", .01], ["min_sn", "最小のS/N比", 1], ["smooth_points", "平滑化の幅（点）", 1], ["edge_fraction", "ピーク端の高さ（頂点比）", .005]]],
  ["ピークが2本あるとき", [["max_peaks", "取るピークの最大数", 1], ["split_depth", "2本に分ける谷の深さ", .05], ["second_ratio", "2本目の最小の高さ（主ピーク比）", .05], ["common_fraction", "2本目が必要なファイル割合", .1]]],
  ["要確認にする条件", [["flag_sn", "S/N比がこれ未満", 1], ["flag_rt", "共通RTからのずれ（分）", .01], ["flag_shape", "ガウス一致度がこれ未満", .05], ["flag_overlap", "谷の高さがこれを超える", .05]]]];
let defs = {};
$("btnParams").onclick = guard(async () => {
  if (!mol) return toast("先にファイルを読み込んでください", true);
  const r = await api("/api/params?mol=" + molId); defs = r.defaults;
  $("pf").innerHTML = PARAMS.map(([h, ps]) => `<h3>${h}</h3>` + ps.map(([k, l, s]) => `<label>${l}<input type="number" id="p_${k}" step="any" data-s="${s}" min="${r.limits[k][0]}" max="${r.limits[k][1]}" value="${r.values[k]}"></label>`).join("")).join("");
  $("pMol").textContent = `「${mol.name}」だけに適用`; $("dlgParams").showModal();
});
$("pDef").onclick = () => Object.entries(defs).forEach(([k, v]) => $("p_" + k).value = v);
const apply = all => guard(async e => {
  if (!$("dlgParams").querySelector("form").checkValidity()) return;       // 範囲外ならブラウザが知らせる
  e.preventDefault(); const values = {}; for (const [, ps] of PARAMS) for (const [k] of ps) { if ($("p_" + k).value === "") return toast("空欄があります", true); values[k] = +$("p_" + k).value; }
  await api("/api/params", {values, mol: all ? null : molId, keep_manual: $("keep").checked}); $("dlgParams").close();
  if (all) await waitJob(false); else { await openMol(molId, true); await loadState(); } toast("検出し直しました");
});
$("pMol").onclick = apply(false); $("pAll").onclick = apply(true);

guard(async () => { const j = await api("/api/progress"); if (j.running) return waitJob(true); await loadState(); if (st.molecules.length) await openMol(st.molecules[0].id); else render(); })();

// 画面の動き。外部のライブラリは使わず、波形はcanvasに直接描く
const $ = id => document.getElementById(id);
const NAVY = "#17365d", RED = "#9b2335", GREEN = "#3f7d63", FILL = ["rgba(91,123,163,.38)", "rgba(155,120,60,.38)", "rgba(80,130,110,.38)"], SUB = ["#c9a86a", "#86b3a0", "#b59ac0", "#a9b0b8"];
let st = {files: [], molecules: []}, mol = null, molId = null, sel = null, mode = "grid", clickMode = "redetect", allFiles = false, bigOpen = false;
let shiftMode = false, backToRt = false, allX = null, firstClick = null, loadNo = 0, tm = 0, sending = false;
const esc = s => String(s).replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";");
const fmt = v => v >= 1e5 ? v.toExponential(2) : v.toFixed(v < 100 ? 1 : 0);

// ---- サーバーとのやりとり ----
async function api(url, body) {
  const opt = body === undefined ? {} : body instanceof FormData ? {method: "POST", body}
    : {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)};
  const r = await fetch(url, opt), j = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(Error(typeof j.detail === "string" ? j.detail : "処理できませんでした（" + r.status + "）"), {status: r.status});
  return j;
}
function toast(text, err) { $("toast").textContent = text; $("toast").className = "on" + (err ? " err" : ""); clearTimeout(tm); tm = setTimeout(() => $("toast").className = "", err ? 5000 : 1800); }
const guard = f => async (...a) => { try { return await f(...a); } catch (e) { toast(e.message, true); } };

// ---- 左の分子一覧 ----
async function loadState() {
  st = await api("/api/state");
  showFolder(); $("cols").value = st.cols;
  $("ver").textContent = "v" + st.version; $("folder").textContent = st.folder;
  const bad = st.files.filter(f => f.error);
  $("fileSel").innerHTML = st.files.map(f => `<option value="${f.id}">${esc(f.name)}</option>`).join("");
  if (sel) $("fileSel").value = sel;
  if (bad.length) toast(`読めないファイルが${bad.length}件：${bad[0].name}（${bad[0].error}）`, true);
  drawList();
}
const shown = () => st.molecules.filter(m => m.name.toLowerCase().includes($("search").value.trim().toLowerCase()) && (!$("todoOnly").checked || m.todo && !m.rejected || m.id === molId) && (!$("hideRej").checked || !m.rejected || m.id === molId));
function drawList() {
  $("mols").innerHTML = shown().map(m => `<li data-id="${m.id}" class="${m.id === molId ? "on" : ""}${m.rejected ? " rej" : ""}" title="${m.rejected ? "【不採用】" : ""}${esc(m.name)}  Q1 ${m.q1} / Q3 ${m.q3}"><span>${esc(m.name)}${m.own ? " *" : ""}</span><span class="e" title="修正済み">${m.edited || ""}</span><span class="n" title="要確認">${m.todo || ""}</span></li>`).join("");
  const n = st.molecules.reduce((a, m) => a + (m.rejected ? 0 : m.todo), 0), no = st.molecules.filter(m => m.rejected).length;
  $("summary").textContent = `${st.molecules.length}分子${no ? `（うち不採用 ${no}）` : ""} × ${st.files.length}ファイル / 要確認 ${n}${st.rt_correct?.on ? ` / RT補正オン${st.rt_correct.only ? `（${st.rt_correct.only}分子を除く）` : ""}` : st.rt_correct?.only ? ` / RT補正 ${st.rt_correct.only}分子だけ` : ""}${st.project?.name ? " / " + st.project.name : ""}`;
}
$("mols").onclick = e => { const li = e.target.closest("li"); if (li) openMol(+li.dataset.id); };
$("search").oninput = $("todoOnly").onchange = $("hideRej").onchange = drawList;

// ---- 不採用：分子ごとの印。面積表などから外すだけで、波形と結果は消さない ----
const isRejected = id => !!st.molecules.find(m => m.id === id)?.rejected;
async function reject(ids, on) {
  await api("/api/reject", {mols: ids, on}); await loadState(); if (mol) render();
  const std = on && st.molecules.filter(m => ids.includes(m.id) && m.standard).map(m => m.name);
  toast(on ? `不採用にしました${std.length ? `。${std.join("、")} は内部標準なので、面積比の計算には使い続けます` : ""}` : "採用に戻しました");
}
const toggleReject = guard(async () => { if (molId) await reject([molId], !isRejected(molId)); });
$("title").onclick = e => { if (e.target.id === "btnReject") toggleReject(); if (e.target.id === "btnReset") resetMol(); };
const resetMol = guard(async () => {
  const r = await api("/api/reset", {mol: molId, user: $("user").value.trim()});
  await Promise.all([openMol(molId, true), loadState()]); toast(`${r.changed}件を自動検出に戻しました。「元に戻す」で復元できます`);
});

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
const isEdited = f => f.status !== "auto";           // 人が修正した（ピークなしにした場合も含む）
const sorted = () => { if ($("order").value === "type") return [...mol.files].sort((a, b) => byType(typeOf(a.file), typeOf(b.file))); const by = {flag: isFlag, edited: isEdited}[$("order").value]; return by ? [...mol.files].sort((a, b) => by(b) - by(a)) : mol.files; };

// ---- 波形を描く ----
function setup(c) {
  const d = devicePixelRatio || 1, w = c.clientWidth, h = c.clientHeight, g = c.getContext("2d");
  c.width = w * d; c.height = h * d; g.setTransform(d, 0, 0, d, 0, 0); g.clearRect(0, 0, w, h);
  return [g, w, h];
}
function xRange(files) {
  // 分子の表示設定があれば、それを優先する。RTのずれを直すときは、いつも全時間を出す
  const v = shiftMode ? {x: 1} : mol.view ?? {x: $("fullX").checked ? 1 : 0};
  if (v.x === 0) return [mol.range[0] - .1, mol.range[1] + .1];
  if (v.x === 2) return [v.a, v.b];
  if (v.x === 3) { const r = (mol.slots.find(k => k.main) ?? {rt: mol.rt}).rt; return [r - v.w, r + v.w]; }
  const t = files.filter(f => f.t.length);
  return t.length ? [Math.min(...t.map(f => f.t[0])), Math.max(...t.map(f => f.t.at(-1)))] : mol.range;
}
const fixedY = () => mol.view?.y === 2 ? mol.view.ymax : 0;            // 縦軸の上限を決めてあれば、その値
const sameY = () => mol.view ? mol.view.y === 0 : $("sameY").checked;
function yMax(files, [a, b]) { let m = 1; for (const f of files) for (let i = 0; i < f.t.length; i++) if (f.t[i] >= a && f.t[i] <= b && f.y[i] > m) m = f.y[i]; return m; }
function axes(g, w, h, [a, b], ym, big) {
  // 列を増やして細くなったら、目盛りの数字を省いて波形の幅を確保する
  const slim = !big && w < 130, L = big ? 62 : slim ? 4 : 40, B = big ? 26 : slim ? 4 : 16, T = big ? 22 : 12, R = slim ? 2 : 6;
  const s = {L, B, T, R, w, h, a, b, x: v => L + (v - a) / (b - a) * (w - L - R), y: v => h - B - Math.max(v, 0) / ym * (h - B - T), inv: p => a + (p - L) / (w - L - R) * (b - a)};
  g.strokeStyle = "#aab6c5"; g.lineWidth = 1; g.beginPath(); g.moveTo(L, T); g.lineTo(L, h - B); g.lineTo(w - R, h - B); g.stroke();
  if (slim) return s;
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
  const [g, w, h] = setup(c), xr = xRange([f]), subs = subLines(f, xr), s = axes(g, w, h, xr, fixedY() || (ym || yMax([f, ...subs], xr)) * 1.05, big);
  c.scale = s;
  mol.slots.forEach(k => { const x = s.x(k.rt + (f.shift || 0)); g.setLineDash([3, 3]); g.strokeStyle = "#aab6c5"; g.beginPath(); g.moveTo(x, s.T); g.lineTo(x, h - s.B); g.stroke(); g.setLineDash([]); });
  drawSubs(g, s, subs, big ? 1.4 : 1);
  f.peaks.forEach(p => area(g, s, f.t, f.y, p, FILL[(p.slot - 1) % 3]));
  line(g, s, f.t, f.y, NAVY, big ? 1.6 : 1.1);
  const mid = v => Math.min(w - 15, Math.max(15, v));           // 細いときも、RTの数字が端で切れないようにする
  g.fillStyle = NAVY; g.textAlign = "center"; g.font = (big ? 13 : 10) + "px system-ui";
  f.peaks.forEach(p => { if (p.rt > xr[0] && p.rt < xr[1]) g.fillText((mol.slots.length > 1 || f.peaks.length > 1 ? "P" + p.slot + " " : "") + p.rt.toFixed(2), mid(s.x(p.rt)), Math.max(big ? 14 : 9, s.y(p.split === "gauss" ? baseAt(p, p.rt) + p.height : f.y.reduce((m, v, i) => f.t[i] >= p.start && f.t[i] <= p.end ? Math.max(m, v) : m, 0)) - 4)); });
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
  mode = m; $("typeKey").innerHTML = ""; document.querySelectorAll("#modes button").forEach(b => b.classList.toggle("on", b.dataset.m === m));
  $("gridTools").hidden = $("clickMode").hidden = $("scopeMode").hidden = m !== "grid"; $("rangeTool").hidden = m === "all"; $("subTool").hidden = m === "all" || !mol?.subs.length; $("allTools").hidden = m !== "all";
  render(true);
}
function render(top) {
  if (!st.files.length) { $("title").textContent = $("help").textContent = ""; $("view").innerHTML = '<div class="empty">「クロマトグラム読み込み」から、波形データと分子リストを選んでください。練習用データでも試せます。<br>前に保存した作業は、「ファイル」から開けます。</div>'; return; }
  if (mode === "all") return drawAll();
  if (!mol) return;
  $("subTool").hidden = !mol.subs.length;
  $("title").innerHTML = `<div>${esc(mol.name)}<small>${mol.subs.length ? "メイン " : ""}Q1 ${mol.q1} / Q3 ${mol.q3}　登録RT ${mol.rt}　共通RT ${mol.slots.map(s => s.rt.toFixed(2) + (s.others?.length ? `（選ばなかった候補 ${s.others.map(r => r.toFixed(2)).join("、")}）` : "")).join("、") || "なし"}${mol.subs.map((u, i) => `　<i class="key" style="background:${SUB[i % SUB.length]}"></i>確認 ${u[0]} / ${u[1]}`).join("")}</small>${isRejected(molId) ? '<span class="rejmark">不採用</span>' : ""}</div><div class="acts"><button id="btnReject" title="X キーでも切り替えられます">${isRejected(molId) ? "採用に戻す" : "不採用にする"}</button>${mol.files.some(isEdited) ? `<button id="btnReset" title="この分子の修正を全部、自動検出に戻します。「元に戻す」1回で復元できます">修正をリセット（${mol.files.filter(isEdited).length}件）</button>` : ""}</div>`;
  $("view").className = isRejected(molId) ? "rej" : "";
  // 表示設定がある分子では、上のチェックは効かないので、そのことが分かるようにする
  [$("sameY"), $("fullX")].forEach(b => { b.disabled = !!mol.view; const l = b.closest("label"); l.classList.toggle("fixed", !!mol.view); l.title = mol.view ? "「クロマト表示設定」で決めた表示を使っています" : ""; });
  $("btnView").textContent = "クロマト表示設定" + (mol.view ? " ●" : "");
  mode === "grid" ? drawGrid(top) : drawOverlay();
}
function drawGrid(top) {
  $("help").textContent = "波形の上で左端と右端をクリック（またはドラッグ）すると、" + (allFiles ? "この分子の全ファイルを同じ幅でやり直します（手で直した結果も置き換わります。元に戻せます）。" : "そのファイルだけやり直します。") + "ダブルクリックで拡大。";
  const y0 = top ? 0 : $("view").scrollTop, fs = sorted(), xa = xRange(mol.files), ym = sameY() ? yMax(mol.files.flatMap(f => [f, ...subLines(f, xa)]), xa) : 0;
  // 細いときは、サンプルを見分けやすい名前の末尾を残す
  const each = Math.max(48, $("view").clientWidth / $("cols").value - 5), slim = each < 130, room = Math.max(4, Math.floor((each - 14) / 7)), short = n => slim && n.length > room ? "…" + n.slice(-room) : n;
  // 種類が付いていれば色の見方を出す。種類順のときは、種類の変わり目に見出しを入れる
  const used = TYPES.filter(t => mol.files.some(f => typeOf(f.file) === t)), heads = $("order").value === "type" && used.length > 1;
  $("typeKey").innerHTML = used.length > 1 || used[0] !== "Sample" ? used.map(t => `<i style="${tint(t)}"></i>${t} ${mol.files.filter(f => typeOf(f.file) === t).length}`).join("") : "";
  const head = (f, i) => { const t = typeOf(f.file); return heads && (!i || typeOf(fs[i - 1].file) !== t) ? `<div class="typeHead" style="${tint(t)}">${t}（${fs.filter(x => typeOf(x.file) === t).length}）</div>` : ""; };
  $("view").innerHTML = `<div class="grid${slim ? " slim" : ""}" style="grid-template-columns:repeat(${$("cols").value},minmax(${slim ? 48 : 0}px,1fr))">` + fs.map((f, i) =>
    `${head(f, i)}<div class="panel${isFlag(f) ? " flag" : ""}${isEdited(f) ? " edited" : ""}${f.file === sel ? " sel" : ""}" data-f="${f.file}" data-t="${typeOf(f.file)}" style="${tint(typeOf(f.file))}"><div class="ph"><b title="${esc(f.name)}（${typeOf(f.file)}）">${esc(short(f.name))}</b>${slim || !f.approved ? "" : "<span>✓</span>"}</div><canvas></canvas><div class="why" title="${esc([state(f), why(f)].filter(Boolean).join("　"))}"><span>${esc(why(f))}</span>${isEdited(f) ? `<i>${slim ? "修正" : "修正済み"}</i>` : ""}</div></div>`).join("") + "</div>";
  $("view").querySelectorAll(".panel").forEach(p => { const c = p.querySelector("canvas"), f = byFile(+p.dataset.f); plot(c, f, ym); bindRange(c, f, () => plot(c, f, ym)); });
  $("view").scrollTop = y0;
  if (top) $("view").querySelector(".sel")?.scrollIntoView({block: "nearest"});
}
const state = f => ({manual: "修正済み", none: "なし", auto: ""}[f.status] + (f.approved ? " ✓" : "")).trim();
const byFile = id => mol.files.find(f => f.file === id);
const why = f => isFlag(f) ? f.flags.join("・") : f.peaks.length ? "面積 " + f.peaks.map(p => fmt(p.area)).join(" / ") : "ピークなし";
function drawOverlay() {
  $("help").textContent = "全ファイルを重ねています。緑は修正済み、赤は要確認。線に近づけるとファイル名が出ます。クリックすると、そのファイルを拡大します。";
  $("view").innerHTML = "<canvas></canvas>";
  const c = $("view").firstChild; let hot = null;
  const draw = () => {
    const [g, w, h] = setup(c), xr = xRange(mol.files), s = c.scale = axes(g, w, h, xr, fixedY() || yMax(mol.files, xr) * 1.05, true);
    mol.files.forEach(f => line(g, s, f.t, f.y, isEdited(f) ? "rgba(63,125,99,.75)" : isFlag(f) ? "rgba(155,35,53,.45)" : "rgba(23,54,93,.35)"));
    if (hot) { drawSubs(g, s, subLines(hot, xr), 1.6); hot.peaks.forEach(p => area(g, s, hot.t, hot.y, p, FILL[(p.slot - 1) % 3])); line(g, s, hot.t, hot.y, "#000", 2.2); }
  };
  draw();
  c.onmousemove = e => {
    const r = c.getBoundingClientRect(), s = c.scale, t = s.inv(e.clientX - r.left), py = e.clientY - r.top; let best = 14, f0 = null;
    for (const f of mol.files) { if (!f.t.length || t < f.t[0] || t > f.t.at(-1)) continue; const i = Math.min(f.t.length - 1, near(f.t, t)), d = Math.abs(s.y(f.y[i]) - py); if (d < best) { best = d; f0 = f; } }
    if (f0 !== hot) { hot = f0; draw(); } tip(e, f0 && f0.name + (isEdited(f0) ? "［修正済み］" : "") + (isFlag(f0) ? "（" + f0.flags.join("・") + "）" : ""));
  };
  c.onmouseleave = () => { hot = null; tip(); draw(); };
  c.onclick = () => { if (hot) { sel = hot.file; tip(); openBig(); } };
}
function near(t, v) { let a = 0, b = t.length - 1; while (b - a > 1) { const m = (a + b) >> 1; t[m] < v ? a = m : b = m; } return v - t[a] < t[b] - v ? a : b; }
function tip(e, text) { const d = $("tip"); d.style.display = text ? "block" : "none"; if (text) { d.textContent = text; d.style.left = Math.min(e.clientX + 14, innerWidth - 260) + "px"; d.style.top = e.clientY + 14 + "px"; } }
const drawAll = guard(async () => {
  $("view").className = "";
  const fid = +$("fileSel").value, no = ++loadNo, d = await api("/api/overview/" + fid);
  if (no !== loadNo || mode !== "all") return;
  $("title").innerHTML = `${esc(st.files.find(f => f.id === fid).name)}<small>検出したピークのある ${d.length}分子${st.molecules.some(m => m.rejected) ? "（不採用を除く）" : ""}</small>`;
  $("help").textContent = "1ファイルの全ピークを並べています。赤は要確認、緑は修正済み。ドラッグで拡大、ダブルクリックで全体に戻ります。クリックするとその分子を開きます。";
  $("view").innerHTML = "<canvas></canvas>";
  if (!d.length) { $("view").innerHTML = '<div class="empty">検出したピークがありません</div>'; return; }
  const c = $("view").firstChild, whole = [Math.min(...d.map(m => m.t[0])) - .2, Math.max(...d.map(m => m.t.at(-1))) + .2]; let hot = null, xr = allX || whole, from = null, dragged = false, wait = 0;
  d.forEach(m => m.max = $("norm").checked ? m.y.reduce((a, b) => Math.max(a, b), 1) : 1);
  const ym = $("norm").checked ? 1 : Math.max(...d.map(m => m.y.reduce((a, b) => Math.max(a, b), 1)));
  const draw = () => {
    const [g, w, h] = setup(c), s = c.scale = axes(g, w, h, xr, ym * 1.08, true), vis = d.filter(m => m.t.at(-1) > xr[0] && m.t[0] < xr[1]);
    [...vis.filter(m => m !== hot), ...(hot ? [hot] : [])].forEach(m => { const y = m.y.map(v => v / m.max), col = m === hot ? "#000" : m.edited ? GREEN : m.flag ? RED : NAVY;
      m.peaks.forEach(p => area(g, s, m.t, y, {...p, base_start: p.base_start / m.max, base_end: p.base_end / m.max, height: p.height / m.max, other_height: p.other_height / m.max}, m.edited ? "rgba(63,125,99,.3)" : m.flag ? "rgba(155,35,53,.22)" : FILL[0])); line(g, s, m.t, y, col, m === hot ? 2.2 : 1); });
    if (vis.length <= 40) { g.fillStyle = NAVY; g.font = "11px system-ui"; g.textAlign = "left"; vis.forEach(m => { const p = m.peaks.reduce((a, b) => a.height > b.height ? a : b); if (p.rt < xr[0] || p.rt > xr[1]) return; g.save(); g.translate(s.x(p.rt) + 4, s.h - s.B - 4); g.rotate(-Math.PI / 2); g.fillText(m.name.slice(0, 24), 6, 0); g.restore(); }); }
  };
  draw();
  c.onmousemove = e => {
    const r = c.getBoundingClientRect(), s = c.scale, t = s.inv(e.clientX - r.left), py = e.clientY - r.top; let best = 1e9, m0 = null;
    if (from !== null && Math.abs(s.x(from) - s.x(t)) > 5) { dragged = true; hot = null; tip(); draw(); const g = c.getContext("2d"), x = s.x(Math.min(from, t)); g.fillStyle = "rgba(91,123,163,.25)"; g.fillRect(x, 0, Math.abs(s.x(from) - s.x(t)), s.h - s.B); return; }
    for (const m of d) if (t >= m.t[0] && t <= m.t.at(-1)) { const q = Math.abs(s.y(m.y[near(m.t, t)] / m.max) - py); if (q < best) { best = q; m0 = m; } }
    if (m0 !== hot) { hot = m0; draw(); } tip(e, m0 && m0.name + (m0.edited ? "［修正済み］" : "") + "　" + m0.peaks.map(p => "RT " + p.rt.toFixed(2) + " 面積 " + fmt(p.area)).join(" / "));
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
// RTのずれを直すモード：正しいピークの頂点をクリックすると、その1つの波形だけ、ずれを記録して取り直す
function setShift(on) { shiftMode = on; $("bigShift").classList.toggle("on", on); $("bigShift").textContent = on ? "やめる（R）" : "RTのずれを直す（R）"; if (bigOpen) drawBig(); }
$("bigShift").onclick = () => setShift(!shiftMode);
function bindShift(c, f, redraw) {
  const at = e => { const s = c.scale, x = Math.min(s.w - s.R, Math.max(s.L, e.clientX - c.getBoundingClientRect().left)); return s.inv(x); };
  const base = (mol.slots.find(k => k.main) ?? {rt: mol.rt}).rt;
  c.onpointermove = e => {
    const t = at(e); redraw(); const s = c.scale, g = c.getContext("2d"), x = s.x(t); g.strokeStyle = RED; g.lineWidth = 1.5; g.beginPath(); g.moveTo(x, s.T); g.lineTo(x, s.h - s.B); g.stroke();
    g.fillStyle = RED; g.font = "13px system-ui"; g.textAlign = x > s.w - 190 ? "right" : "left"; g.fillText(`${t.toFixed(3)}（${signed(t - base)} 分）`, x + (g.textAlign === "left" ? 6 : -6), s.T + 12);
  };
  c.onpointerleave = redraw; c.onpointerdown = c.onpointercancel = c.ondblclick = null;
  c.onpointerup = async e => { if (e.button) return; const t = at(e), was = f.shift; await edit("shift", t); const now = byFile(f.file); if (now.manual_shift && now.shift !== was) { setShift(false); toast(`RTのずれを ${signed(now.shift)} 分として、ピークを取り直しました`); if (backToRt) closeBig(); } };
}
function openBig() { bigOpen = true; $("big").hidden = false; drawBig(); }
function closeBig() { bigOpen = false; shiftMode = false; $("bigShift").classList.remove("on"); $("bigShift").textContent = "RTのずれを直す（R）"; $("big").hidden = true; firstClick = null; render(); if (backToRt) { backToRt = false; $("btnRt").onclick(); } }
function drawBig() {
  const f = byFile(sel), c = $("bigCanvas"); firstClick = null; $("big").className = isEdited(f) ? "edited" : "";
  $("bigHead").innerHTML = `<b>${esc(mol.name)}　<span id="bigName" style="${tint(typeOf(f.file))}">${esc(f.name)}</span></b>　${esc(isFlag(f) ? "要確認：" + f.flags.join("・") : f.approved ? "確認済み" : "")}${allFiles ? "　<b>幅を選ぶと全ファイルに適用</b>" : ""}<br>` + (f.peaks.map(p => `P${p.slot}　RT ${p.rt.toFixed(3)}　面積 ${fmt(p.area)}　S/N ${p.sn.toFixed(0)}　ガウス一致度 ${p.shape.toFixed(2)}${p.split === "gauss" ? `　（重なった相手 RT ${p.other_rt.toFixed(3)} を差し引き）` : ""}`).join("<br>") || "ピークなし");
  const d = () => plot(c, f, 0, true); d(); c.onpointerleave = null;
  $("bigHint").className = "note" + (shiftMode ? " on" : ""); $("bigHint").textContent = shiftMode ? "正しいピークの頂点の近くをクリックしてください。変わるのは、このサンプルだけです。" + (backToRt ? "直すか「閉じる」を押すと、RT確認に戻ります。" : "") : f.manual_shift ? `RTのずれを修正済み（${signed(f.shift)} 分）。点線は、このサンプルでピークがあるはずの位置です。` : "";
  shiftMode ? bindShift(c, f, d) : bindRange(c, f, d);
}
$("bigClose").onclick = closeBig;
document.querySelectorAll("#big [data-a]").forEach(b => b.onclick = () => b.dataset.a === "approve" ? approveNext() : edit(b.dataset.a));

// 承認して、次の要確認へ進む
const approveNext = guard(async () => {
  if (!mol || sending) return; await edit("approve");
  const next = !isRejected(molId) && sorted().find(isFlag);
  if (next) { sel = next.file; if (bigOpen) drawBig(); else { select(sel); $("view").querySelector(".sel")?.scrollIntoView({block: "nearest"}); } return; }
  const ms = shown(), i = ms.findIndex(m => m.id === molId), m = [...ms.slice(i + 1), ...ms.slice(0, i)].find(m => m.todo && !m.rejected);
  if (m) { await openMol(m.id); if (bigOpen) drawBig(); } else toast("要確認のピークはすべて終わりました");
});
const undo = guard(async () => { const r = await api("/api/undo?user=" + encodeURIComponent($("user").value.trim()), {}); sel = r.file; await openMol(r.mol, true); await loadState(); if (bigOpen) drawBig(); toast(r.count > 1 ? `${r.count}ファイルを元に戻しました` : "元に戻しました"); });
$("btnUndo").onclick = undo;

document.addEventListener("keydown", e => {
  if (document.querySelector("dialog[open]") || !$("busy").hidden || /INPUT|SELECT|TEXTAREA/.test(e.target.tagName) && e.target.type !== "checkbox") return;
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") { e.preventDefault(); return undo(); }
  if (e.ctrlKey || e.metaKey || e.altKey || e.repeat && /^(Enter|n|x|r)$/i.test(e.key)) return;
  if (e.key === "Escape" && shiftMode) return setShift(false);
  if (e.key === "Escape") return firstClick ? refresh() : bigOpen && closeBig();
  if (!mol || mode === "all") return;
  const step = {ArrowRight: 1, ArrowLeft: -1}[e.key], ud = {ArrowDown: 1, ArrowUp: -1}[e.key];
  if (e.key === "Enter") { e.preventDefault(); approveNext(); }
  else if (e.key.toLowerCase() === "n") edit("none");
  else if (e.key.toLowerCase() === "x") toggleReject();
  else if (e.key.toLowerCase() === "r" && bigOpen) setShift(!shiftMode);
  else if (step) { e.preventDefault(); const fs = sorted(), f = fs[fs.findIndex(f => f.file === sel) + step]; if (f) { if (bigOpen) { sel = f.file; drawBig(); } else { refresh(); select(f.file); $("view").querySelector(".sel")?.scrollIntoView({block: "nearest"}); } } }
  else if (ud) { e.preventDefault(); const ms = shown(), m = ms[ms.findIndex(m => m.id === molId) + ud]; if (m) guard(openMol)(m.id).then(() => bigOpen && drawBig()); }
});

// ---- 表示の設定 ----
document.querySelectorAll("#modes button").forEach(b => b.onclick = () => { if (b.dataset.m === "all" && sel) $("fileSel").value = sel; setMode(b.dataset.m); });
document.querySelectorAll("#clickMode button").forEach(b => b.onclick = () => { clickMode = b.dataset.c; document.querySelectorAll("#clickMode button").forEach(x => x.classList.toggle("on", x === b)); });
document.querySelectorAll("#scopeMode button").forEach(b => b.onclick = () => { allFiles = b.dataset.s === "all"; document.querySelectorAll("#scopeMode button").forEach(x => x.classList.toggle("on", x === b)); render(); });
$("cols").onchange = guard(async e => { st.cols = +$("cols").value; render(); e.target.blur(); await api("/api/cols", {cols: st.cols}); });
["order", "subMode", "sameY", "fullX", "fileSel", "norm"].forEach(i => $(i).onchange = e => { render(); e.target.blur(); });
let rz; addEventListener("resize", () => { clearTimeout(rz); rz = setTimeout(() => { render(); if (bigOpen) drawBig(); if ($("dlgRt").open) drawRt(); if ($("dlgMap").open) drawMap(); }, 120); });
$("user").value = localStorage.getItem("mrm_user") || ""; $("user").onchange = () => localStorage.setItem("mrm_user", $("user").value);
document.addEventListener("click", e => { if (!e.target.closest("#exp") || e.target.closest(".menu a")) $("exp").open = false; });

// ---- サンプル順 ----
const TYPES = ["Blank", "Standard", "QC", "Sample", "Others"];
const typeOf = id => st.files.find(f => f.id === id)?.type ?? "Sample", tint = t => `--t:var(--t-${t})`;
const byType = (a, b) => TYPES.indexOf(a) - TYPES.indexOf(b);
$("oKind").innerHTML = TYPES.map(t => `<option>${t}`).join("");
let orderIds = [], orderTypes = {};
function drawOrder() {
  const name = Object.fromEntries(st.files.map(f => [f.id, f.name]));
  $("oNote").textContent = TYPES.map(t => `${t} ${orderIds.filter(i => orderTypes[i] === t).length}`).join("　");
  $("orderList").innerHTML = orderIds.map((id, i) => `<li draggable="true" data-i="${i}" style="${tint(orderTypes[id])}"><input type="number" min="1" max="${orderIds.length}" value="${i + 1}" aria-label="${esc(name[id])} の順番"><span>${esc(name[id])}</span><select aria-label="${esc(name[id])} の種類">${TYPES.map(t => `<option${t === orderTypes[id] ? " selected" : ""}>${t}`).join("")}</select></li>`).join("");
}
function moveOrder(from, to) { const y = $("orderList").scrollTop; orderIds.splice(to, 0, ...orderIds.splice(from, 1)); drawOrder(); $("orderList").scrollTop = y; }
$("btnOrder").onclick = () => {
  if (!st.files.length) return toast("先にクロマトグラムを読み込むか、ファイルを開いてください", true);
  orderIds = st.files.map(f => f.id); orderTypes = Object.fromEntries(st.files.map(f => [f.id, f.type])); drawOrder(); $("dlgOrder").showModal();
};
$("oName").onclick = () => { const n = Object.fromEntries(st.files.map(f => [f.id, f.name])); orderIds.sort((a, b) => n[a].localeCompare(n[b], "ja", {numeric: true})); drawOrder(); };
$("oType").onclick = () => { orderIds = [...orderIds].sort((a, b) => byType(orderTypes[a], orderTypes[b])); drawOrder(); };
$("oSet").onclick = () => {
  const q = $("oFind").value.trim().toLowerCase(), hit = q ? st.files.filter(f => f.name.toLowerCase().includes(q)) : [];
  hit.forEach(f => orderTypes[f.id] = $("oKind").value); drawOrder(); $("oNote").textContent = q ? `${hit.length}件を ${$("oKind").value} にしました。` + $("oNote").textContent : "名前に含まれる文字を入れてください";
};
// 名前から推定：単語として含まれるときだけ付ける（local の cal などに反応しないように）
const word = w => new RegExp(`(^|[^a-z])(${w})([^a-z]|$)`, "i");
const GUESS = [["Blank", [/blank|ブランク/i, word("blk|bl")]], ["QC", [word("qc")]], ["Standard", [/standard|calib|検量|標準/i, word("std|stds|cal")]]];
$("oGuess").onclick = () => {
  const hit = st.files.map(f => [f.id, GUESS.find(([, rs]) => rs.some(r => r.test(f.name)))?.[0]]).filter(x => x[1]);
  hit.forEach(([id, t]) => orderTypes[id] = t); drawOrder(); $("oNote").textContent = (hit.length ? `${hit.length}件を名前から付けました。正しいか確かめてください。` : "名前から分かるものはありませんでした。") + $("oNote").textContent;
};
$("oRead").onclick = () => { orderIds.sort((a, b) => a - b); drawOrder(); };
$("oRev").onclick = () => { orderIds.reverse(); drawOrder(); };
$("oClose").onclick = () => $("dlgOrder").close();
$("oSave").onclick = guard(async () => {
  await api("/api/order", {files: orderIds, types: orderTypes}); $("dlgOrder").close();
  await loadState(); if (molId) await openMol(molId, true); toast("サンプルの順番と種類を保存しました");
});
$("orderList").onchange = e => { if (e.target.tagName === "SELECT") { const y = $("orderList").scrollTop; orderTypes[orderIds[+e.target.closest("li").dataset.i]] = e.target.value; drawOrder(); $("orderList").scrollTop = y; return; } const n = Math.round(+e.target.value), i = +e.target.closest("li").dataset.i; if (n) moveOrder(i, Math.min(orderIds.length, Math.max(1, n)) - 1); else drawOrder(); };
let dragFrom = null;
const overLi = e => e.target.closest("#orderList li");
$("orderList").ondragstart = e => { dragFrom = +overLi(e).dataset.i; overLi(e).classList.add("drag"); e.dataTransfer.effectAllowed = "move"; };
$("orderList").ondragover = e => { if (dragFrom === null) return; e.preventDefault(); document.querySelectorAll("#orderList .to").forEach(x => x.classList.remove("to")); overLi(e)?.classList.add("to"); };
$("orderList").ondrop = e => { e.preventDefault(); const li = overLi(e); if (li && dragFrom !== null) { const to = +li.dataset.i; moveOrder(dragFrom, to > dragFrom ? to - 1 : to); } dragFrom = null; };
$("orderList").ondragend = () => { dragFrom = null; drawOrder(); };

// ---- RT確認：全サンプルのRTのずれ（折れ線）と面積（棒） ----
const SLOT = ["#1f1f1f", "#9b783c", "#50826e"], AFTER = "#1e88d2";
// 面積の棒は、サンプル名の所と同じ色にする（色は style.css の1か所で決める）
const typeColor = t => getComputedStyle(document.documentElement).getPropertyValue("--t-" + t).trim();
let rtData = null;
$("btnRt").onclick = guard(async () => {
  if (!molId) return toast("先に分子を選んでください", true);
  rtData = await api("/api/rtcheck/" + molId); $("rtX").value = st.rt_percent; $("rtKind").value = $("mapKind").value; $("rtCorrect").checked = rtData.rt_on; $("dlgRt").append($("tip")); $("dlgRt").showModal(); drawRt();
});
// 割合 x% と基準は、RT一覧と共通にする
const setPercent = async (box, draw) => {
  const x = +box.value; if (!(x > 0 && x <= 100)) { box.value = st.rt_percent; return; }
  st.rt_percent = x; draw(); await api("/api/rtpercent", {percent: x});
};
$("rtX").onchange = guard(() => setPercent($("rtX"), drawRt));
$("rtKind").onchange = () => { $("mapKind").value = $("rtKind").value; drawRt(); };
$("rtClose").onclick = () => $("dlgRt").close();
$("dlgRt").onclose = () => { tip(); document.body.append($("tip")); };      // 吹き出しは、開いている画面の中に置かないと裏に隠れる
function drawRt() {
  const d = rtData, fs = d.files, n = fs.length, nums = [...new Set(fs.flatMap(f => f.peaks.map(p => p.slot)))].sort();
  // ずれの基準。登録RTは主ピークにだけ使い、2本目以降は共通RTを基準にする
  const reg = $("rtKind").value === "reg", x = st.rt_percent, base = k => reg && k === d.main ? d.rt : d.slots[k - 1]?.rt ?? d.rt;
  const lines = nums.map(k => ({label: "メイン" + (nums.length > 1 ? " P" + k : ""), color: SLOT[(k - 1) % 3], v: fs.map(f => f.peaks.find(p => p.slot === k)?.rt), base: base(k)}))
    .concat(d.subs.map((u, i) => ({label: `確認 ${u[0]} / ${u[1]}`, color: SUB[i % SUB.length], dash: true, v: fs.map(f => f.subs[i]), base: base(d.main)})));
  lines.forEach(l => l.v = l.v.map(r => r == null ? null : (r - l.base) / l.base * 100));
  // 補正があれば、補正前（黒）と補正後の残り（青）を並べる。赤い点は、それぞれの線の値が x% 以上かで決める
  if (d.correct) { const m = lines.find(l => !l.dash && l.base === base(d.main)) || lines[0]; if (m) { m.label += "（補正前）"; lines.push({label: "補正後の残り", color: AFTER, rest: true, v: m.v.map((v, i) => v === null ? null : v - fs[i].shift / m.base * 100)}); } }
  $("rtTitle").textContent = d.name;
  const barColor = Object.fromEntries(TYPES.map(t => [t, typeColor(t)])), kinds = TYPES.filter(t => fs.some(f => typeOf(f.file) === t));
  $("rtTypes").innerHTML = kinds.length > 1 || kinds[0] !== "Sample" ? "面積の棒：" + kinds.map(t => `<i style="${tint(t)}"></i>${t} ${fs.filter(f => typeOf(f.file) === t).length}`).join("") : "";
  $("rtLegend").innerHTML = lines.map(l => `<span><i class="key" style="border-color:${l.color};border-top-style:${l.dash ? "dashed" : "solid"}"></i>${esc(l.label)}</span>`).join("");
  const main = lines.filter(l => d.correct ? l.rest : !l.dash).flatMap(l => l.v.map((v, i) => [v, i])).filter(x => x[0] !== null), far = main.reduce((a, b) => !a || Math.abs(b[0]) > Math.abs(a[0]) ? b : a, null);
  const sign = v => signed2(v, true) + "%", isOver = v => v !== null && Math.abs(v) >= x, count = ls => ls.flatMap(l => l.v).filter(isOver).length;
  $("rtNote").textContent = `登録RT ${d.rt} 分、共通RT ${d.slots.map(s => s.rt.toFixed(3)).join("、") || "なし"}${d.slots.length ? " 分" : ""}。` + (far ? `${d.correct ? "補正後に残った" : ""}最大のずれは ${sign(far[0])}（${fs[far[1]].name}）。±${x}%（点線）以上を赤い点で示します（${d.correct ? `補正前 ${count(lines.filter(l => !l.dash && !l.rest))} 点、補正後 ${count(lines.filter(l => l.rest))} 点` : `${count(lines.filter(l => !l.dash))} 点`}）。` : "ピークがありません。");
  const L = 74, R = 10, every = Math.ceil(n / Math.max(1, Math.floor(($("rtBar").clientWidth - L - R) / 15)));
  const X = (w, i) => L + (i + .5) * (w - L - R) / n;
  const frame = (c, T, B, lo, hi, title, form) => {
    const [g, w, h] = setup(c), Y = v => h - B - (v - lo) / (hi - lo) * (h - T - B), raw = (hi - lo) / 5, p = 10 ** Math.floor(Math.log10(raw)), step = [1, 2, 5, 10].map(k => k * p).find(k => k >= raw);
    g.font = "11px system-ui"; g.textAlign = "right"; g.lineWidth = 1;
    for (let k = Math.ceil(lo / step); k * step <= hi + 1e-12; k++) { const v = k * step; g.strokeStyle = k ? "#e6eaef" : "#8a94a0"; g.beginPath(); g.moveTo(L, Y(v)); g.lineTo(w - R, Y(v)); g.stroke(); g.fillStyle = "#566273"; g.fillText(form(v, step), L - 6, Y(v) + 4); }
    g.save(); g.translate(13, T + (h - T - B) / 2); g.rotate(-Math.PI / 2); g.textAlign = "center"; g.fillStyle = "#222b36"; g.font = "12px system-ui"; g.fillText(title, 0, 0); g.restore();
    return [g, w, h, Y];
  };
  // 上：RTのずれ
  const all = lines.flatMap(l => l.v).filter(v => v !== null), m = Math.max(x, ...all.map(Math.abs)) * 1.15;       // 点線がいつも見える範囲にする
  {
    const [g, w, , Y] = frame($("rtLine"), 10, 12, -m, m, `Shift from ${reg ? "registered" : "common"} RT (%)`, (v, s) => v.toFixed(s < .1 ? 2 : s < 1 ? 1 : 0));
    { g.setLineDash([3, 4]); g.strokeStyle = RED; g.lineWidth = 1.2; [x, -x].forEach(v => { g.beginPath(); g.moveTo(L, Y(v)); g.lineTo(w - R, Y(v)); g.stroke(); }); }
    [...lines].reverse().forEach(l => {
      g.strokeStyle = l.color; g.lineWidth = l.rest ? 2.2 : 1.6; g.setLineDash(l.dash ? [5, 4] : []); g.beginPath(); let pen = false;
      l.v.forEach((v, i) => { if (v === null) { pen = false; return; } g[pen ? "lineTo" : "moveTo"](X(w, i), Y(v)); pen = true; }); g.stroke(); g.setLineDash([]);
      l.v.forEach((v, i) => { if (v === null) return; if (!l.dash && isOver(v)) return; g.fillStyle = l.color; g.beginPath(); g.arc(X(w, i), Y(v), l.dash ? 2 : 3.2, 0, 7); g.fill(); });
    });
    // 赤い点は、線に隠れないよう最後に大きく描く
    const R1 = Math.min(4.2, Math.max(3.2, (w - L - R) / n * .32));
    lines.filter(l => !l.dash).forEach(l => l.v.forEach((v, i) => { if (!isOver(v)) return; g.beginPath(); g.arc(X(w, i), Y(v), R1, 0, 7); g.fillStyle = "#e02020"; g.fill(); }));
  }
  // 下：面積
  const top = Math.max(1e-9, ...fs.flatMap(f => f.peaks.map(p => p.area))), low = Math.min(0, ...fs.flatMap(f => f.peaks.map(p => p.area)));
  {
    const [g, w, h, Y] = frame($("rtBar"), 8, 92, low, top * 1.06, "Peak area", v => Math.abs(v) >= 1e5 ? v.toExponential(1) : String(+v.toPrecision(3)));
    const slot = (w - L - R) / n, bw = Math.min(34, slot * .76) / Math.max(1, nums.length);
    fs.forEach((f, i) => {
      f.peaks.forEach(p => { const k = nums.indexOf(p.slot); g.fillStyle = barColor[typeOf(f.file)]; g.globalAlpha = k ? .5 : 1; g.fillRect(X(w, i) + (k - nums.length / 2) * bw, Math.min(Y(p.area), Y(0)), Math.max(1, bw - 1), Math.abs(Y(p.area) - Y(0))); g.globalAlpha = 1; });
      if (i % every) return;
      g.save(); g.translate(X(w, i) + 4, h - 86); g.rotate(-Math.PI / 2); g.textAlign = "right"; g.font = "11px system-ui"; g.fillStyle = "#566273"; g.fillText(f.name.length > 14 ? "…" + f.name.slice(-13) : f.name, 0, 0); g.restore();
    });
  }
  [$("rtLine"), $("rtBar")].forEach(c => {
    c.onmousemove = e => {
      const r = c.getBoundingClientRect(), i = Math.floor((e.clientX - r.left - L) / (r.width - L - R) * n), f = fs[i];
      tip(e, f && `${f.name}（${typeOf(f.file)}）　` + (f.peaks.map(p => `${nums.length > 1 ? "P" + p.slot + " " : ""}RT ${p.rt.toFixed(3)}（${sign((p.rt / base(p.slot) - 1) * 100)}） 面積 ${fmt(p.area)}`).join(" / ") || "ピークなし") + f.subs.map(v => v == null ? "　確認：ピークなし" : `　確認 RT ${v.toFixed(3)}`).join(""));
    };
    c.onmouseleave = () => tip();
    // 点か棒を押すと、そのサンプルの拡大画面を「RTのずれを直す」状態で開く。終わったらこの画面に戻る
    c.onclick = e => {
      const r = c.getBoundingClientRect(), f = fs[Math.floor((e.clientX - r.left - L) / (r.width - L - R) * n)]; if (!f) return;
      if (!byFile(f.file).t.length) return toast("このサンプルには波形がありません", true);
      $("dlgRt").close(); sel = f.file; backToRt = true; openBig(); setShift(true);
    };
  });
}

// ---- 分子リスト：登録RTとメインを、読み込んだデータの中だけで変える ----
let listRows = [], listEdits = {};
const listNow = m => ({rt: listEdits[m.id]?.rt ?? m.rt, main: listEdits[m.id]?.main ?? m.main});
const sameCh = (a, b) => a[0] === b[0] && a[1] === b[1];
const listDirty = () => listRows.filter(m => { const n = listNow(m); return n.rt !== m.rt || !sameCh(n.main, m.main); });
const openList = guard(async () => {
  if (!st.molecules.length) return toast("先にクロマトグラムを読み込むか、ファイルを開いてください", true);
  listRows = (await api("/api/molecules")).molecules; listEdits = {}; drawListTable(); if (!$("dlgList").open) $("dlgList").showModal();
});
$("btnList").onclick = openList;
$("mapList").onclick = () => { $("dlgMap").close(); $("listSort").value = "gap"; openList(); };
$("listClose").onclick = () => $("dlgList").close();
function drawListTable() {
  const gap = m => m.common === null ? null : m.common - listNow(m).rt, q = $("listFind").value.trim().toLowerCase();
  let rows = listRows.filter(m => m.name.toLowerCase().includes(q) && (!$("listChanged").checked || m.changed || listDirty().includes(m)));
  if ($("listSort").value === "gap") rows = [...rows].sort((a, b) => Math.abs((b.common ?? b.rt) / b.rt - 1) - Math.abs((a.common ?? a.rt) / a.rt - 1));
  $("listTable").tBodies[0].innerHTML = rows.map(m => {
    const n = listNow(m), g = gap(m), chs = [m.main, ...m.subs], o = m.original;
    return `<tr data-id="${m.id}" class="${listDirty().includes(m) ? "mod" : ""}${m.rejected ? " rej" : ""}"><td><input type="checkbox" data-a="use"${m.rejected ? "" : " checked"} aria-label="${esc(m.name)} を採用する"></td><td><a title="波形を開く">${esc(m.name)}</a>${m.changed ? "<small>変更あり</small>" : ""}</td>` +
      `<td>${chs.length > 1 ? `<select>${chs.map((c, i) => `<option value="${i}"${sameCh(c, n.main) ? " selected" : ""}>${c[0]} / ${c[1]}`).join("")}</select>` : `${m.main[0]} / ${m.main[1]}`}${sameCh(o.main, n.main) ? "" : `<small>元 ${o.main[0]} / ${o.main[1]}</small>`}</td>` +
      `<td><input type="number" step="0.01" value="${n.rt}" aria-label="${esc(m.name)} の登録RT">${o.rt === n.rt ? "" : `<small>元 ${o.rt}</small>`}</td><td>${m.common === null ? "なし" : m.common.toFixed(3)}</td>` +
      `<td class="${g !== null && Math.abs(g) > .1 ? "far" : ""}">${g === null ? "" : `${signed(g)} 分（${signed2(g / n.rt * 100, true)}%）`}</td><td>${m.found} / ${st.files.length}</td>` +
      `<td><button data-a="fit"${m.common === null ? " disabled" : ""}>共通RTにする</button> <button data-a="back"${o.rt === n.rt && sameCh(o.main, n.main) ? " disabled" : ""}>元の値</button></td></tr>`;
  }).join("");
  const dirty = listDirty(), lost = dirty.filter(m => !sameCh(listNow(m).main, m.main)).reduce((a, m) => a + m.fixed, 0);
  $("listSave").disabled = !dirty.length; $("listNote").className = "note" + (lost ? " err" : "");
  $("listNote").textContent = (dirty.length ? `まだ保存していない変更：${dirty.length}分子。` : "登録RTとメインは、変えてから保存します。採用のチェックは、すぐに反映されます。") + (lost ? `メインを変える分子では、人が直した結果 ${lost} 件が自動検出に戻ります（履歴には残ります）。` : "");
}
["listFind", "listSort", "listChanged"].forEach(i => $(i).oninput = drawListTable);
const listRow = e => listRows.find(m => m.id === +e.target.closest("tr")?.dataset.id);
$("listTable").onchange = e => {
  const m = listRow(e); if (!m) return; const n = listNow(m), y = $("listScroll").scrollTop;
  if (e.target.dataset.a === "use") { const on = !e.target.checked; return guard(async () => { await reject([m.id], on); m.rejected = on; drawListTable(); $("listScroll").scrollTop = y; })(); }
  if (e.target.tagName === "SELECT") n.main = [m.main, ...m.subs][+e.target.value]; else if (+e.target.value > 0) n.rt = +e.target.value;
  listEdits[m.id] = n; drawListTable(); $("listScroll").scrollTop = y;
};
$("listTable").onclick = guard(async e => {
  const m = listRow(e); if (!m) return; const y = $("listScroll").scrollTop;
  if (e.target.tagName === "A") { $("dlgList").close(); return openMol(m.id); }
  if (e.target.dataset.a === "fit") listEdits[m.id] = {...listNow(m), rt: +m.common.toFixed(3)};
  else if (e.target.dataset.a === "back") listEdits[m.id] = {...m.original};
  else return;
  drawListTable(); $("listScroll").scrollTop = y;
});
$("listSave").onclick = async () => {
  const changes = listDirty().map(m => ({id: m.id, ...listNow(m)}));
  try { await api("/api/molecules", {changes}); } catch (x) { $("listNote").className = "note err"; $("listNote").textContent = x.message; return; }
  $("dlgList").close(); await guard(waitJob)(false); await openList(); toast(`${changes.length}分子を変更しました`);
};

// ---- RT一覧：全分子（縦）×全サンプル（横）のずれを色で示す ----
let mapData = null, mapRows = [], mapGeo = null;
$("btnMap").onclick = guard(async () => {
  if (!st.molecules.length) return toast("先にクロマトグラムを読み込むか、ファイルを開いてください", true);
  mapData = await api("/api/rtmap"); $("mapX").value = st.rt_percent; $("mapCorrect").checked = mapData.correct; $("mapShowTool").hidden = !mapData.shifted; $("dlgMap").append($("tip")); $("dlgMap").showModal(); drawMap();
});
$("mapClose").onclick = () => $("dlgMap").close();
$("dlgMap").onclose = () => { tip(); document.body.append($("tip")); };
// RT補正の切り替え。RT一覧では全分子、RT確認では今の分子だけ。終わったら元の画面を開き直す
const switchCorrect = (dlg, btn, one) => guard(async e => {
  const on = e.target.checked; $(dlg).close();
  await api("/api/rtcorrect", {on, mol: one ? molId : null}); await waitJob(false); $("mapShow").value = "rest"; await $(btn).onclick();
  const c = st.rt_correct, who = one ? mol.name + " だけ、" : ""; toast(!on ? who + "RT補正をオフにしました" : c.corrected ? `${who}RT補正をオンにしました（${st.files.length}サンプル中 ${c.corrected} を補正）` : `目印になるピークが足りないため、補正していません（1サンプルに${c.need}個以上必要）`, on && !c.corrected);
});
$("mapCorrect").onchange = switchCorrect("dlgMap", "btnMap"); $("rtCorrect").onchange = switchCorrect("dlgRt", "btnRt", true);
$("mapX").onchange = guard(() => setPercent($("mapX"), drawMap));
["mapKind", "mapShow", "mapSort", "mapFit"].forEach(i => $(i).onchange = () => drawMap());
const median = a => { const s = [...a].sort((x, y) => x - y), n = s.length; return n ? (s[(n - 1) >> 1] + s[n >> 1]) / 2 : null; };
const signed2 = (v, reg) => (v < 0 ? "−" : "+") + Math.abs(v).toFixed(reg ? 2 : 3);
const signed = v => (v < 0 ? "−" : "+") + Math.abs(v).toFixed(3);
// ずれが x% 未満なら色を付けない。x% で薄い赤、その3倍以上で最も濃い赤（早い・遅いは区別しない）。ピークなしは灰色
const shiftColor = (v, x) => { if (v === null) return "#cfd4da"; const a = Math.abs(v); if (a < x) return "#fff"; const k = .22 + .78 * Math.min(1, (a - x) / (2 * x)); return `rgb(${[165, 25, 30].map(c => Math.round(255 + (c - 255) * k)).join()})`; };
function drawMap() {
  const kind = mapData.shifted ? $("mapShow").value : "shift";
  // ずれは、登録RT（または共通RT）に対する割合（%）で見る
  const reg = $("mapKind").value === "reg", x = +$("mapX").value || st.rt_percent, base = m => reg ? m.registered : m.rt, show = v => signed2(v, true) + "%";
  const d = {...mapData, molecules: mapData.molecules.map(m => ({...m, shift: m[kind].map(v => v === null ? null : (m.rt + v - base(m)) / base(m) * 100)}))};
  $("mapTitle").textContent = `RT一覧：${reg ? "登録RT" : "共通RT"}から${x}%以上のずれ` + (d.shifted ? (kind === "rest" ? "（RT補正後）" : "（RT補正前）") : "");
  const nf = d.files.length, worst = m => m.shift.reduce((a, v) => v === null ? a : Math.max(a, Math.abs(v)), -1);
  mapRows = [...d.molecules];
  if ($("mapSort").value === "rt") mapRows.sort((a, b) => a.rt - b.rt); else if ($("mapSort").value === "shift") mapRows.sort((a, b) => worst(b) - worst(a));
  const box = $("mapScroll"), n = mapRows.length, L = 150, R = 8, W = box.clientWidth, ch = $("mapFit").checked ? Math.min(22, box.clientHeight / n) : 16, cw = (W - L - R) / nf;
  $("mapBody").style.height = Math.max(1, ch * n) + "px"; $("mapHead").style.width = $("mapBody").style.width = W + "px";
  mapGeo = {L, cw, ch, nf, n};
  const cut = (g, s, w) => { if (g.measureText(s).width <= w) return s; while (s && g.measureText(s + "…").width > w) s = s.slice(0, -1); return s + "…"; };
  {
    // 色のないマスも位置が分かるよう、マスの間に薄い線を残す
    const [g] = setup($("mapBody")); g.fillStyle = "#e3e7ec"; g.fillRect(L, 0, cw * nf, ch * n); g.textBaseline = "middle"; g.font = "11px system-ui"; const every = Math.ceil(12 / ch);
    mapRows.forEach((m, i) => {
      m.shift.forEach((v, j) => { g.fillStyle = shiftColor(v, x); g.fillRect(L + j * cw, i * ch, cw + (cw > 6 ? -1 : .4), ch + (ch > 6 ? -1 : .4)); });
      if (i % every === 0) { g.fillStyle = "#222b36"; g.textAlign = "right"; g.fillText(cut(g, m.name, L - 12), L - 6, i * ch + Math.max(ch, 11) / 2); }
    });
  }
  // 上の帯：サンプルごとの中央値。その下の一覧と同じ色で、サンプル全体のずれを示す
  const mid = d.files.map((_, j) => median(d.molecules.map(m => m.shift[j]).filter(v => v !== null)));
  {
    const [g, , h] = setup($("mapHead")), every = Math.ceil(13 / cw); g.font = "11px system-ui";
    mid.forEach((v, j) => {
      g.fillStyle = shiftColor(v, x); g.fillRect(L + j * cw, h - 18, cw + (cw > 6 ? -1 : .4), 13); g.strokeStyle = "#e3e7ec"; g.lineWidth = 1; if (cw > 6) g.strokeRect(L + j * cw - .5, h - 18.5, cw, 14);
      if (j % every) return;
      g.save(); g.translate(L + (j + .5) * cw + 4, h - 24); g.rotate(-Math.PI / 2); g.textAlign = "left"; g.fillStyle = "#566273"; g.fillText(cut(g, d.files[j].name, h - 30), 0, 0); g.restore();
    });
    g.textAlign = "right"; g.fillStyle = "#222b36"; g.fillText("Sample median", L - 6, h - 8);
  }
  {
    const [g, w] = setup($("mapKey")), x0 = 4, x1 = w - 14, at = v => x0 + (x1 - x0) * v / (3.6 * x);
    for (let q = x0; q < x1; q++) { g.fillStyle = shiftColor((q - x0) / (x1 - x0) * 3.6 * x, x); g.fillRect(q, 2, 1.5, 11); }
    g.strokeStyle = "#aab6c5"; g.lineWidth = 1; g.strokeRect(x0 - .5, 1.5, x1 - x0 + 1, 12); g.font = "11px system-ui"; g.fillStyle = "#566273"; g.textAlign = "center";
    [x, 3 * x].forEach(v => g.fillText(`${+v.toFixed(2)}%${v > x ? "+" : ""}`, at(v), 27)); g.textAlign = "left"; g.fillText("0", x0, 27);
  }
  const cells = d.molecules.flatMap(m => m.shift.map((v, j) => [v, m, j])).filter(c => c[0] !== null), top = [...cells].sort((a, b) => Math.abs(b[0]) - Math.abs(a[0])).slice(0, 3);
  const bad = mid.map((v, j) => [v, j]).filter(x => x[0] !== null).sort((a, b) => Math.abs(b[0]) - Math.abs(a[0]))[0];
  // 分子全体がずれているものは、登録RTの方を直す候補として挙げる
  const gap = m => (m.rt / m.registered - 1) * 100, off = mapData.molecules.filter(m => m.shift.some(v => v !== null) && Math.abs(gap(m)) >= x).sort((a, b) => Math.abs(gap(b)) - Math.abs(gap(a)));
  const offText = off.length ? `登録RTの見直し候補（共通RTとの差が${x}%以上）：${off.slice(0, 4).map(m => `${m.name}（${show(gap(m))}）`).join("、")}${off.length > 4 ? ` など${off.length}分子` : ""}。` : "";
  const over = cells.filter(c => Math.abs(c[0]) >= x).length;
  mapGeo.show = show; mapGeo.shift = Object.fromEntries(d.molecules.map(m => [m.id, m.shift]));
  $("mapNote").textContent = cells.length ? `${x}%以上のずれは ${over} / ${cells.length} か所。ずれの大きい所：${top.map(([v, m, j]) => `${m.name} の ${d.files[j].name}（${show(v)}）`).join("、")}。全体のずれが最も大きいサンプル：${d.files[bad[1]].name}（中央値 ${show(bad[0])}）。${offText}灰色はピークなし ${d.molecules.length * nf - cells.length} 件。マスを押すと波形を開きます。` + (d.correct && d.files.some(f => !f.corrected) ? `目印が足りず補正していないサンプル：${d.files.filter(f => !f.corrected).map(f => f.name).slice(0, 5).join("、")}${d.files.filter(f => !f.corrected).length > 5 ? " など" : ""}。` : "") : "ピークがありません。";
}
const mapCell = e => { const r = $("mapBody").getBoundingClientRect(), j = Math.floor((e.clientX - r.left - mapGeo.L) / mapGeo.cw), i = Math.floor((e.clientY - r.top) / mapGeo.ch); return mapRows[i] && j >= 0 && j < mapGeo.nf ? [mapRows[i], j] : null; };
$("mapBody").onmousemove = e => { const c = mapCell(e); if (!c) return tip(); const v = mapGeo.shift[c[0].id][c[1]], raw = mapData.molecules.find(m => m.id === c[0].id).shift[c[1]]; tip(e, `${c[0].name}（登録RT ${c[0].registered}、共通RT ${c[0].rt.toFixed(2)}）　${mapData.files[c[1]].name}　` + (v === null ? "ピークなし" : `RT ${(c[0].rt + raw).toFixed(3)}　ずれ ${mapGeo.show(v)}`)); };
$("mapBody").onmouseleave = () => tip();
$("mapBody").onclick = guard(async e => { const c = mapCell(e); if (!c) return; $("dlgMap").close(); sel = mapData.files[c[1]].id; await openMol(c[0].id, true); $("view").querySelector(".sel")?.scrollIntoView({block: "center"}); });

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
// ---- 作業ファイルの保存と読み込み ----
$("btnProject").onclick = () => {
  const d = new Date(), z = n => String(n).padStart(2, "0"), none = !st.files.length;
  $("projName").value = st.project?.name || `MRM_${d.getFullYear()}${z(d.getMonth() + 1)}${z(d.getDate())}_${z(d.getHours())}${z(d.getMinutes())}`;
  $("projName").disabled = $("projSave").disabled = none; $("projFile").value = ""; $("projNote").textContent = $("projSaved").textContent = ""; $("projOver").hidden = true; $("dlgProject").showModal();
};
$("projClose").onclick = () => $("dlgProject").close();
// 保存先フォルダを選んであればそこへ、なければダウンロードとして保存する
function showFolder() { document.querySelectorAll(".folderNow").forEach(x => x.textContent = st.save_folder || "ダウンロードの場所"); $("projDefault").hidden = !st.save_folder; }
const saveToFolder = async overwrite => {
  $("projOver").hidden = true; $("projSaved").className = "note"; $("projSaved").textContent = "保存しています…";
  try { const r = await api("/api/project/save", {name: $("projName").value.trim(), overwrite}); $("projSaved").textContent = "保存しました：" + r.path; }
  catch (x) { $("projSaved").className = "note err"; $("projSaved").textContent = x.message; $("projOver").hidden = x.status !== 409; }
};
$("projOver").onclick = () => saveToFolder(true);
$("projName").oninput = () => { $("projOver").hidden = true; $("projSaved").textContent = ""; };
$("projSave").onclick = guard(async () => {
  if (st.save_folder) return saveToFolder(false);
  if ((await api("/api/progress")).running) return $("projNote").textContent = "処理中です。終わってから保存してください";
  const a = document.createElement("a"); a.href = "/api/project/save?name=" + encodeURIComponent($("projName").value.trim()); a.download = ""; document.body.append(a); a.click(); a.remove();
  $("dlgProject").close(); toast("ファイルを保存しています。ダウンロード先を確認してください");
});
const setFolder = async path => { await api("/api/savefolder", {path}); st.save_folder = path; showFolder(); $("projSaved").textContent = ""; $("projOver").hidden = true; };
$("projDefault").onclick = guard(() => setFolder(""));
let foldHere = "";
async function goFolder(path) {
  try {
    const r = await api("/api/folders" + (path ? "?path=" + encodeURIComponent(path) : "")); foldHere = r.path;
    $("foldPath").value = r.path; $("foldNote").textContent = r.writable ? "" : "このフォルダには書き込めません"; $("foldOk").disabled = !r.writable;
    $("foldPlaces").innerHTML = r.places.map(p => `<button data-p="${esc(p.path)}">${esc(p.name)}</button>`).join("");
    $("foldList").innerHTML = (r.parent ? `<li><button class="up" data-p="${esc(r.parent)}">↑ 上のフォルダ</button></li>` : "") + r.folders.map(f => `<li><button data-p="${esc(f.path)}">${esc(f.name)}</button></li>`).join(""); $("foldList").scrollTop = 0;
  } catch (x) { $("foldNote").textContent = x.message; }
}
document.querySelectorAll(".pickFolder").forEach(b => b.onclick = async () => { $("exp").open = false; $("dlgFolder").showModal(); $("foldNote").textContent = ""; await goFolder(""); });
["foldPlaces", "foldList"].forEach(i => $(i).onclick = e => { const b = e.target.closest("[data-p]"); if (b) goFolder(b.dataset.p); });
$("foldGo").onclick = () => goFolder($("foldPath").value.trim());
$("foldPath").onkeydown = e => { if (e.key === "Enter") goFolder($("foldPath").value.trim()); };
$("foldCancel").onclick = () => $("dlgFolder").close();
$("foldOk").onclick = async () => { try { await setFolder(foldHere); $("dlgFolder").close(); toast("保存先を変えました：" + foldHere); } catch (x) { $("foldNote").textContent = x.message; } };
document.querySelectorAll("#exp .menu a").forEach(a => a.addEventListener("click", guard(async e => {
  if (!st.save_folder) return;                       // 保存先がなければ、普通のダウンロード
  e.preventDefault(); const r = await api(a.getAttribute("href").replace(".csv", "/save"), {}); toast("保存しました：" + r.path);
})));
$("projOpen").onclick = async () => {
  const f = $("projFile").files[0]; $("projNote").textContent = f ? "開いています…" : "開くファイルを選んでください"; if (!f) return;
  const d = new FormData(); d.append("file", f); $("projOpen").disabled = true;
  try {
    const r = await api("/api/project/open", d); $("dlgProject").close(); sel = molId = mol = allX = null; await loadState();
    if (st.molecules.length) await openMol(st.molecules[0].id); else render();
    toast(`「${r.name}」を開きました` + (r.version && r.version !== st.version ? `（${r.version} で保存。結果はそのときの計算のままです）` : ""));
  } catch (x) { $("projNote").textContent = x.message; } finally { $("projOpen").disabled = false; }
};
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

// ---- クロマト表示設定：分子ごとの縦軸と横軸 ----
const pickV = (n, v) => { const r = document.querySelector(`input[name=${n}][value="${v}"]`); if (r) r.checked = true; };
const gotV = n => +document.querySelector(`input[name=${n}]:checked`).value;
$("btnView").onclick = () => {
  if (!mol) return toast("先にクロマトグラムを読み込むか、ファイルを開いてください", true);
  const v = mol.view ?? {y: $("sameY").checked ? 0 : 1, x: $("fullX").checked ? 1 : 0}, xr = xRange(mol.files);
  $("viewTitle").textContent = "クロマト表示設定：" + mol.name; $("vMol").textContent = `「${mol.name}」だけに適用`; $("vReset").textContent = mol.view_own ? "この分子の設定をやめる" : "全分子を標準に戻す"; $("vReset").disabled = !mol.view;
  pickV("vy", v.y); pickV("vx", v.x);
  // 数の欄には、今見えている範囲を入れておく
  $("vYmax").value = v.ymax ?? +(yMax(mol.files, xr) * 1.05).toPrecision(2); $("vW").value = v.w ?? .5; $("vA").value = +xr[0].toFixed(2); $("vB").value = +xr[1].toFixed(2);
  $("viewNote").textContent = ""; $("dlgView").showModal();
};
[["vYmax", "vy", 2], ["vW", "vx", 3], ["vA", "vx", 2], ["vB", "vx", 2]].forEach(([i, n, v]) => $(i).oninput = () => pickV(n, v));
const saveView = (all, clear) => async () => {
  const num = i => $(i).value === "" ? null : +$(i).value, y = gotV("vy"), x = gotV("vx");
  const view = clear ? null : {y, x, ymax: y === 2 ? num("vYmax") : null, a: x === 2 ? num("vA") : null, b: x === 2 ? num("vB") : null, w: x === 3 ? num("vW") : null};
  try { await api("/api/view", {mol: all() ? null : molId, view}); await openMol(molId, true); $("dlgView").close(); toast(clear ? "表示を元に戻しました" : all() ? "全分子の表示を変えました" : `${mol.name} の表示を変えました`); }
  catch (e) { $("viewNote").textContent = e.message; }
};
$("vMol").onclick = saveView(() => false); $("vAll").onclick = saveView(() => true); $("vReset").onclick = saveView(() => !mol.view_own, true); $("vClose").onclick = () => $("dlgView").close();

// ---- パラメーター ----
const PARAMS = [["検出", [["rt_window", "探す範囲：登録RT ±分", .05], ["common_tol", "共通RTとみなす幅 ±分", .01], ["min_sn", "最小のS/N比", 1], ["smooth_points", "平滑化の幅（点）", 1], ["edge_fraction", "ピーク端の高さ（頂点比）", .005]]],
  ["ピークが2本あるとき", [["max_peaks", "取るピークの最大数", 1], ["split_depth", "2本に分ける谷の深さ", .05], ["second_ratio", "2本目の最小の高さ（主ピーク比）", .05], ["common_fraction", "2本目が必要なファイル割合", .1]]],
  ["要確認にする条件", [["flag_sn", "S/N比がこれ未満", 1], ["flag_rt", "共通RTからのずれ（分）", .01], ["channel_tol", "確認チャネルとのRTのずれ（分）", .01], ["flag_shape", "ガウス一致度がこれ未満", .05], ["flag_overlap", "谷の高さがこれを超える", .05]]]];
let defs = {};
$("btnParams").onclick = guard(async () => {
  if (!mol) return toast("先にクロマトグラムを読み込むか、ファイルを開いてください", true);
  const r = await api("/api/params?mol=" + molId); showDefs(r);
  $("pf").innerHTML = PARAMS.map(([h, ps]) => `<h3>${h}</h3>` + ps.map(([k, l, s]) => `<label>${l}<input type="number" id="p_${k}" step="any" data-s="${s}" min="${r.limits[k][0]}" max="${r.limits[k][1]}" value="${r.values[k]}"></label>`).join("")).join("");
  $("pMol").textContent = `「${mol.name}」だけに適用`; $("dlgParams").showModal();
});
$("pDef").onclick = () => Object.entries(defs).forEach(([k, v]) => $("p_" + k).value = v);
function showDefs(r) {
  defs = r.defaults; $("pReset").disabled = !r.saved;
  $("pNote").textContent = `${r.saved ? "保存したデフォルト" : "最初のデフォルト"}を使っています。次に新しく読み込むデータから使い、今のデータの結果は変わりません。`;
}
// 欄の値を集める。範囲外ならブラウザが知らせ、null を返す
function paramValues() {
  if (!$("dlgParams").querySelector("form").reportValidity()) return null;
  const values = {}; for (const [, ps] of PARAMS) for (const [k] of ps) { if ($("p_" + k).value === "") { toast("空欄があります", true); return null; } values[k] = +$("p_" + k).value; }
  return values;
}
const saveDefs = reset => guard(async () => {
  const values = reset ? {} : paramValues(); if (!values) return;
  await api("/api/params/default", {values}); showDefs(await api("/api/params")); if (reset) $("pDef").onclick();
  toast(reset ? "最初のデフォルトに戻しました" : "今の値をデフォルトに保存しました");
});
$("pSave").onclick = saveDefs(false); $("pReset").onclick = saveDefs(true);
const apply = all => guard(async e => {
  e.preventDefault(); const values = paramValues(); if (!values) return;
  await api("/api/params", {values, mol: all ? null : molId, keep_manual: $("keep").checked}); $("dlgParams").close();
  if (all) await waitJob(false); else { await openMol(molId, true); await loadState(); } toast("検出し直しました");
});
$("pMol").onclick = apply(false); $("pAll").onclick = apply(true);

guard(async () => { const j = await api("/api/progress"); if (j.running) return waitJob(true); await loadState(); if (st.molecules.length) await openMol(st.molecules[0].id); else render(); })();

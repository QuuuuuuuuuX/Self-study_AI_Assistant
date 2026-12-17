/* 知识图：每门课一张可长期维护的概念图。
   节点 = 速查表里的每一条知识点（术语/公式/代码/易错点），主题簇是分区标题。
   连线带语义（属于/依赖/前置/应用/因果/对比）—— 无名线过一个月连自己都看不懂。

   和旧版的区别：旧版按资料概括出 5–8 个章节名，几十个点；现在知识点全集来自
   速查表，几百个点按主题分区排布，AI 负责说清点与点之间的关系。 */

const mapState = {
  courseId: null,
  course: null,
  nodes: [],
  edges: [],
  sel: null,          // 选中的节点 id
  linkKind: null,     // 连线模式：null | belongs | depends | ...
  linkFrom: null,     // 连线模式下点中的第一个节点
  dragging: null,
  editing: null,      // 正在编辑文字的节点 id
  zoom: 1,
  q: "",              // 搜索词：命中的节点高亮，其余淡出
};

const KG_KIND_LABEL = {
  belongs: "属于", depends: "依赖", prereq: "前置",
  apply: "应用", cause: "因果", contrast: "对比",
};
// 连线颜色：不用 emoji，也不靠「线型」区分语义 —— 颜色 + 文字标签最省眼睛
const KG_KIND_COLOR = {
  belongs: "#c9ccd4", depends: "#4a7fd6", prereq: "#1f8a70",
  apply: "#7a5cc0", cause: "#c9743a", contrast: "#b0453f",
};
const KG_NODE_W = 190, KG_NODE_H = 44;

/* ---------------- 入口 ---------------- */

function openMap() {
  showView("map");
  renderMapCoursePicker();
  // 「换课程」只在已选课程时出现：没选课时这个按钮等于让你回到现在这一页
  $("#kg-switch").classList.toggle("hidden", !mapState.courseId);
  if (mapState.courseId) {
    $("#kg-pick").classList.add("hidden");
    $("#kg-panel").classList.remove("hidden");
    loadMap(mapState.courseId);
  } else {
    $("#kg-pick").classList.remove("hidden");
    $("#kg-panel").classList.add("hidden");
  }
}

async function renderMapCoursePicker() {
  const box = $("#kg-course-list");
  if (!courseState.list.length) await loadCourses();
  const list = courseState.list.filter((c) => c.code !== "UNFILED");
  box.innerHTML = "";
  if (!list.length) {
    box.innerHTML = `<div class="material-empty">还没有课程</div>`;
    return;
  }
  for (const c of list) {
    const btn = document.createElement("button");
    btn.className = "kg-course-btn";
    btn.innerHTML = `<b>${esc(c.code)}</b><span>${esc(c.name || "")}</span>`;
    btn.onclick = () => {
      mapState.courseId = c.id;
      mapState.course = c;
      $("#kg-pick").classList.add("hidden");
      $("#kg-panel").classList.remove("hidden");
      $("#kg-switch").classList.remove("hidden");
      loadMap(c.id);
    };
    box.appendChild(btn);
  }
}

async function loadMap(cid) {
  let data;
  try {
    data = await api(`/api/courses/${cid}/map`);
  } catch (e) {
    toast(`读取失败：${e.message}`);
    return;
  }
  mapState.nodes = data.nodes || [];
  mapState.edges = data.edges || [];
  mapState.sel = null;
  mapState.linkKind = null;
  mapState.linkFrom = null;
  mapState.zoom = 1;
  $("#kg-zoom-pct").textContent = "100%";
  const co = mapState.course || courseState.list.find((c) => c.id === cid);
  $("#kg-title").textContent = co ? co.code : "";
  renderMap();
  // 几百个点的图一开就 100% 只能看到左上角一块：自动缩到「宽度放得下」为止
  const vb = ($("#kg-svg").getAttribute("viewBox") || "").split(" ");
  const contentW = parseFloat(vb[2] || 0);
  const stage = $("#kg-stage");
  if (contentW && stage && stage.clientWidth) {
    const fit = Math.max(0.25, Math.min(1, (stage.clientWidth - 24) / contentW));
    if (fit < 0.98) {
      mapState.zoom = Math.round(fit * 100) / 100;
      $("#kg-zoom-pct").textContent = Math.round(mapState.zoom * 100) + "%";
      renderMap();
    }
  }
}

/* ---------------- 几何 ---------------- */

function kgNodeW(n) {
  if (n.is_group) return Math.max(96, Math.min(240, (n.label || "").length * 15 + 30));
  return KG_NODE_W;
}
function kgNodeH(n) {
  return n.is_group ? 30 : KG_NODE_H;
}

/* 从节点中心沿某个方向走到矩形边框上的点（线不要压进框里） */
function kgClip(n, ux, uy) {
  const hw = kgNodeW(n) / 2, hh = kgNodeH(n) / 2;
  const tx = Math.abs(ux) > 1e-6 ? hw / Math.abs(ux) : Infinity;
  const ty = Math.abs(uy) > 1e-6 ? hh / Math.abs(uy) : Infinity;
  const t = Math.min(tx, ty);
  return { x: n.x + ux * t, y: n.y + uy * t };
}

function kgEdgeGeom(a, b) {
  const dx = b.x - a.x, dy = b.y - a.y;
  const len = Math.hypot(dx, dy) || 1;
  const ux = dx / len, uy = dy / len;
  const pa = kgClip(a, ux, uy);
  const pb = kgClip(b, -ux, -uy);
  // 往法线方向拱一点：两点间多条线时不至于叠成一条
  const bow = Math.min(80, len * 0.12);
  const cx = (pa.x + pb.x) / 2 - uy * bow;
  const cy = (pa.y + pb.y) / 2 + ux * bow;
  return { pa, pb, cx, cy };
}

function kgEdgePath(g) {
  return `M ${g.pa.x.toFixed(1)} ${g.pa.y.toFixed(1)} Q ${g.cx.toFixed(1)} ${g.cy.toFixed(1)} `
    + `${g.pb.x.toFixed(1)} ${g.pb.y.toFixed(1)}`;
}

/* ---------------- 渲染 ---------------- */

function renderMap() {
  const svg = $("#kg-svg");
  const nodes = mapState.nodes;
  $("#kg-empty").classList.toggle("hidden", nodes.length > 0);
  const pts = nodes.filter((n) => !n.is_group);
  $("#kg-count").textContent = pts.length
    ? `${pts.length} 个知识点 · ${mapState.edges.length} 条连线` : "";
  if (!nodes.length) {
    svg.removeAttribute("viewBox");
    svg.setAttribute("width", "100%");
    svg.setAttribute("height", "320");
    svg.innerHTML = "";
    return;
  }

  // 画布尺寸 = 内容包围盒；靠 viewBox + 外层容器滚动实现缩放，坐标不用手动乘
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const n of nodes) {
    const w = kgNodeW(n), h = kgNodeH(n);
    minX = Math.min(minX, n.x - w / 2);
    maxX = Math.max(maxX, n.x + w / 2);
    minY = Math.min(minY, n.y - h / 2);
    maxY = Math.max(maxY, n.y + h / 2);
  }
  const pad = 70;
  const ox = pad - minX, oy = pad - minY;
  const W = (maxX - minX) + pad * 2;
  const H = (maxY - minY) + pad * 2;
  const z = mapState.zoom;
  // 缩到很远时只保留「分区 + 方块」：几百个 12px 标签挤在一起，谁也读不出来，
  // 不如让位给结构和分区名。
  svg.classList.toggle("kg-far", z < 0.6);
  svg.setAttribute("viewBox", `0 0 ${Math.round(W)} ${Math.round(H)}`);
  svg.setAttribute("width", String(Math.round(W * z)));
  svg.setAttribute("height", String(Math.round(H * z)));
  svg.innerHTML = "";

  const NS = "http://www.w3.org/2000/svg";
  const defs = document.createElementNS(NS, "defs");
  for (const [kind, color] of Object.entries(KG_KIND_COLOR)) {
    if (kind === "belongs") continue;             // 「属于」不画箭头
    const m = document.createElementNS(NS, "marker");
    m.setAttribute("id", `kg-arrow-${kind}`);
    m.setAttribute("viewBox", "0 0 10 10");
    m.setAttribute("refX", "9");
    m.setAttribute("refY", "5");
    m.setAttribute("markerWidth", "6");
    m.setAttribute("markerHeight", "6");
    m.setAttribute("orient", "auto-start-reverse");
    const p = document.createElementNS(NS, "path");
    p.setAttribute("d", "M 0 0 L 10 5 L 0 10 z");
    p.setAttribute("fill", color);
    m.appendChild(p);
    defs.appendChild(m);
  }
  svg.appendChild(defs);

  const root = document.createElementNS(NS, "g");
  root.setAttribute("transform", `translate(${ox.toFixed(1)}, ${oy.toFixed(1)})`);
  svg.appendChild(root);

  const gRegions = document.createElementNS(NS, "g");
  const gEdges = document.createElementNS(NS, "g");
  const gNodes = document.createElementNS(NS, "g");
  root.appendChild(gRegions);
  root.appendChild(gEdges);
  root.appendChild(gNodes);

  // 1) 主题分区：用簇内所有节点的包围盒画一块浅色底板，标题就是簇节点本身
  const byId = new Map(nodes.map((n) => [n.id, n]));
  for (const g of nodes.filter((n) => n.is_group)) {
    const kids = nodes.filter((n) => n.parent_id === g.id);
    if (!kids.length) continue;
    let x1 = Infinity, y1 = Infinity, x2 = -Infinity, y2 = -Infinity;
    for (const k of [g, ...kids]) {
      const w = kgNodeW(k), h = kgNodeH(k);
      x1 = Math.min(x1, k.x - w / 2);
      x2 = Math.max(x2, k.x + w / 2);
      y1 = Math.min(y1, k.y - h / 2);
      y2 = Math.max(y2, k.y + h / 2);
    }
    const p = 18;
    const rect = document.createElementNS(NS, "rect");
    rect.setAttribute("x", String(x1 - p));
    rect.setAttribute("y", String(y1 - p));
    rect.setAttribute("width", String(x2 - x1 + p * 2));
    rect.setAttribute("height", String(y2 - y1 + p * 2));
    rect.setAttribute("rx", "16");
    rect.setAttribute("class", "kg-region");
    gRegions.appendChild(rect);
  }

  // 2) 连线
  for (const e of mapState.edges) {
    const a = byId.get(e.from_id), b = byId.get(e.to_id);
    if (!a || !b) continue;
    gEdges.appendChild(kgEdgeEl(a, b, e));
  }

  // 3) 节点：先画普通点，再画簇标题（标题压在区域上方，不被别的框盖住）
  for (const n of nodes.filter((x) => !x.is_group)) gNodes.appendChild(kgNodeEl(n));
  for (const n of nodes.filter((x) => x.is_group)) gNodes.appendChild(kgGroupEl(n));
}

function kgEdgeEl(a, b, e) {
  const NS = "http://www.w3.org/2000/svg";
  const wrap = document.createElementNS(NS, "g");
  const color = KG_KIND_COLOR[e.kind] || KG_KIND_COLOR.depends;
  // 跨主题的线要更淡：几百条线里，读者先要看清每个主题内部的结构，
  // 再顺着淡线跳到别的主题去；都一样重就是一团毛线。
  const cross = a.parent_id !== b.parent_id;
  wrap.setAttribute("class", `kg-edge kg-edge-${e.kind}` + (cross ? " kg-edge-cross" : ""));
  const g = kgEdgeGeom(a, b);
  const d = kgEdgePath(g);

  const hit = document.createElementNS(NS, "path");
  hit.setAttribute("d", d);
  hit.setAttribute("class", "kg-edge-hit");
  hit.addEventListener("click", (ev) => {
    ev.stopPropagation();
    if (!confirm(`删除这条「${KG_KIND_LABEL[e.kind] || e.kind}」连线？`)) return;
    api(`/api/map/edges/${e.id}`, { method: "DELETE" })
      .then(() => { mapState.edges = mapState.edges.filter((x) => x.id !== e.id); renderMap(); })
      .catch((err) => toast(`删除失败：${err.message}`));
  });
  wrap.appendChild(hit);

  const line = document.createElementNS(NS, "path");
  line.setAttribute("d", d);
  line.setAttribute("class", "kg-edge-line");
  // 用 style 而不是属性：CSS 里的 stroke 会覆盖 SVG 表现属性
  line.style.stroke = color;
  if (e.kind !== "belongs") line.setAttribute("marker-end", `url(#kg-arrow-${e.kind})`);
  wrap.appendChild(line);

  // 标签放在曲线中点，只在该条线悬停时显示（一百多条线时标签全开会糊成一片）
  const label = document.createElementNS(NS, "text");
  label.setAttribute("x", String((0.25 * g.pa.x + 0.5 * g.cx + 0.25 * g.pb.x).toFixed(1)));
  label.setAttribute("y", String((0.25 * g.pa.y + 0.5 * g.cy + 0.25 * g.pb.y).toFixed(1)));
  label.setAttribute("class", "kg-edge-label");
  label.setAttribute("fill", color);
  label.textContent = KG_KIND_LABEL[e.kind] || e.kind;
  wrap.appendChild(label);
  return wrap;
}

function kgIsHit(n, q) {
  if (!q) return false;
  return `${n.label || ""} ${n.note || ""}`.toLowerCase().includes(q);
}

function kgNodeEl(n) {
  const NS = "http://www.w3.org/2000/svg";
  const w = kgNodeW(n), h = kgNodeH(n);
  const g = document.createElementNS(NS, "g");
  const dim = mapState.q && !kgIsHit(n, mapState.q);
  g.setAttribute("class", "kg-node"
    + (mapState.sel === n.id ? " sel" : "")
    + (mapState.linkFrom === n.id ? " linking" : "")
    + (dim ? " dim" : "")
    + (mapState.q && !dim ? " hit" : ""));
  g.setAttribute("data-id", String(n.id));
  g.setAttribute("transform", `translate(${n.x}, ${n.y})`);

  const rect = document.createElementNS(NS, "rect");
  rect.setAttribute("x", String(-w / 2));
  rect.setAttribute("y", String(-h / 2));
  rect.setAttribute("width", String(w));
  rect.setAttribute("height", String(h));
  rect.setAttribute("rx", "9");
  rect.setAttribute("class", "kg-node-box");
  g.appendChild(rect);

  // 用 foreignObject 让文字自动换行（SVG <text> 不会折行）
  const fo = document.createElementNS(NS, "foreignObject");
  fo.setAttribute("x", String(-w / 2 + 8));
  fo.setAttribute("y", String(-h / 2 + 4));
  fo.setAttribute("width", String(w - 16));
  fo.setAttribute("height", String(h - 8));
  const div = document.createElement("div");
  div.className = "kg-label";
  div.textContent = n.label || "（空）";
  fo.appendChild(div);
  g.appendChild(fo);

  if (n.material_id && n.page) {
    const badge = document.createElementNS(NS, "text");
    badge.setAttribute("x", String(w / 2 - 6));
    badge.setAttribute("y", String(h / 2 - 4));
    badge.setAttribute("text-anchor", "end");
    badge.setAttribute("class", "kg-page-badge");
    badge.textContent = `p.${n.page}`;
    g.appendChild(badge);
  }

  const t = document.createElementNS(NS, "title");
  t.textContent = `${n.label || ""}${n.note ? `\n${n.note}` : ""}`;
  g.appendChild(t);

  g.addEventListener("pointerdown", (ev) => kgPointerDown(ev, n, g));
  g.addEventListener("dblclick", (ev) => { ev.stopPropagation(); startEditLabel(n.id); });
  return g;
}

function kgGroupEl(n) {
  const NS = "http://www.w3.org/2000/svg";
  const w = kgNodeW(n), h = kgNodeH(n);
  const g = document.createElementNS(NS, "g");
  g.setAttribute("class", "kg-group" + (mapState.q && !kgIsHit(n, mapState.q) ? " dim" : ""));
  g.setAttribute("transform", `translate(${n.x}, ${n.y})`);
  const rect = document.createElementNS(NS, "rect");
  rect.setAttribute("x", String(-w / 2));
  rect.setAttribute("y", String(-h / 2));
  rect.setAttribute("width", String(w));
  rect.setAttribute("height", String(h));
  rect.setAttribute("rx", "15");
  rect.setAttribute("class", "kg-group-box");
  g.appendChild(rect);
  const text = document.createElementNS(NS, "text");
  text.setAttribute("y", "4");
  text.setAttribute("text-anchor", "middle");
  text.setAttribute("class", "kg-group-label");
  // 远看时字号按缩放反比放大：屏幕上始终约 13px，否则 25% 下只剩 3px 糊点
  if (mapState.zoom < 0.6) text.style.fontSize = (13 / mapState.zoom).toFixed(1) + "px";
  text.textContent = n.label || "";
  g.appendChild(text);
  return g;
}

/* ---------------- 交互：拖动 / 选中 / 连线 ---------------- */

function kgPointerDown(ev, n, gEl) {
  if (mapState.editing) return;
  ev.stopPropagation();
  // 连线模式：点两下选两个节点
  if (mapState.linkKind) {
    if (mapState.linkFrom === null) {
      mapState.linkFrom = n.id;
      flashHint(`再点一个节点，画出「${KG_KIND_LABEL[mapState.linkKind]}」连线`);
      renderMap();
      return;
    }
    if (mapState.linkFrom === n.id) { mapState.linkFrom = null; renderMap(); return; }
    const from = mapState.linkFrom, kind = mapState.linkKind;
    mapState.linkFrom = null;
    api(`/api/courses/${mapState.courseId}/map/edges`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ from_id: from, to_id: n.id, kind }),
    }).then((r) => {
      if (!r.duplicate && r.id) mapState.edges.push(r);
      renderMap();
    }).catch((err) => toast(`连线失败：${err.message}`));
    return;
  }

  mapState.sel = n.id;
  renderMapSelTools();
  renderMap();

  // 拖动（画布用 viewBox 缩放，位移要按 zoom 还原成用户坐标）
  const start = { x: ev.clientX, y: ev.clientY, nx: n.x, ny: n.y };
  const z = mapState.zoom || 1;
  let moved = false;
  const gNode = $("#kg-svg").querySelector(`.kg-node[data-id="${n.id}"]`);
  const target = gNode || gEl;

  const onMove = (e) => {
    const dx = (e.clientX - start.x) / z, dy = (e.clientY - start.y) / z;
    if (!moved && Math.abs(dx) + Math.abs(dy) < 3) return;
    moved = true;
    n.x = Math.round(start.nx + dx);
    n.y = Math.max(0, Math.round(start.ny + dy));
    target.setAttribute("transform", `translate(${n.x}, ${n.y})`);
  };
  const onUp = () => {
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    if (!moved) return;
    // 拖完重排：连线要跟着走，分区底板的包围盒也可能变
    api(`/api/map/nodes/${n.id}`, {
      method: "PATCH", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ x: n.x, y: n.y }),
    }).catch(() => {});
    renderMap();
  };
  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
}

function renderMapSelTools() {
  const n = mapState.nodes.find((x) => x.id === mapState.sel);
  const bar = $("#kg-tools");
  if (!n) { bar.classList.add("hidden"); return; }
  bar.classList.remove("hidden");
  $("#kg-sel-label").textContent = n.label || "（空）";
  $("#kg-sel-note").textContent = n.note || "";
  const go = $("#kg-goto");
  go.classList.toggle("hidden", !(n.material_id && n.page));
  go.textContent = n.page ? `去原文 p.${n.page}` : "去原文";
}

/* ---------------- 编辑文字 ---------------- */

function startEditLabel(nid) {
  const n = mapState.nodes.find((x) => x.id === nid);
  if (!n || n.is_group) return;          // 主题簇名不改：改了和分区对不上
  mapState.editing = nid;
  const g = $("#kg-svg").querySelector(`.kg-node[data-id="${nid}"]`);
  if (!g) return;
  const fo = g.querySelector("foreignObject");
  fo.innerHTML = "";
  const input = document.createElement("input");
  input.className = "kg-label-input";
  input.value = n.label || "";
  fo.appendChild(input);
  input.focus();
  input.select();

  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    mapState.editing = null;
    const val = input.value.trim().slice(0, 80);
    if (save && val && val !== n.label) {
      try {
        await api(`/api/map/nodes/${nid}`, {
          method: "PATCH", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ label: val }),
        });
        n.label = val;
      } catch (e) {
        toast(`保存失败：${e.message}`);
      }
    }
    renderMap();
    renderMapSelTools();     // 工具条上的名字要跟着改
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); finish(true); }
    if (e.key === "Escape") { e.preventDefault(); finish(false); }
  });
  input.addEventListener("blur", () => finish(true));
}

/* ---------------- 节点 / 连线的增删 ---------------- */

async function kgAddNode(parentId = 0, preset = {}) {
  const src = mapState.nodes.find((n) => n.id === parentId);
  const node = await api(`/api/courses/${mapState.courseId}/map/nodes`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      label: preset.label || "新知识点",
      note: preset.note || "",
      material_id: preset.material_id || (src ? src.material_id : ""),
      page: preset.page || (src ? src.page : 0),
      parent_id: parentId || 0,
      x: src ? src.x : 60,
      y: src ? src.y + 90 : 80,
    }),
  });
  mapState.nodes.push(node);
  mapState.sel = node.id;
  renderMapSelTools();
  renderMap();
  // 父子关系落成一条「属于」连线：图上画出来的线必须都能点掉，
  // 隐式父子线既删不掉也说不清
  if (parentId) {
    try {
      const e = await api(`/api/courses/${mapState.courseId}/map/edges`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ from_id: parentId, to_id: node.id, kind: "belongs" }),
      });
      if (e && e.id && !e.duplicate) mapState.edges.push(e);
    } catch (err) { /* 连线失败不影响节点本身 */ }
  }
  renderMap();
  startEditLabel(node.id);
}

function kgDeleteSelected() {
  const n = mapState.nodes.find((x) => x.id === mapState.sel);
  if (!n) return;
  const kids = mapState.nodes.filter((x) => x.parent_id === n.id).length;
  const msg = kids ? `「${n.label}」下面还有 ${kids} 个子节点，会一起删掉。确定？` : `删除「${n.label}」？`;
  if (!confirm(msg)) return;
  api(`/api/map/nodes/${n.id}`, { method: "DELETE" })
    .then(async () => {
      mapState.sel = null;
      await loadMapKeepCourse();
    })
    .catch((e) => toast(`删除失败：${e.message}`));
}

async function loadMapKeepCourse() {
  const data = await api(`/api/courses/${mapState.courseId}/map`);
  mapState.nodes = data.nodes || [];
  mapState.edges = data.edges || [];
  renderMapSelTools();
  renderMap();
}

/* ---------------- 工具条 ---------------- */

function flashHint(text, ms = 4000) {
  const el = $("#kg-hint");
  if (!text) { el.classList.add("hidden"); el.textContent = ""; return; }
  el.classList.remove("hidden");
  el.textContent = text;
  clearTimeout(flashHint._t);
  flashHint._t = setTimeout(() => { el.classList.add("hidden"); el.textContent = ""; }, ms);
}

$("#dash-map").onclick = guard("打开知识图", openMap);
$("#kg-back").onclick = () => showHome();
$("#kg-switch").onclick = guard("换课程", () => {
  mapState.courseId = null;
  $("#kg-panel").classList.add("hidden");
  $("#kg-pick").classList.remove("hidden");
  $("#kg-switch").classList.add("hidden");
  renderMapCoursePicker();
});

/* 缩放：几百个点要能一眼看全，也要能凑近看 */
function setKgZoom(z) {
  mapState.zoom = Math.max(0.25, Math.min(1.6, Math.round(z * 100) / 100));
  $("#kg-zoom-pct").textContent = Math.round(mapState.zoom * 100) + "%";
  renderMap();
}
$("#kg-zoom-in").onclick = guard("放大", () => setKgZoom(mapState.zoom + 0.1));
$("#kg-zoom-out").onclick = guard("缩小", () => setKgZoom(mapState.zoom - 0.1));
$("#kg-zoom-pct").onclick = guard("恢复 100%", () => setKgZoom(1));

let kgSearchTimer = null;
$("#kg-search").addEventListener("input", (e) => {
  mapState.q = (e.target.value || "").trim().toLowerCase();
  clearTimeout(kgSearchTimer);
  kgSearchTimer = setTimeout(renderMap, 140);
});

$("#kg-add-node").onclick = guard("加节点", () => kgAddNode(0));
$("#kg-add-child").onclick = guard("加子节点", () => {
  if (!mapState.sel) return toast("先点一个节点");
  kgAddNode(mapState.sel);
});
$("#kg-edit-label").onclick = guard("改文字", () => {
  if (!mapState.sel) return toast("先点一个节点");
  startEditLabel(mapState.sel);
});
$("#kg-goto").onclick = guard("去原文", () => {
  const n = mapState.nodes.find((x) => x.id === mapState.sel);
  if (!n || !n.material_id) return;
  openImmersive({ id: n.material_id, orig_name: "", ext: "pdf" }, n.page || 1);
});
$("#kg-del-node").onclick = guard("删除节点", kgDeleteSelected);

for (const btn of document.querySelectorAll("#kg-kinds [data-kind]")) {
  btn.onclick = guard("连线模式", () => {
    const kind = btn.dataset.kind;
    if (mapState.linkKind === kind) {          // 再点一次退出
      mapState.linkKind = null;
      mapState.linkFrom = null;
      flashHint("");
    } else {
      mapState.linkKind = kind;
      mapState.linkFrom = null;
      flashHint(`点两个节点，画出「${KG_KIND_LABEL[kind]}」连线（Esc 取消）`);
    }
    document.querySelectorAll("#kg-kinds [data-kind]").forEach((b) =>
      b.classList.toggle("btn-primary", b.dataset.kind === mapState.linkKind));
    renderMap();
  });
}

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (mapState.linkKind) {
    mapState.linkKind = null; mapState.linkFrom = null; flashHint("");
    document.querySelectorAll("#kg-kinds [data-kind]").forEach((b) => b.classList.remove("btn-primary"));
    renderMap();
  }
});

/* ---------------- 从速查表长图 ---------------- */

$("#kg-from-cheat").onclick = guard("从速查表生成", async () => {
  if (!mapState.courseId) return;
  if (mapState.nodes.length && !confirm("会按速查表重建整张图（现有节点和连线都会被替换），继续？")) return;
  const btn = $("#kg-from-cheat");
  btn.disabled = true; btn.textContent = "生成中…";
  flashHint("正在按速查表分主题、找关系，几十秒到一两分钟…");
  try {
    const r = await api(`/api/courses/${mapState.courseId}/map/from-cheat`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ replace: true }),
    });
    mapState.nodes = r.map.nodes || [];
    mapState.edges = r.map.edges || [];
    mapState.sel = null;
    mapState.zoom = 1;
    $("#kg-zoom-pct").textContent = "100%";
    renderMap();
    renderMapSelTools();
    flashHint("");
    toast(`长出了 ${r.nodes} 个知识点、${r.edges} 条连线`);
  } catch (e) {
    flashHint("");
    toast(`生成失败：${e.message}`);
  } finally {
    btn.disabled = false; btn.textContent = "从速查表生成";
  }
});

/* ---------------- 按资料起草（旧路径，留给没有速查表的课） ---------------- */

$("#kg-draft").onclick = guard("按资料起草", async () => {
  if (!mapState.courseId) return;
  let mats;
  try { mats = await api(`/api/materials/all`); } catch (e) { return toast(e.message); }
  const mine = mats.filter((m) => m.course_id === mapState.courseId && m.status === "ready");
  const box = $("#kg-mat-list");
  box.innerHTML = "";
  if (!mine.length) {
    box.innerHTML = `<div class="material-empty">这门课还没有已解析的资料</div>`;
    openModal("#modal-kg-draft");
    return;
  }
  // 记住上次勾了哪几份：下次进来不用重挑
  let saved = [];
  try { saved = JSON.parse(storage.get(`kg-draft-${mapState.courseId}`) || "[]"); } catch (e) { saved = []; }
  for (const m of mine) {
    const row = document.createElement("label");
    row.className = "kg-mat-row";
    row.innerHTML = `<input type="checkbox" value="${esc(m.id)}"`
      + (saved.includes(m.id) ? " checked" : "") + `>
      <span>${esc(m.orig_name)}</span>`;
    box.appendChild(row);
  }
  openModal("#modal-kg-draft");
});

$("#kg-draft-go").onclick = guard("生成原图", async () => {
  const box = $("#kg-mat-list");
  const ids = [...box.querySelectorAll("input:checked")].map((i) => i.value);
  if (!ids.length) return toast("先勾选至少一份资料");
  storage.set(`kg-draft-${mapState.courseId}`, JSON.stringify(ids));
  const btn = $("#kg-draft-go");
  btn.disabled = true; btn.textContent = "生成中…";
  try {
    const r = await api(`/api/courses/${mapState.courseId}/map/draft`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ material_ids: ids }),
    });
    mapState.nodes = r.map.nodes || [];
    mapState.edges = r.map.edges || [];
    closeModal("#modal-kg-draft");
    renderMap();
    toast(`已加入 ${r.added} 个节点`);
  } catch (e) {
    toast(`生成失败：${e.message}`);
  } finally {
    btn.disabled = false; btn.textContent = "生成";
  }
});

/* 工具域视图：均分计算 / HandBook / 待办 / 沉浸模式 / 资料总库 */
// ---------- 均分计算 ----------
const gradeEdit = new Set();  // 处于编辑状态的专业课 id

// 入口统一收到主页面板上，侧栏不再放这些按钮 —— 所以这里是具名函数，
// 由主页的 #dash-grades 直接调用（以前是「点主页 → 转发点击侧栏按钮」）
function openGrades() {
  courseState.currentId = null;
  showView("grade");
  renderGrades();
}
$("#dash-grades").onclick = guard("打开均分计算", openGrades);
$("#btn-back-grade").onclick = () => showHome();

/* 课程总分只在**所有考核项都出分**时才算。

   以前的算法是「把已有分数的项按权重归一化」，于是 CSI101 只出了占 30% 的
   Class test（94 分）、期末占 70% 还没考，卡片上就写着「课程总分：94.0」。
   那不是总分，是「已出分项的加权平均」，放在这里只会误导。
   权重为 0 的项不影响总分，也不要求出分。 */
function gradeStats(list) {
  let w = 0, s = 0, scored = 0, need = 0;
  for (const it of list) {
    const wt = Number(it.weight) || 0;
    if (wt <= 0) continue;
    need++;
    const sc = it.score;
    const has = sc !== "" && sc !== null && sc !== undefined && !isNaN(Number(sc));
    if (has) { scored++; w += wt; s += wt * Number(sc); }
  }
  const complete = need > 0 && scored === need;
  return { total: complete && w ? s / w : null, scored, need };
}

function gradeTotalHtml(st) {
  if (st.total != null) return `课程总分：<b>${st.total.toFixed(1)}</b>`;
  if (!st.need) return `<span class="muted">待录入分数</span>`;
  return `<span class="muted">待出分 ${st.scored}/${st.need} 项</span>`;
}

function refreshOverall() {
  let sw = 0, ss = 0, cnt = 0, pending = 0;
  document.querySelectorAll(".grade-card").forEach(el => {
    const cr = Number(el.dataset.credits) || 0;
    const tt = el.dataset.total;
    if (tt === "") { pending++; return; }   // 没出齐的课不进均分（没填学分也一样等）
    if (cr > 0) { sw += cr; ss += cr * Number(tt); cnt++; }
  });
  $("#overall-score").textContent = sw ? (ss / sw).toFixed(2) : "-";
  $("#overall-note").textContent = sw
    ? `已计入 ${cnt} 门课${pending ? `，另有 ${pending} 门待出分未计入` : ""}，总学分 ${sw}`
    : (pending ? `${pending} 门课还没出齐分，出齐后自动计算` : "录入分数和学分后自动计算");
}

async function renderGrades() {
  const box = $("#grade-list");
  box.innerHTML = `<div class="material-empty">加载中…</div>`;
  const majors = courseState.list.filter(c => c.code !== "UNFILED" && (c.course_group || "major") === "major");
  box.innerHTML = "";
  if (!majors.length) {
    box.innerHTML = `<div class="material-empty">还没有专业课。先在课程编辑里把分组设为专业课并填写学分</div>`;
    return;
  }
  for (const c of majors) {
    const comps = await api(`/api/courses/${c.id}/assessments`);
    box.appendChild(gradeCard(c, comps));
  }
  refreshOverall();
}

function gradeCard(c, comps) {
  const editing = gradeEdit.has(c.id);
  const card = document.createElement("div");
  card.className = "panel grade-card";
  card.innerHTML = `
    <div class="grade-head">
      <div class="grade-title">
        <b>${esc(c.code)}</b> <span class="muted">${esc(c.name || "")}</span>
        <label class="credit-label">学分
          ${editing
            ? `<input type="number" class="input input-sm g-credits" min="0" step="2.5" value="${c.credits || ""}" placeholder="0">`
            : `<b>${c.credits || 0}</b>`}
        </label>
      </div>
      <div class="grade-tools">
        <span class="g-total"></span>
        ${editing
          ? `<button class="btn btn-primary btn-sm g-save">保存</button>
             <button class="btn btn-ghost btn-sm g-cancel">取消</button>`
          : `<button class="btn btn-outline btn-sm g-edit">编辑</button>`}
      </div>
    </div>
    <div class="grade-note muted">${editing
      ? "编辑中：修改学分、权重、得分后点「保存」才生效"
      : "HandBook 在课程页的「HandBook」标签页上传扫描；点「编辑」修改内容。"}</div>
    <table class="grade-table">
      <thead><tr><th>考核构成</th><th>权重 %</th><th>得分</th><th>小计</th><th></th></tr></thead>
      <tbody></tbody>
    </table>
    ${editing ? `<button class="btn btn-ghost btn-sm g-add">＋ 添加考核项</button>` : ""}`;
  const tbody = card.querySelector("tbody");

  function readItems() {
    return [...tbody.querySelectorAll("tr")].map(tr => ({
      name: tr.querySelector(".c-name").value,
      weight: tr.querySelector(".c-weight").value,
      score: tr.querySelector(".c-score").value,
    }));
  }

  function refreshCard() {
    // 小计列
    [...tbody.querySelectorAll("tr")].forEach(tr => {
      const sc = tr.querySelector(".c-score").value;
      const w = Number(tr.querySelector(".c-weight").value) || 0;
      const n = Number(sc);
      tr.querySelector(".c-sub").textContent = (sc !== "" && !isNaN(n)) ? (n * w / 100).toFixed(1) : "";
    });
    const st = gradeStats(readItems());
    card.querySelector(".g-total").innerHTML = gradeTotalHtml(st);
    card.dataset.total = st.total == null ? "" : st.total;
    card.dataset.credits = Number(card.querySelector(".g-credits").value) || 0;
    refreshOverall();
  }

  if (!editing) {
    // 常态：纯展示，不可编辑
    card.dataset.credits = c.credits || 0;
    const st = gradeStats(comps);
    for (const it of comps) {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${esc(it.name)}</td>
        <td>${it.weight}%</td>
        <td>${it.score == null ? `<span class="muted">未出分</span>` : it.score}</td>
        <td class="c-sub">${it.score == null ? "" : (it.score * it.weight / 100).toFixed(1)}</td>
        <td></td>`;
      tbody.appendChild(tr);
    }
    if (!comps.length) tbody.innerHTML = `<tr><td colspan="5" class="muted">暂无考核项：点「编辑」手工添加，或在课程页上传 HandBook 扫描</td></tr>`;
    card.querySelector(".g-total").innerHTML = gradeTotalHtml(st);
    card.dataset.total = st.total == null ? "" : st.total;
    card.querySelector(".g-edit").onclick = () => { gradeEdit.add(c.id); renderGrades(); };
  } else {
    const mkRow = (it = { name: "", weight: "", score: "" }) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td><input class="input input-sm c-name" value="${esc(it.name)}" placeholder="如 Coursework 1"></td>
        <td><input class="input input-sm c-weight" type="number" min="0" max="100" step="1" value="${it.weight}"></td>
        <td><input class="input input-sm c-score" type="number" min="0" max="100" step="0.5" value="${it.score ?? ""}" placeholder="未出分"></td>
        <td class="c-sub muted"></td>
        <td><button class="btn btn-danger btn-sm c-del">删除</button></td>`;
      tr.querySelector(".c-del").onclick = () => { tr.remove(); refreshCard(); };
      tr.querySelectorAll("input").forEach(inp => inp.addEventListener("input", refreshCard));
      return tr;
    };
    (comps.length ? comps : [{ name: "", weight: "", score: "" }]).forEach(it => tbody.appendChild(mkRow(it)));
    card.querySelector(".g-add").onclick = () => { tbody.appendChild(mkRow()); refreshCard(); };
    card.querySelector(".g-cancel").onclick = () => { gradeEdit.delete(c.id); renderGrades(); };
    card.querySelector(".g-save").onclick = async () => {
      const items = readItems().map(it => ({
        name: (it.name || "").trim() || "未命名",
        weight: Number(it.weight) || 0,
        score: it.score === "" ? null : Number(it.score),
      }));
      const cr = Number(card.querySelector(".g-credits").value) || 0;
      try {
        await api(`/api/courses/${c.id}/assessments`, {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ items }),
        });
        c.credits = cr;
        await api(`/api/courses/${c.id}`, {
          method: "PATCH", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ credits: cr }),
        });
        toast("已保存");
        gradeEdit.delete(c.id);
        await renderGrades();
      } catch (e) {
        toast(`保存失败：${e.message}`);
      }
    };
  }
  return card;
}

// ---------- 课程页 HandBook ----------
async function renderHandbook() {
  if (!courseState.currentId) return;
  const info = await api(`/api/courses/${courseState.currentId}/handbook/info`);
  $("#hb-read").classList.toggle("hidden", !info.has);
  const comps = await api(`/api/courses/${courseState.currentId}/assessments`);
  const editing = !!courseState.hbEdit;
  $("#hb-rescan").classList.toggle("hidden", !info.has || editing);   // 有手册且不在编辑态才给重扫
  $("#btn-hb-edit").classList.toggle("hidden", editing);
  $("#btn-hb-save").classList.toggle("hidden", !editing);
  $("#btn-hb-cancel").classList.toggle("hidden", !editing);
  $("#hb-add").classList.toggle("hidden", !editing);
  $("#hb-note").textContent = editing
    ? "编辑中：修改后点「保存」才生效"
    : (info.has
      ? "HandBook 是学习指引：可随时点「阅读手册」查看原文；重新上传会重新扫描并覆盖考核构成（分数留空）。"
      : "HandBook 是学习指引：上传后 AI 扫描考核构成作预填，帮你理清这门课要做什么、各占多少分。");
  const tbody = $("#hb-tbody");
  tbody.innerHTML = "";



  if (!editing) {
    for (const it of comps) {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${esc(it.name)}</td>
        <td>${it.weight}%</td>
        <td>${it.score == null ? `<span class="muted">未出分</span>` : it.score}</td>
        <td class="c-sub">${it.score == null ? "" : (it.score * it.weight / 100).toFixed(1)}</td>
        <td></td>`;
      tbody.appendChild(tr);
    }
    if (!comps.length) tbody.innerHTML = `<tr><td colspan="5" class="muted">暂无考核项：点「编辑」手工添加，或上传 HandBook 扫描</td></tr>`;
    return;
  }

  const mkRow = (it = { name: "", weight: "", score: "" }) => {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><input class="input input-sm c-name" value="${esc(it.name)}" placeholder="如 Coursework 1"></td>
      <td><input class="input input-sm c-weight" type="number" min="0" max="100" step="1" value="${it.weight}"></td>
      <td><input class="input input-sm c-score" type="number" min="0" max="100" step="0.5" value="${it.score ?? ""}" placeholder="未出分"></td>
      <td class="c-sub muted"></td>
      <td><button class="btn btn-danger btn-sm c-del">删除</button></td>`;
    const upd = () => {
      const sc = Number(tr.querySelector(".c-score").value);
      const w = Number(tr.querySelector(".c-weight").value) || 0;
      const has = tr.querySelector(".c-score").value !== "";
      tr.querySelector(".c-sub").textContent = (has && !isNaN(sc)) ? (sc * w / 100).toFixed(1) : "";
    };
    tr.querySelectorAll("input").forEach(inp => inp.addEventListener("input", upd));
    tr.querySelector(".c-del").onclick = () => tr.remove();
    return tr;
  };
  (comps.length ? comps : [{ name: "", weight: "", score: "" }]).forEach(it => tbody.appendChild(mkRow(it)));
  $("#hb-add").onclick = () => tbody.appendChild(mkRow());
}

$("#btn-hb-edit").onclick = () => { courseState.hbEdit = true; renderHandbook(); };

// 重新扫描：对已上传的 HandBook 重跑 AI 扫描（考核构成 + DDL → 待办），不必重新上传。
// DDL 待办按「名称+日期」去重，重复点这个按钮不会刷出重复待办。
$("#hb-rescan").onclick = guard("重新扫描 HandBook", async () => {
  if (!courseState.currentId) return;
  const btn = $("#hb-rescan");
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = "扫描中…";
  try {
    const r = await api(`/api/courses/${courseState.currentId}/handbook/scan`, { method: "POST" });
    const parts = [`考核 ${r.components.length} 项`];
    parts.push(r.added_todos ? `新增待办 ${r.added_todos} 条` : "待办无新增");
    toast(`扫描完成：${parts.join("，")}${r.note ? "。" + r.note : ""}`);
    renderHandbook();
  } catch (e) {
    toast("扫描失败：" + (e.message || e));
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
});
$("#btn-hb-cancel").onclick = () => { courseState.hbEdit = false; renderHandbook(); };
$("#btn-hb-save").onclick = async () => {
  const items = [...document.querySelectorAll("#hb-tbody tr")].map(tr => ({
    name: (tr.querySelector(".c-name").value || "").trim() || "未命名",
    weight: Number(tr.querySelector(".c-weight").value) || 0,
    score: tr.querySelector(".c-score").value === "" ? null : Number(tr.querySelector(".c-score").value),
  }));
  try {
    await api(`/api/courses/${courseState.currentId}/assessments`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ items }),
    });
    toast("已保存");
    courseState.hbEdit = false;
    renderHandbook();
  } catch (e) {
    toast(`保存失败：${e.message}`);
  }
};

$("#hb-upload-btn").onclick = () => $("#hb-file").click();
$("#hb-file").addEventListener("change", async () => {
  const f = $("#hb-file").files[0]; $("#hb-file").value = "";
  if (!f || !courseState.currentId) return;
  const note = $("#hb-note");
  note.textContent = `正在扫描「${f.name}」…（约 10-30 秒）`;
  const fd = new FormData();
  fd.append("file", f);
  try {
    const r = await api(`/api/courses/${courseState.currentId}/handbook`, { method: "POST", body: fd });
    note.textContent = r.note || (r.components.length ? `扫描到 ${r.components.length} 个考核项，已预填（分数需自己录入）` : "未扫描到考核构成，请手工添加");
    if (r.note) toast(r.note, 4000);
    courseState.hbEdit = false;
    renderHandbook();
  } catch (err) {
    note.textContent = `扫描失败：${err.message}`;
  }
});

$("#hb-read").onclick = async () => {
  const info = await api(`/api/courses/${courseState.currentId}/handbook/info`);
  if (!info.has) return toast("还未上传 HandBook");
  if (info.ext === "docx") {
    pvSetDocxMode(true);
    $("#pdf-viewer").classList.remove("hidden");
    $("#pv-loading").classList.remove("hidden");
    $("#pv-loading").textContent = "加载中…";
    $("#pv-title").textContent = "HandBook";
    pv.doc = null;
    try {
      const r = await api(`/api/courses/${courseState.currentId}/handbook/html`);
      $("#pv-html").innerHTML = r.html || "<p>（空文档）</p>";
      $("#pv-loading").classList.add("hidden");
      $("#pv-scroll").scrollTop = 0;
    } catch (err) { $("#pv-loading").textContent = `加载失败：${err.message}`; }
  } else {
    $("#pdf-viewer").classList.remove("hidden");
    $("#pv-loading").classList.remove("hidden");
    $("#pv-loading").textContent = "加载中…";
    $("#pv-title").textContent = "HandBook";
    pvSetDocxMode(false);
    try {
      pv.doc = await pdfjsLib.getDocument({ url: `/api/courses/${courseState.currentId}/handbook/file` }).promise;
      pv.doc._materialId = "handbook_" + courseState.currentId;
      $("#pv-total").textContent = pv.doc.numPages;
      pv.page = 1; $("#pv-page-input").value = 1;
      $("#pv-loading").classList.add("hidden");
      renderPage();
    } catch (err) { $("#pv-loading").textContent = `加载失败：${err.message}`; }
  }
};

// ---------- 待办事项 ----------
function openTodos() {
  courseState.currentId = null;
  showView("todo");
  loadTodos();
}
$("#home-todo-go").onclick = guard("打开待办事项", openTodos);   // 主页「全部管理」
$("#btn-back-todo").onclick = () => showHome();

async function loadTodos() {
  const todos = await api("/api/todos");
  const box = $("#todo-list");
  box.innerHTML = "";
  if (!todos.length) { box.innerHTML = `<div class="material-empty">还没有待办，添加一条吧</div>`; return; }
  const now = Date.now();
  const manual = todoSortMode() === "manual";
  const sortBtn = $("#todo-sort");
  if (sortBtn) sortBtn.textContent = manual ? "排序：手动" : "排序：按 DDL";
  fillTodoCourseSelect($("#todo-course"));
  for (const td of todoOrder(todos)) {
    const row = document.createElement("div");
    row.className = "todo-row" + (td.done ? " todo-done" : "");
    row.dataset.sortId = td.id;
    row.title = manual ? "可拖动调整顺序" : "当前按 DDL 排序；切到「手动」后可拖动";
    row.innerHTML = todoRowHtml(td, now, manual);
    row.querySelector(".todo-check").onchange = async (e) => {
      await api(`/api/todos/${td.id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ done: e.target.checked }) });
      loadTodos();
    };
    row.querySelector(".todo-del").onclick = async () => {
      await api(`/api/todos/${td.id}`, { method: "DELETE" });
      loadTodos();
    };
    box.appendChild(row);
  }
  if (manual) {
    makeSortable(box, (ids) => {
      api("/api/todos/reorder", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids }),
      }).catch(() => toast("排序保存失败"));
    });
  }
}

$("#todo-sort").onclick = () => {
  todoSetSortMode(todoSortMode() === "due" ? "manual" : "due");
  loadTodos();
};

$("#todo-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const content = $("#todo-input").value.trim();
  if (!content) return toast("事项内容不能为空");
  await api("/api/todos", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      content,
      due: $("#todo-due").value,
      course_id: $("#todo-course").value,
    }) });
  $("#todo-input").value = ""; $("#todo-due").value = ""; $("#todo-course").value = "";
  loadTodos();
});



// ---------- 沉浸模式（上课专用） ----------
// 注释只出中文：原文是英语或西班牙语都译成中文讲解。
// 以前按语言分三套生成，用户反馈「西语/英语注释看着费劲」——他自己能读英文 PPT，
// 需要的只是中文解释，所以统一中文，不再有语言切换。
const NOTE_LANG_LABEL = { zh: "中文" };
function immLangPref() {
  return "zh";
}

const imm = { mid: null, courseId: null, doc: null, page: 1, total: 0,
              notes: {}, status: null, poll: null, editing: false,
              lang: "zh", scale: 1, fitWidth: true,
              zoomAnchor: null,      // 缩放时「指针下的那个点」，渲染完用它校正滚动
              renderScale: 0,        // 画布上「当前这张图」对应的显示 scale
              bitmapScale: 0,        // 位图实际渲染到的比例（比显示高，留给下一次放大）
              renderTask: null };    // 正在跑的 pdf.js 渲染，新的一轮要把它取消

async function openImmersive(m, startPage = 0) {   // startPage=0 表示接着上次读
  clearTimeout(immPrefetchTimer); immPrefetch = null;   // 别把上一份的位图贴到这一份上
  Object.assign(imm, { mid: m.id, courseId: m.course_id, doc: null, page: startPage,
                       total: 0, notes: {}, status: null, editing: false,
                       lang: immLangPref(),
                       scale: 1, fitWidth: true,      // 每份资料默认「适应宽度」
                       zoomAnchor: null, renderScale: 0, bitmapScale: 0, renderTask: null });
  // 上一份可能是缩放到一半关掉的：残留的预览变换会让新文件以旧比例显示一瞬
  const st0 = $("#imm-canvas") && $("#imm-canvas").closest(".ink-stage");
  if (st0) { st0.style.transform = ""; st0.style.willChange = ""; }
  $("#imm-title").textContent = m.orig_name;
  $("#imm-progress").textContent = "";
  // 「回到对话」只在本次是从问答引用跳过来时出现。
  // citeReturnTarget 是「一次性信号」：这里读完立刻清空，
  // 否则下次从资料库直接打开同一份 PDF，也会莫名其妙冒出这个按钮。
  imm.backTarget = (citeReturnTarget && citeReturnTarget.isConnected) ? citeReturnTarget : null;
  citeReturnTarget = null;
  $("#imm-back-chat").classList.toggle("hidden", !imm.backTarget);
  immApplyCols();                                    // 恢复上次的栏折叠状态
  $("#imm-total").textContent = "";
  $("#immersive").classList.remove("hidden");
  $("#imm-note").innerHTML = `<span class="muted">加载中…</span>`;
  loadNoteInto(m.id, $("#imm-note-body"), $("#imm-note-status"));   // 我的笔记（与阅读器同一份）
  try {
    const res = await fetch(`/api/materials/${m.id}/pdf`);
    const data = await res.arrayBuffer();
    imm.doc = await pdfjsLib.getDocument({ data }).promise;
    imm.total = imm.doc.numPages;
    $("#imm-total").textContent = `/ ${imm.total}`;
    if (!imm.page) imm.page = (await loadProgress(m.id)) || 1;   // 续读记忆
    imm.page = Math.min(Math.max(1, imm.page), imm.total);
    $("#imm-page-input").value = imm.page;
    inkAttach("#imm-ink-stage", m.id, $("#imm-ink-status"), () => imm.page);
    // 目录（内嵌书签）：后台加载，不阻塞首屏渲染
    loadOutline(m.id).then(items => {
      renderOutline($("#imm-toc-list"), items, imm.page, (page) => { if (page) immGo(page); });
    });
    await renderImmPage();
    await inkGotoPage(imm.page);
  } catch (err) {
    $("#imm-note").innerHTML = `<span class="muted">课件加载失败：${esc(err.message)}</span>`;
    return;
  }
  await refreshImmNotes();
  // 打开界面**不**自动生成注释（原先每次打开都会触发全量补齐，白耗 API 额度）。
  // 但如果别处正在跑（比如列表页点了「注释」），就跟着轮询把进度刷出来。
  if (imm.status && imm.status.running) startImmPoll();
}

function startImmPoll() {
  stopImmPoll();
  imm.poll = setInterval(async () => {
    const st = await refreshImmNotes();
    if (st && !st.running && Object.keys(imm.notes).length >= (st.total || 0)) stopImmPoll();
  }, 2500);
}
function stopImmPoll() {
  if (imm.poll) { clearInterval(imm.poll); imm.poll = null; }
}
function closeImmersive() {
  stopImmPoll();
  flushNote();                                   // 未保存的笔记立即落盘
  inkFlush();
  $("#immersive").classList.add("hidden");
  imm.doc = null;
  // 预取的位图属于这份文档，留着只会占内存，也可能贴到下一份文档上
  clearTimeout(immPrefetchTimer);
  immPrefetch = null;
}
$("#imm-close").onclick = closeImmersive;

// 右栏页签：本页注释 / 我的笔记（目录已独立到左侧栏）
function immShowPane(which) {
  for (const k of ["ai", "mine"]) {              // 页签与面板同源，以后加页签只改这一处
    $(`#imm-tab-${k}`).classList.toggle("active", which === k);
    $(`#imm-pane-${k}`).classList.toggle("hidden", which !== k);
  }
}
$("#imm-tab-ai").onclick = guard("看本页注释", () => immShowPane("ai"));
$("#imm-tab-mine").onclick = guard("看我的笔记", () => immShowPane("mine"));
// 界面内只补**当前页**：全量补齐交给列表页的「注释」按钮 ——
// 同一件事做两个入口没有意义
$("#imm-note-gen").onclick = guard("生成本页注释", async () => {
  if (!imm.mid || !imm.page) return;
  const page = imm.page;
  const langLabel = NOTE_LANG_LABEL[imm.lang] || "中文";
  toast(`正在生成第 ${page} 页的${langLabel}注释…`);
  try {
    const r = await api(`/api/materials/${imm.mid}/notes/${page}/generate?lang=${imm.lang}`, { method: "POST" });
    // 后端返回 {page, content, edited}；兼容旧版的裸字符串，生成后立即显示，无需退出重进
    imm.notes[page] = (r.note && typeof r.note === "object") ? r.note : { page, content: r.note, edited: 0 };
    // 同步刷新列表里的「已注释 N 页」
    for (const m of materialState.list) {
      if (m.id === imm.mid) m.notes_count = Object.keys(imm.notes).length;
    }
    renderImmNote();
    toast(`第 ${page} 页${langLabel}注释已生成`);
  } catch (e) {
    toast("生成失败：" + (e.message || e));
  }
});

// 整份补齐：给当前语言的整份课件生成注释（西语/英文没有注释时一次补齐，
// 不必一页页点）。开销大，先确认。
$("#imm-note-gen-all").onclick = guard("生成整份注释", async () => {
  if (!imm.mid) return;
  const langLabel = NOTE_LANG_LABEL[imm.lang] || "中文";
  const have = Object.keys(imm.notes).length;
  const total = imm.total || 0;
  if (total && have >= total) return toast(`这一份的${langLabel}注释已经补全了`);
  const rest = total ? total - have : "若干";
  if (!confirm(`为这份课件补齐${langLabel}注释？\n\n还有约 ${rest} 页没有${langLabel}注释，`
    + `会消耗较多 API 额度，耗时几分钟。已有其他语言的注释不受影响。`)) return;
  try {
    const r = await api(`/api/materials/${imm.mid}/notes/generate?lang=${imm.lang}`, { method: "POST" });
    if (!r.started) return toast("已经在生成中，稍等");
    toast(`${langLabel}注释开始生成，进度显示在顶部`);
    await refreshImmNotes();
    startImmPoll();
  } catch (e) {
    toast("启动失败：" + (e.message || e));
  }
});

// ---------- 左目录栏 / 右注释栏 折叠（状态记在本地）----------
// key 带 v2：默认从「两栏都开」改成「只开笔记」，换 key 新默认才能对已用过的用户生效
const IMM_COLS_KEY = "sls-imm-cols-v2";
function immColEl(which) { return which === "toc" ? $("#imm-toc-col") : $("#imm-right-col"); }
function immApplyCols() {
  // 默认收起目录：它是「按需查」的东西，不占常驻宽度。用户手动展开过就按用户的记
  const on = (storage.get(IMM_COLS_KEY) || "notes").split(",");
  $("#imm-toc-col").classList.toggle("collapsed", !on.includes("toc"));
  $("#imm-right-col").classList.toggle("collapsed", !on.includes("notes"));
}
function immToggleCol(which) {
  immColEl(which).classList.toggle("collapsed");
  const on = ["toc", "notes"].filter(k => !immColEl(k).classList.contains("collapsed"));
  storage.set(IMM_COLS_KEY, on.join(","));
  // 栏宽变了，适应宽度的 PDF 要按新宽度重排（等过渡动画走完再渲染）
  if (imm.doc && imm.fitWidth) setTimeout(() => renderImmPage(), 220);
}
$("#imm-toggle-toc").onclick = guard("切换目录栏", () => immToggleCol("toc"));
$("#imm-toggle-notes").onclick = guard("切换注释栏", () => immToggleCol("notes"));
$("#imm-toc-hide").onclick = guard("收起目录栏", () => immToggleCol("toc"));
$("#imm-notes-hide").onclick = guard("收起右侧栏", () => immToggleCol("notes"));

// 从引用跳过来之后回到那条问答：关阅读器 + 把消息滚到视口中间并闪一下。
// 用 imm.backTarget 而不是全局 citeReturnTarget —— 后者在打开时已被消费清空。
$("#imm-back-chat").onclick = guard("回到对话", () => {
  const target = imm.backTarget;
  closeImmersive();
  if (target && target.isConnected) {
    target.scrollIntoView({ block: "center", behavior: "smooth" });
    target.classList.add("msg-flash");
    setTimeout(() => target.classList.remove("msg-flash"), 1400);
  }
  imm.backTarget = null;
  $("#imm-back-chat").classList.add("hidden");
});

// 键盘：注册到全局分发器（以前这里和阅读器各管一套，导致方向键一次跳两页）
onGlobalKey(({ key, typing }) => {
  if ($("#immersive").classList.contains("hidden")) return false;
  if (key === "Escape") { closeImmersive(); return true; }
  if (typing) return false;                    // 输入框里不拦截任何键：返回 false 才不会 preventDefault
  if (key === "ArrowLeft" || key === "PageUp") { immGo(imm.page - 1); return true; }
  if (key === "ArrowRight" || key === "PageDown") { immGo(imm.page + 1); return true; }
  return false;
});

async function refreshImmNotes() {
  try {
    const r = await api(`/api/materials/${imm.mid}/notes?lang=${imm.lang}`);
    imm.notes = {};
    for (const n of r.notes) imm.notes[n.page] = n;
    imm.status = r.status || { running: false };
  } catch (e) { imm.status = { running: false }; }
  updateImmProgress();
  renderImmNote();
  return imm.status;
}

function updateImmProgress() {
  const st = imm.status || {};
  const el = $("#imm-progress");
  if (!st.total) {
    el.textContent = "";
    el.removeAttribute("title");
    return;
  }
  let txt = `注释 ${st.done || 0}/${st.total}`;
  if (st.running) txt += " 生成中…";
  else if (st.failed) txt += `（${st.failed} 页失败）`;
  else txt += " 已全部生成";
  el.textContent = txt;
  // 悬停看具体失败原因（服务端会记下最后一条）
  const why = st.last_error || st.error;
  if (why) el.title = why; else el.removeAttribute("title");
}

function renderImmNote() {
  const n = imm.notes[imm.page];
  const el = $("#imm-note");
  const langLabel = NOTE_LANG_LABEL[imm.lang] || "中文";
  if (n) {
    el.innerHTML = renderNote(n.content);
    $("#imm-note-edit").classList.remove("hidden");
  } else if (imm.status && imm.status.running) {
    el.innerHTML = `<span class="muted">本页${langLabel}注释生成中…（生成完自动显示）</span>`;
    $("#imm-note-edit").classList.add("hidden");
  } else {
    el.innerHTML = `<span class="muted">本页暂无${langLabel}注释（点上方「生成注释」）</span>`;
    $("#imm-note-edit").classList.add("hidden");
  }
  $("#imm-note-edit-wrap").classList.add("hidden");
}

function renderNote(text) {
  const lines = esc(text).split("\n");
  return lines.map(l => {
    let s = l.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>");
    if (/^【.+】/.test(s)) return `<div class="note-h">${s}</div>`;
    if (/^\s*[•\-]\s/.test(s)) return `<div class="note-li">${s.replace(/^\s*[•\-]\s/, "• ")}</div>`;
    if (/^\s*\d+\.\s/.test(s)) return `<div class="note-li">${s}</div>`;
    return s ? `<div>${s}</div>` : "<div>&nbsp;</div>";
  }).join("");
}

let immRendering = false;
// 位图比显示多画 60% 的像素，放大时可以直接复用，不必重画。
// 单纯调大这个值会让位图内存按平方涨，所以还要配合下面的像素上限。
const IMM_SS = 1.6;
const IMM_MAX_PX = 4200;      // 位图任一边超过这个像素数就不再超采样
/* 位图分辨率够用时，只改显示尺寸（不重画）：缩放变成纯 CSS 操作 */
async function immRelayout(scale) {
  const page = await imm.doc.getPage(imm.page);
  const vp = page.getViewport({ scale });
  const canvas = $("#imm-canvas");
  const wrap = canvas.closest(".imm-left");
  wrap.classList.toggle("is-wide", vp.width > wrap.clientWidth - 32);
  canvas.style.width = vp.width + "px";
  canvas.style.height = vp.height + "px";
  imm.renderScale = scale;
  inkAfterRender();
  // 文本层要按新尺寸重建，但可以让画布先动
  setTimeout(() => renderTextLayer(page, vp), 0);
  immSettleZoom();
  const pct = $("#imm-zoom-pct");
  if (pct) pct.textContent = Math.round(scale * 100) + "%";
}

async function renderImmPage() {
  if (!imm.doc) return;
  // 正在渲染时又缩放：不能直接丢掉这次请求，否则锚点会一直悬着，
  // 等下一次翻页才突然跳一下。排到当前渲染之后再来一次。
  if (immRendering) {
    clearTimeout(immZoomTimer);
    immZoomTimer = setTimeout(renderImmPage, 80);
    return;
  }
  // 位图余量够（不超过 1.4 倍上限，也没缩过头）就只改显示尺寸 —— 一次渲染都不做
  if (imm.zoomAnchor && imm.bitmapScale > 0) {
    const lo = imm.bitmapScale / (IMM_SS * IMM_SS);
    if (imm.scale <= imm.bitmapScale + 1e-6 && imm.scale >= lo) {
      immRendering = true;
      try { await immRelayout(Math.max(0.2, Math.min(imm.scale, 6))); }
      finally { immRendering = false; }
      return;
    }
  }
  immRendering = true;
  const zoomOnly = !!imm.zoomAnchor;      // 纯缩放：不必重建注释面板 / 目录 / 进度
  try {
    const page = await imm.doc.getPage(imm.page);
    const wrap = $("#imm-canvas").closest(".imm-left");
    const base = page.getViewport({ scale: 1 });
    // fitWidth 时按窗口宽度算；手动缩放（触控板捏合 / ±按钮）时用 imm.scale
    if (imm.fitWidth) {
      imm.scale = Math.max(0.25, Math.min((wrap.clientWidth - 40) / base.width, 3));
    }
    const scale = Math.max(0.2, Math.min(imm.scale, 6));
    const viewport = page.getViewport({ scale });
    // retina 屏必须按 devicePixelRatio 放大 canvas 内部尺寸，否则浏览器把低分辨率画布拉伸 → 模糊
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    // 位图按 1.6 倍分辨率渲染：显示尺寸不变（CSS 宽高按 scale），
    // 多出来的像素让「下一次放大」在 1.6 倍以内可以直接复用，不用重画。
    // 这是「每次放大都要重渲染」的根治办法 —— 光靠防抖只能减少次数，不能消除。
    let bmpScale = Math.min(scale * IMM_SS, 8);
    const bmpVp = page.getViewport({ scale: bmpScale });
    // 上限：4 倍缩放时位图能到一万多像素宽，几百 MB 直接卡死
    if (bmpVp.width * dpr > IMM_MAX_PX) {
      bmpScale = Math.max(scale, (IMM_MAX_PX / dpr) / base.width);
    }
    const bmpVp2 = page.getViewport({ scale: bmpScale });
    const canvas = $("#imm-canvas");
    const pxW = Math.round(bmpVp2.width * dpr);
    const pxH = Math.round(bmpVp2.height * dpr);
    // 画布的 CSS 尺寸**必须**等位图就绪再改。渲染期间屏幕上靠 immApplyZoom
    // 留下的 CSS 预览（transform）撑着；如果提前把尺寸改成新的大尺寸，预览比例
    // 会在新尺寸上被再乘一次 —— 画面先「放大过头」，渲完再啪地缩回正确大小，
    // 这就是放大很多时「闪一下」的真正来源（缩越多，过头越狠）。
    const swap = (src) => {
      // 改内部尺寸会清空画布，紧接着贴图，两个动作在同一个任务里完成，
      // 浏览器不会把「空白」那一帧画出来。
      canvas.width = pxW;
      canvas.height = pxH;
      canvas.getContext("2d").drawImage(src, 0, 0);
      // 画布比容器宽时不能再用 flex 居中：居中会让左侧溢出到「滚不到」的负区域，
      // 横向锚点就守不住（实测差 25px）。宽了就靠左，滚动范围才是完整的。
      wrap.classList.toggle("is-wide", viewport.width > wrap.clientWidth - 32);
      canvas.style.width = viewport.width + "px";
      canvas.style.height = viewport.height + "px";
    };

    // 预取的下一页能直接用就贴上去：省掉一次 pdf.js 渲染（大页能省一两百毫秒）。
    // 尺寸/缩放/dpr 任何一项不符就不用 —— 贴错会得到一张糊图或错位的图。
    const hit = immPrefetch && immPrefetch.page === imm.page
      && immPrefetch.dpr === dpr
      && Math.abs(immPrefetch.scale - scale) < 0.005
      && immPrefetch.canvas.width === pxW
      && immPrefetch.canvas.height === pxH;
    if (hit) {
      swap(immPrefetch.canvas);
      immPrefetch = null;
    } else {
      // 渲染到离屏画布：这段时间屏幕上一直是旧图（带 CSS 预览），不会变白
      const off = document.createElement("canvas");
      off.width = pxW;
      off.height = pxH;
      if (imm.renderTask) { try { imm.renderTask.cancel(); } catch (_) {} }
      const task = page.render({
        canvasContext: off.getContext("2d"), viewport: bmpVp2,
        transform: [dpr, 0, 0, dpr, 0, 0],
      });
      imm.renderTask = task;
      try {
        await task.promise;
      } catch (err) {
        if (err && err.name === "RenderingCancelledException") return;  // 新一轮接手
        throw err;
      } finally {
        if (imm.renderTask === task) imm.renderTask = null;
      }
      swap(off);
    }
    imm.renderScale = scale;             // 这张图「显示」用的比例，CSS 预览以它为基准
    imm.bitmapScale = bmpScale;          // 位图分辨率，决定下一次放大要不要重画
    $("#imm-page-input").value = imm.page;
    inkAfterRender();                    // 尺寸变了，标注层跟着对齐重绘
    if (zoomOnly) {
      // 文本层是几百个绝对定位的 span，重建一次不便宜，但只影响「选中文字」。
      // 让画布先出图，下一帧再补文本层，眼睛看到的就是立即变清晰。
      const pg = page, vp = viewport;
      setTimeout(() => renderTextLayer(pg, vp), 0);
    } else {
      renderTextLayer(page, viewport);   // 文本层：让位图上的文字可选中复制
      markOutline($("#imm-toc-list"), imm.page);   // 目录高亮跟着翻页走
      saveProgress(imm.mid, imm.page);    // 进度统一存服务端，主页「继续上次」读它
      renderImmNote();                    // 注释面板和缩放无关，翻页才重建
    }
    // 渲染期间用户又缩放了：这张图不是最终尺寸。保留预览（比例相对新的 renderScale
    // 重算），交给下一次渲染收尾 —— 否则这里会先啪地回到中间尺寸，再跳到目标尺寸。
    if (imm.zoomAnchor && Math.abs(imm.scale - scale) > 0.002) {
      immApplyPreview();
    } else {
      immSettleZoom();                   // 缩放锚点在这里补正（必须在画布尺寸定下来之后）
    }
    const pct = $("#imm-zoom-pct");
    if (pct) pct.textContent = Math.round(scale * 100) + "%";
    scheduleImmPrefetch(bmpScale, dpr);
  } finally { immRendering = false; }
}

// ---------- 预取下一页 ----------
// 顺序读时下一页几乎必看，提前渲好放在离屏 canvas 里，翻页直接贴。
// 延迟 300ms 再开始，避免快速连翻时白渲一堆中间页。
let immPrefetch = null;
let immPrefetchTimer = null;

function scheduleImmPrefetch(scale, dpr) {
  clearTimeout(immPrefetchTimer);
  const next = imm.page + 1;
  if (!imm.doc || next > (imm.total || 0)) return;
  // 放大到 2.2 倍以上就别预取了：一页位图几千万像素，渲一张要小半秒，
  // 会在刚缩放完的瞬间拖出一次卡顿，而收益（下一页快一点）在这个尺度下也不明显。
  if (scale > 2.2) { immPrefetch = null; return; }
  immPrefetchTimer = setTimeout(() => {
    if (!imm.doc || imm.page + 1 !== next) return;    // 期间翻过页了，别追了
    immPrefetchPage(next, scale, dpr);
  }, 300);
}

async function immPrefetchPage(pageNo, scale, dpr) {
  try {
    const page = await imm.doc.getPage(pageNo);
    if (imm.page === pageNo) return;                  // 已经翻过去了，预取无意义
    const viewport = page.getViewport({ scale });
    const cv = document.createElement("canvas");
    cv.width = Math.round(viewport.width * dpr);
    cv.height = Math.round(viewport.height * dpr);
    await page.render({
      canvasContext: cv.getContext("2d"), viewport, transform: [dpr, 0, 0, dpr, 0, 0],
    }).promise;
    if (imm.page >= pageNo) return;                   // 渲染期间翻超过来了
    immPrefetch = { page: pageNo, scale, dpr, canvas: cv };
  } catch (e) { /* 预取失败不影响正常翻页 */ }
}

// ---------- 沉浸模式缩放：触控板捏合 / ±按钮 / 适应宽度 ----------
let immZoomTimer = null;

/* 把手势预览钉到「当前这张已经画出来的位图」上。
   显示尺寸 = 位图 CSS 尺寸 × 这个比例，所以基准必须是 imm.renderScale ——
   换了新位图（renderScale 变了）就得重算一次，否则比例会多乘一层。 */
function immApplyPreview() {
  const cv = $("#imm-canvas");
  if (!cv) return false;
  const stage = cv.closest(".ink-stage") || cv.parentElement;
  const a = imm.zoomAnchor;
  if (!stage || !a || !imm.renderScale) return false;
  const f = imm.scale / imm.renderScale;
  // 让合成层保留旧纹理直接缩放，别每一帧重新栅格化（WKWebView 上会闪白）
  stage.style.willChange = Math.abs(f - 1) < 0.002 ? "" : "transform";
  if (Math.abs(f - 1) < 0.002) { stage.style.transform = ""; return false; }
  // 归一化坐标对 transform 是不变的（绕原点等比缩放，点在元素内的比例不变），
  // 所以可以直接用画布内的相对位置当 transform-origin。
  stage.style.transformOrigin =
    `${(a.nx * 100).toFixed(2)}% ${(a.ny * 100).toFixed(2)}%`;
  stage.style.transform = `scale(${f.toFixed(4)})`;
  return true;
}

/* 以某个屏幕点为锚缩放。
   不做锚点的话，缩放永远是「左上角不动」，看某处细节得反复拖滚动条 ——
   这就是之前「没法根据聚焦处放大缩小」的原因。 */
function immApplyZoom(factor, clientX = null, clientY = null) {
  if (!imm.doc) return;
  const cv = $("#imm-canvas");
  if (!cv) return;
  const before = imm.scale;
  const next = Math.max(0.2, Math.min(before * factor, 6));
  if (Math.abs(next - before) < 0.002) return;

  // 记下指针在「画布内」的相对位置（0~1），渲染完按新尺寸反推该点应在哪
  const box = document.querySelector(".imm-left");
  const br = box.getBoundingClientRect();
  const cx = clientX == null ? br.left + br.width / 2 : clientX;
  const cy = clientY == null ? br.top + br.height / 2 : clientY;
  const r = cv.getBoundingClientRect();
  imm.zoomAnchor = {
    nx: r.width ? Math.min(1, Math.max(0, (cx - r.left) / r.width)) : 0.5,
    ny: r.height ? Math.min(1, Math.max(0, (cy - r.top) / r.height)) : 0.5,
    cx, cy,
  };
  imm.fitWidth = false;
  imm.scale = next;
  // 百分比立即跟上：等渲染完才变的话，连点时数字会「滞后半秒」
  const pctEl = $("#imm-zoom-pct");
  if (pctEl) pctEl.textContent = Math.round(next * 100) + "%";

  // 手势期间**只做 CSS 缩放**：以「已经画出来的那张图」为基准算比例，
  // 所以连续捏合会平滑累积，不会因为中间重渲染而一顿一顿。
  immApplyPreview();
  // 停手 420ms 再真渲染。之前 220ms 太短：人手连点 ＋ 的间隔常是 250~300ms，
  // 每次点击都被判成「手势结束」，于是点几下就重画几次（用户：每次放大都渲染一遍）。
  clearTimeout(immZoomTimer);
  immZoomTimer = setTimeout(() => { renderImmPage(); }, 420);
}

/* 渲染完收尾：撤掉临时缩放，把锚点补回原来的屏幕位置 */
function immSettleZoom() {
  const cv = $("#imm-canvas");
  if (!cv) return;
  const stage = cv.closest(".ink-stage") || cv.parentElement;
  if (stage) { stage.style.transform = ""; stage.style.willChange = ""; }
  const a = imm.zoomAnchor;
  if (!a) return;
  imm.zoomAnchor = null;
  const box = document.querySelector(".imm-left");
  const r = cv.getBoundingClientRect();      // 读 rect 会强制布局，拿到的是新尺寸
  box.scrollLeft += (r.left + a.nx * r.width) - a.cx;
  box.scrollTop += (r.top + a.ny * r.height) - a.cy;
}

function immFitWidth() {
  imm.zoomAnchor = null;
  const cv = $("#imm-canvas");
  const stage = cv && (cv.closest(".ink-stage") || cv.parentElement);
  if (stage) { stage.style.transform = ""; stage.style.willChange = ""; }
  imm.fitWidth = true;
  clearTimeout(immZoomTimer);
  immZoomTimer = setTimeout(() => { renderImmPage(); }, 30);
}
$("#imm-zoom-in").onclick = guard("放大", () => immApplyZoom(1.25));
$("#imm-zoom-out").onclick = guard("缩小", () => immApplyZoom(1 / 1.25));
$("#imm-fit").onclick = guard("适应宽度", immFitWidth);

// 触控板捏合：浏览器把双指捏合映射成 ctrl+wheel。
// 用 exp 映射而不是固定档位 —— 捏得慢就微调，捏得快就跨大步，手感才连续。
document.querySelector(".imm-left").addEventListener("wheel", (e) => {
  if (!e.ctrlKey || !imm.doc) return;
  e.preventDefault();
  const factor = Math.max(0.8, Math.min(1.25, Math.exp(-e.deltaY * 0.01)));
  immApplyZoom(factor, e.clientX, e.clientY);
}, { passive: false });

async function immGo(p) {
  if (!imm.doc) return;
  imm.zoomAnchor = null;                    // 翻页优先，未完成的缩放不再补锚点
  const st = $("#imm-canvas") && $("#imm-canvas").closest(".ink-stage");
  if (st) { st.style.transform = ""; st.style.willChange = ""; }
  imm.page = Math.min(Math.max(1, p), imm.total);
  $("#imm-note").innerHTML = `<span class="muted">加载中…</span>`;
  await renderImmPage();
  await inkGotoPage(imm.page);
}
$("#imm-prev").onclick = () => immGo(imm.page - 1);
$("#imm-next").onclick = () => immGo(imm.page + 1);
$("#imm-page-input").addEventListener("change", (e) => immGo(Number(e.target.value) || 1));
window.addEventListener("resize", () => { if (!$("#immersive").classList.contains("hidden")) renderImmPage(); });

$("#imm-note-edit").onclick = () => {
  const n = imm.notes[imm.page];
  $("#imm-note-textarea").value = n ? n.content : "";
  $("#imm-note").classList.add("hidden");
  $("#imm-note-edit-wrap").classList.remove("hidden");
  $("#imm-note-edit").classList.add("hidden");
};
$("#imm-note-cancel").onclick = () => {
  $("#imm-note-edit-wrap").classList.add("hidden");
  $("#imm-note").classList.remove("hidden");
  $("#imm-note-edit").classList.toggle("hidden", !imm.notes[imm.page]);
};
$("#imm-note-save").onclick = async () => {
  const content = $("#imm-note-textarea").value.trim();
  if (!content) return toast("注释内容不能为空");
  await api(`/api/materials/${imm.mid}/notes/${imm.page}`, {
    method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content, lang: imm.lang }),   // 只改当前语言这一份
  });
  toast("注释已保存（你的版本不会再被覆盖）");
  await refreshImmNotes();
};

// ---------- 资料总库 ----------
// 状态统一在 core.js 的 libraryState 里初始化，这里不再补字段

// 侧栏的「资料总库」已删，主页大按钮是唯一入口。
// 绑在这里而不是 views-home.js：那个文件先加载，guard 的 fn 参数在绑定那一刻
// 就要求值，跨文件引用后加载的函数会直接 ReferenceError（这个坑踩过一次）
function openLibrary() {
  courseState.currentId = null;
  showView("library");
  libraryState.tag = ""; libraryState.search = ""; libraryState.editMode = false; libraryState.selected.clear();
  $("#lib-search").value = "";
  clearLibContent();
  $("#btn-lib-edit").textContent = "编辑";
  $("#btn-lib-edit").classList.remove("btn-primary"); $("#btn-lib-edit").classList.add("btn-outline");
  $("#btn-lib-export").classList.add("hidden");
  $("#btn-lib-del-selected").classList.add("hidden");
  $("#btn-lib-batch-tag").classList.add("hidden");
  $("#lib-sel-all-wrap").classList.add("hidden");
  document.querySelectorAll("#lib-tag-filter .chip").forEach(c => c.classList.toggle("active", c.dataset.tag === ""));
  renderLibrary();
}
$("#dash-lib").onclick = guard("打开资料总库", openLibrary);
$("#btn-back-library").onclick = () => showHome();

async function renderLibrary() {
  const qs = new URLSearchParams();
  if (libraryState.search) qs.set("q", libraryState.search);
  if (libraryState.tag) qs.set("tag", libraryState.tag);
  const items = await api(`/api/materials/all?${qs}`);
  const box = $("#library-list");
  box.innerHTML = "";
  if (!items.length) { box.innerHTML = `<div class="material-empty">没有符合条件的资料</div>`; updateLibBtns(); return; }
  for (const m of items) {
    box.appendChild(buildMaterialRow(m, {
      editable: libraryState.editMode,
      showCourse: true,
      selected: libraryState.selected,
      onToggle: updateLibBtns,
      onTagChange: () => {},   // 总库改标签后无需重渲染
    }));
  }
  updateLibBtns();
  refreshOrganizeBtns();
}

// AI 整理：给全库还没生成摘要的资料补跑一次入库分析
$("#btn-lib-ai-organize").onclick = guard("AI 整理", () => startOrganize(""));

function updateLibBtns() {
  const n = libraryState.selected.size;
  const ex = $("#btn-lib-export"), del = $("#btn-lib-del-selected");
  ex.disabled = n === 0; ex.textContent = n ? `导出（${n}）` : "导出";
  del.disabled = n === 0; del.textContent = n ? `删除（${n}）` : "删除";
  const tg = $("#btn-lib-batch-tag");
  tg.disabled = n === 0; tg.textContent = n ? `改标签（${n}）` : "改标签";
}

$("#btn-lib-batch-tag").onclick = guard("批量改标签", () => openTagModal(
  [...libraryState.selected],
  async () => { libraryState.selected.clear(); await renderLibrary(); },
));

$("#lib-tag-filter").addEventListener("click", (e) => {
  const chip = e.target.closest(".chip");
  if (!chip) return;
  libraryState.tag = chip.dataset.tag;
  document.querySelectorAll("#lib-tag-filter .chip").forEach(c => c.classList.toggle("active", c === chip));
  renderLibrary();
});
let libSearchTimer;
$("#lib-search").addEventListener("input", (e) => {
  const q = e.target.value.trim();
  clearTimeout(libSearchTimer);
  libSearchTimer = setTimeout(() => {
    libraryState.search = e.target.value;
    renderLibrary();          // 文件名过滤
    searchLibContent(q, "word");
  }, 250);
});

// Enter 才走语义检索：一次 embedding 虽然走本机模型不进 API，
// 但全库 1.6 万个向量要算一遍（约 0.9s），边打字边触发会一顿一顿的
$("#lib-search").addEventListener("keydown", (e) => {
  if (e.key !== "Enter") return;
  e.preventDefault();
  const q = e.target.value.trim();
  if (q.length < 2) return;
  clearTimeout(libSearchTimer);
  libraryState.search = e.target.value;
  renderLibrary();
  searchLibContent(q, "semantic");
});

async function searchLibContent(q, mode) {
  const box = $("#lib-content"), list = $("#lib-content-list");
  if (!box || !list) return;
  if (!q || q.length < 2) {
    libraryState.contentHits = []; libraryState.contentMode = "";
    box.classList.add("hidden"); list.innerHTML = "";
    return;
  }

  // 请求可能乱序返回（输入快时后发的先回），用序号丢弃过期结果
  const seq = ++libraryState.contentSeq;
  box.classList.remove("hidden");
  if (mode === "semantic") {
    $("#lib-content-sum").textContent = "语义检索中…";
    $("#lib-content-hint").textContent = "";
  }

  let data;
  try {
    // 语义只取 20 条：40 条里后一半相关度很低，翻下去只是噪音
    const cap = mode === "semantic" ? 20 : 30;
    data = await api(`/api/search/content?q=${encodeURIComponent(q)}&mode=${mode}&limit=${cap}`);
  } catch (err) {
    $("#lib-content-sum").textContent = "搜索失败";
    $("#lib-content-hint").textContent = "";
    return;
  }
  if (seq !== libraryState.contentSeq) return;   // 已有更新的请求在跑

  libraryState.contentHits = data.hits || [];
  libraryState.contentMode = data.mode || mode;
  libraryState.contentPartial = !!data.partial;
  renderLibContent(q);
}

function renderLibContent(q) {
  const box = $("#lib-content"), list = $("#lib-content-list");
  const hits = libraryState.contentHits;
  const mode = libraryState.contentMode;

  const tag = mode === "semantic"
    ? `<span class="lib-mode">语义</span>`
    : `<span class="lib-mode word">词面</span>`;

  if (!hits.length) {
    $("#lib-content-sum").innerHTML = tag + `<span class="muted">正文里没搜到「${esc(q)}」</span>`;
    // 词面空手的提示——这正是语义检索存在的理由（换了说法也能中）
    $("#lib-content-hint").innerHTML = mode === "word"
      ? `<span class="lib-enter-tip">换个说法试试：按 <kbd>Enter</kbd> 走语义搜索</span>`
      : "";
    list.innerHTML = "";
    return;
  }

  $("#lib-content-sum").innerHTML = tag + `<span class="muted">${hits.length} 处</span>`
    + (libraryState.contentPartial ? `<span class="lib-partial">多词未全命中，按任一词匹配</span>` : "");
  $("#lib-content-hint").innerHTML = mode === "word"
    ? `<span class="lib-enter-tip">按 <kbd>Enter</kbd> 走语义搜索</span>` : "";

  list.innerHTML = "";
  for (const h of hits) {
    const row = document.createElement("button");
    row.className = "lib-hit";
    const terms = (h.terms || []).filter(Boolean);
    let body = esc(h.snippet || "");
    for (const t of terms) {
      const safe = esc(t).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      if (!safe) continue;
      body = body.replace(new RegExp(safe, "gi"), (m) => `<mark>${m}</mark>`);
    }
    row.innerHTML =
      `<div class="lib-hit-head"><b>${esc(h.orig_name || "")}</b>`
      + `<span>p.${h.page}</span></div>`
      + `<div class="lib-hit-body">${body}</div>`;
    row.onclick = () => openViewer(h.material_id, h.page, h.orig_name, h.ext);
    list.appendChild(row);
  }
}

// 离开 / 重进总库时清掉上一次的命中，免得旧结果挂在新搜索框下面
function clearLibContent() {
  libraryState.contentHits = [];
  libraryState.contentMode = "";
  libraryState.contentSeq++;     // 让在途请求的结果失效
  const box = $("#lib-content"), list = $("#lib-content-list");
  if (box) box.classList.add("hidden");
  if (list) list.innerHTML = "";
}

$("#btn-lib-edit").onclick = () => {
  libraryState.editMode = !libraryState.editMode;
  if (!libraryState.editMode) { libraryState.selected.clear(); $("#lib-sel-all").checked = false; }
  $("#btn-lib-edit").textContent = libraryState.editMode ? "退出编辑" : "编辑";
  $("#btn-lib-edit").classList.toggle("btn-primary", libraryState.editMode);
  $("#btn-lib-edit").classList.toggle("btn-outline", !libraryState.editMode);
  $("#btn-lib-export").classList.toggle("hidden", !libraryState.editMode);
  $("#btn-lib-del-selected").classList.toggle("hidden", !libraryState.editMode);
  $("#btn-lib-batch-tag").classList.toggle("hidden", !libraryState.editMode);
  $("#lib-sel-all-wrap").classList.toggle("hidden", !libraryState.editMode);
  renderLibrary();
};
$("#lib-sel-all").addEventListener("change", (e) => {
  const boxes = [...document.querySelectorAll("#library-list .m-check")];
  boxes.forEach(b => b.checked = e.target.checked);
  e.target.checked ? boxes.forEach(b => libraryState.selected.add(b.dataset.id)) : libraryState.selected.clear();
  updateLibBtns();
});
$("#btn-lib-export").onclick = async () => {
  const ids = [...libraryState.selected];
  if (!ids.length) return;
  if (hasNativeBridge()) {
    const ok = ids.length === 1 ? await nativeExportOne(ids[0]) : await nativeExport(ids);
    if (ok) return;
  }
  // 只选一份就直接下载原文件：比打包成 zip 快，文件名也能保留原样
  if (ids.length === 1) {
    const m = libraryState.list.find(x => x.id === ids[0]);
    const a = document.createElement("a");
    a.href = `/api/materials/${ids[0]}/download`;
    a.download = (m && m.orig_name) || "资料.pdf";
    a.click();
    return;
  }
  const res = await fetch("/api/materials/export", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ids }) });
  if (!res.ok) return toast((await res.json()).detail || "导出失败");
  const blob = await res.blob();
  const a = document.createElement("a");
  const url = URL.createObjectURL(blob);
  a.href = url; a.download = "资料导出.zip"; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 2000);   // 立即 revoke 会掐断还没读完的大文件
};
$("#btn-lib-del-selected").onclick = async () => {
  const ids = [...libraryState.selected];
  if (!ids.length) return;
  if (!confirm(`确定把选中的 ${ids.length} 份资料移入回收区吗？可在回收区恢复。`)) return;
  for (const id of ids) await api(`/api/materials/${id}/delete`, { method: "POST" });
  toast(`已把 ${ids.length} 份资料移入回收区`);
  libraryState.selected.clear();
  renderLibrary();
};

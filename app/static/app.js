"use strict";

const $ = (sel) => document.querySelector(sel);
const state = { caseId: null, attachments: [], busy: false, slicerFiles: [] };

const OUTCOMES = ["suggested", "in_progress", "helped", "partially_helped", "no_effect", "made_worse", "skipped"];

async function api(path, opts = {}) {
  const init = { ...opts };
  if (opts.json !== undefined) {
    init.body = JSON.stringify(opts.json);
    init.headers = { "Content-Type": "application/json" };
    init.method = init.method || "POST";
  }
  const res = await fetch(path, init);
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch { /* not JSON */ }
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return res.status === 204 ? null : res.json();
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null) node.setAttribute(k, v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

function toast(message) {
  const m = el("div", { class: "error" }, message);
  $("#messages").append(m);
  m.scrollIntoView({ block: "end" });
}

// --- minimal, escape-first markdown -------------------------------------------

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function inline(s) {
  return s
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<em>$2</em>");
}

function renderMarkdown(src) {
  const lines = escapeHtml(src).split("\n");
  let html = "", list = null, inCode = false, para = [];
  const flushPara = () => { if (para.length) { html += `<p>${inline(para.join("<br>"))}</p>`; para = []; } };
  const closeList = () => { if (list) { html += `</${list}>`; list = null; } };
  for (const line of lines) {
    if (line.startsWith("```")) {
      flushPara(); closeList();
      html += inCode ? "</pre>" : "<pre>";
      inCode = !inCode;
      continue;
    }
    if (inCode) { html += line + "\n"; continue; }
    const ul = line.match(/^\s*[-*]\s+(.*)/);
    const ol = line.match(/^\s*\d+[.)]\s+(.*)/);
    const h = line.match(/^#{1,6}\s+(.*)/);
    if (ul || ol) {
      flushPara();
      const want = ul ? "ul" : "ol";
      if (list !== want) { closeList(); html += `<${want}>`; list = want; }
      html += `<li>${inline((ul || ol)[1])}</li>`;
    } else if (h) {
      flushPara(); closeList();
      html += `<h4>${inline(h[1])}</h4>`;
    } else if (!line.trim()) {
      flushPara(); closeList();
    } else {
      closeList();
      para.push(line);
    }
  }
  flushPara(); closeList();
  if (inCode) html += "</pre>";
  return html;
}

// --- cases ---------------------------------------------------------------------

async function loadCases() {
  const cases = await api("/api/cases");
  const list = $("#case-list");
  list.replaceChildren(...cases.map((c) => el("li", {
    class: c.id === state.caseId ? "active" : "",
    onclick: () => selectCase(c.id),
  },
    el("div", {}, c.title),
    el("div", { class: "meta" },
      el("span", { class: `badge ${c.status}` }, c.status), " ",
      [c.material, c.printer].filter(Boolean).join(" · ")),
  )));
}

async function selectCase(id) {
  state.caseId = id;
  state.attachments = [];
  renderAttachments();
  $("#empty-state").hidden = true;
  $("#case-view").hidden = false;
  $("#side-pane").hidden = false;
  $("#report-link").href = `/api/cases/${id}/report`;
  $("#export-all").href = `/api/cases/${id}/export`;
  await Promise.all([loadCases(), loadCaseDetails(), loadMessages()]);
}

async function loadCaseDetails() {
  const c = await api(`/api/cases/${state.caseId}`);
  $("#case-title").value = c.title;
  $("#case-material").value = c.material;
  $("#case-printer").value = c.printer;
  $("#case-status").value = c.status;
  renderProfiles(c.profiles);
  renderChanges(c.changes, c.profiles);
  renderSteps(c.steps);
}

async function patchCase(fields) {
  await api(`/api/cases/${state.caseId}`, { method: "PATCH", json: fields });
  loadCases();
}

// --- messages ------------------------------------------------------------------

function describeTool(name, input, result, isError) {
  input = input || {}; result = result || {};
  if (isError) return [`⚠ ${name}: ${result.error || "failed"}`, "err"];
  switch (name) {
    case "get_profile_settings":
      return [`Read ${Object.keys(result.settings || {}).length} settings from profile #${input.profile_id}`, ""];
    case "propose_setting_change":
      return [`Proposed change: ${result.key} ${result.old_value ?? "(unset)"} → ${result.new_value} (awaiting your approval)`, "change"];
    case "log_troubleshooting_step":
      return [`Logged step: ${input.action}`, ""];
    case "update_troubleshooting_step":
      return [`Step #${input.step_id} marked ${input.outcome}`, ""];
    case "search_past_cases":
      return [`Searched past cases${input.query ? ` for "${input.query}"` : ""}`, ""];
    case "update_case":
      return [input.status === "resolved" ? "Marked case resolved" : "Updated case details", ""];
    default:
      return [name, ""];
  }
}

function messageNode(item) {
  if (item.kind === "image") {
    return el("div", { class: `msg image ${item.role}` }, el("img", { src: `/api/images/${item.image_id}`, alt: "attached photo" }));
  }
  if (item.kind === "tool") {
    const [text, cls] = describeTool(item.name, item.input, item.result, item.is_error);
    return el("div", { class: `tool ${cls}` }, text);
  }
  const node = el("div", { class: `msg ${item.role}` });
  if (item.role === "assistant") node.innerHTML = renderMarkdown(item.text);
  else node.textContent = item.text;
  return node;
}

async function loadMessages() {
  const items = await api(`/api/cases/${state.caseId}/messages`);
  const box = $("#messages");
  box.replaceChildren(...items.map(messageNode));
  box.scrollTop = box.scrollHeight;
}

async function sendMessage(ev) {
  ev.preventDefault();
  if (state.busy) return;
  const text = $("#chat-input").value.trim();
  const imageIds = state.attachments.map((a) => a.id);
  if (!text && !imageIds.length) return;

  const box = $("#messages");
  for (const id of imageIds) box.append(messageNode({ role: "user", kind: "image", image_id: id }));
  if (text) box.append(messageNode({ role: "user", kind: "text", text }));
  $("#chat-input").value = "";
  state.attachments = [];
  renderAttachments();
  setBusy(true);

  const caseId = state.caseId;
  let current = null, currentText = "", thinking = null;
  const scroll = () => { box.scrollTop = box.scrollHeight; };

  try {
    const res = await fetch(`/api/cases/${caseId}/chat`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, image_ids: imageIds }),
    });
    if (!res.ok) throw new Error((await res.json()).detail || res.statusText);
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) !== -1) {
        const chunk = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        if (!chunk.startsWith("data: ") || caseId !== state.caseId) continue;
        const ev = JSON.parse(chunk.slice(6));
        if (ev.type === "thinking") {
          if (!thinking) {
            thinking = el("details", { class: "thinking" }, el("summary", {}, "Thinking…"), el("div"));
            box.append(thinking);
          }
          thinking.lastChild.textContent += ev.text;
        } else if (ev.type === "text_start") {
          current = null; currentText = "";
        } else if (ev.type === "text") {
          if (!current) {
            current = el("div", { class: "msg assistant" });
            box.append(current);
            currentText = "";
            if (thinking) { thinking.firstChild.textContent = "Reasoning summary"; thinking = null; }
          }
          currentText += ev.text;
          current.innerHTML = renderMarkdown(currentText);
        } else if (ev.type === "tool") {
          const [t, cls] = describeTool(ev.name, ev.input, ev.result, ev.is_error);
          box.append(el("div", { class: `tool ${cls}` }, t));
          current = null;
          loadCaseDetails();
        } else if (ev.type === "error") {
          toast(ev.message);
        }
        scroll();
      }
    }
  } catch (err) {
    toast(`Request failed: ${err.message}`);
  } finally {
    setBusy(false);
    if (caseId === state.caseId) { loadCaseDetails(); loadCases(); }
  }
}

function setBusy(busy) {
  state.busy = busy;
  $("#send-btn").disabled = busy;
  $("#send-btn").textContent = busy ? "Working…" : "Send";
}

// --- attachments & cameras -------------------------------------------------------

function renderAttachments() {
  $("#attachments").replaceChildren(...state.attachments.map((a) => el("div", { class: "att" },
    el("img", { src: `/api/images/${a.id}`, alt: a.label }),
    el("button", { type: "button", title: "Remove", onclick: () => {
      state.attachments = state.attachments.filter((x) => x.id !== a.id);
      renderAttachments();
    } }, "×"),
  )));
}

async function uploadImages(files) {
  for (const file of files) {
    const fd = new FormData();
    fd.append("file", file);
    try {
      const { id } = await api(`/api/cases/${state.caseId}/images`, { method: "POST", body: fd });
      state.attachments.push({ id, label: file.name });
    } catch (err) { toast(`Image upload failed: ${err.message}`); }
  }
  renderAttachments();
}

async function takeSnapshot(cameraId) {
  const sel = $("#camera-select");
  sel.disabled = true;
  try {
    const { id } = await api(`/api/cases/${state.caseId}/camera-snapshot`, { json: { camera_id: Number(cameraId) } });
    state.attachments.push({ id, label: "camera snapshot" });
    renderAttachments();
  } catch (err) {
    toast(`Snapshot failed: ${err.message}`);
  } finally {
    sel.disabled = false;
    sel.value = "";
  }
}

async function loadCameras() {
  const cams = await api("/api/cameras");
  $("#camera-list").replaceChildren(...cams.map((c) => el("li", {},
    el("span", { title: c.url }, c.name),
    el("button", { class: "danger", onclick: async () => { await api(`/api/cameras/${c.id}`, { method: "DELETE" }); loadCameras(); } }, "Remove"),
  )));
  $("#camera-select").replaceChildren(
    el("option", { value: "" }, cams.length ? "Camera snapshot…" : "No cameras (add one at left)"),
    ...cams.map((c) => el("option", { value: c.id }, `📷 ${c.name}`)),
  );
}

// --- profiles --------------------------------------------------------------------

function renderProfiles(profiles) {
  $("#export-all").hidden = !profiles.length;
  $("#profile-list").replaceChildren(...profiles.map((p) => el("li", {},
    el("div", { class: "title" }, p.name),
    el("div", { class: "sub" }, `${p.dialect} ${p.kind} · ${p.key_count} settings${p.material ? ` · ${p.material}` : ""}`),
    el("div", { class: "actions" },
      el("button", { class: "secondary", onclick: () => showProfile(p.id) }, "View"),
      el("a", { class: "button-link", href: `/api/profiles/${p.id}/export` },
        p.accepted_changes ? `Export (${p.accepted_changes} change${p.accepted_changes > 1 ? "s" : ""})` : "Export"),
      el("button", { class: "danger", onclick: async () => {
        if (!confirm(`Remove profile "${p.name}" from this case?`)) return;
        await api(`/api/profiles/${p.id}`, { method: "DELETE" });
        loadCaseDetails();
      } }, "Remove"),
    ),
  )));
}

async function uploadProfiles(files) {
  for (const file of files) {
    const fd = new FormData();
    fd.append("file", file);
    try { await api(`/api/cases/${state.caseId}/profiles`, { method: "POST", body: fd }); }
    catch (err) { toast(`${file.name}: ${err.message}`); }
  }
  loadCaseDetails();
  loadCases();
}

async function showProfile(id) {
  const p = await api(`/api/profiles/${id}`);
  $("#profile-dialog-title").textContent = `${p.name} (${p.dialect} ${p.kind})`;
  const rows = Object.entries(p.settings);
  const render = (filter) => {
    const f = filter.toLowerCase();
    $("#profile-dialog-table").replaceChildren(...rows
      .filter(([k, v]) => !f || k.toLowerCase().includes(f) || String(v).toLowerCase().includes(f))
      .map(([k, v]) => el("tr", {}, el("td", {}, k), el("td", {}, String(v).slice(0, 400)))));
  };
  $("#profile-dialog-filter").value = "";
  $("#profile-dialog-filter").oninput = (e) => render(e.target.value);
  render("");
  $("#profile-dialog").showModal();
}

async function loadSlicerFiles() {
  const health = await api("/api/health");
  if (!health.slicer_dirs.length) return;
  state.slicerFiles = await api("/api/slicer-profiles");
  $("#slicer-browser").hidden = !state.slicerFiles.length;
  renderSlicerFiles("");
}

function renderSlicerFiles(filter) {
  const f = filter.toLowerCase();
  const files = state.slicerFiles.filter((x) => !f || x.relative.toLowerCase().includes(f)).slice(0, 100);
  $("#slicer-files").replaceChildren(...files.map((x) => el("li", {
    title: x.path,
    onclick: async () => {
      if (!state.caseId) return;
      try {
        await api(`/api/cases/${state.caseId}/profiles/from-slicer`, { json: { path: x.path } });
        loadCaseDetails(); loadCases();
      } catch (err) { toast(err.message); }
    },
  }, x.relative)));
}

// --- changes & steps ---------------------------------------------------------------

function renderChanges(changes, profiles) {
  const names = Object.fromEntries(profiles.map((p) => [p.id, p.name]));
  if (!changes.length) {
    $("#change-list").replaceChildren(el("li", { class: "sub" }, "No suggestions yet."));
    return;
  }
  $("#change-list").replaceChildren(...changes.slice().reverse().map((c) => el("li", {},
    el("div", { class: "row" },
      el("span", { class: "diff" }, `${c.key} `, el("span", { class: "old" }, c.old_value ?? "(unset)"), " → ", el("span", { class: "new" }, c.new_value)),
      el("span", { class: `badge ${c.status}` }, c.status)),
    el("div", { class: "sub" }, c.reason),
    c.note ? el("div", { class: "sub" }, `⚠ ${c.note}`) : null,
    el("div", { class: "sub" }, `Profile: ${names[c.profile_id] || "#" + c.profile_id}`),
    el("div", { class: "actions" },
      c.status !== "accepted" ? el("button", { onclick: () => decideChange(c.id, "accepted") }, "Accept") : null,
      c.status !== "rejected" ? el("button", { class: "secondary", onclick: () => decideChange(c.id, "rejected") }, "Reject") : null,
      c.status !== "pending" ? el("button", { class: "secondary", onclick: () => decideChange(c.id, "pending") }, "Undo") : null,
    ),
  )));
}

async function decideChange(id, status) {
  try { await api(`/api/changes/${id}`, { json: { status } }); }
  catch (err) { toast(err.message); }
  loadCaseDetails();
}

function renderSteps(steps) {
  if (!steps.length) {
    $("#step-list").replaceChildren(el("li", { class: "sub" }, "Nothing logged yet."));
    return;
  }
  $("#step-list").replaceChildren(...steps.map((s) => {
    const select = el("select", { onchange: (e) => patchStep(s.id, { outcome: e.target.value }) },
      ...OUTCOMES.map((o) => { const opt = el("option", { value: o }, o.replace(/_/g, " ")); opt.selected = o === s.outcome; return opt; }));
    return el("li", {},
      el("div", { class: "row" }, el("span", { class: "title" }, s.action), el("span", { class: `badge ${s.outcome}` }, s.outcome.replace(/_/g, " "))),
      el("div", { class: "sub" }, s.category.replace(/_/g, " "), s.notes ? ` · ${s.notes}` : ""),
      el("div", { class: "actions" }, select,
        el("button", { class: "secondary", onclick: () => {
          const notes = prompt("Notes for this step:", s.notes);
          if (notes !== null) patchStep(s.id, { notes });
        } }, "Notes"),
        el("button", { class: "danger", onclick: async () => { await api(`/api/steps/${s.id}`, { method: "DELETE" }); loadCaseDetails(); } }, "×")),
    );
  }));
}

async function patchStep(id, fields) {
  try { await api(`/api/steps/${id}`, { method: "PATCH", json: fields }); }
  catch (err) { toast(err.message); }
  loadCaseDetails();
}

// --- wiring ------------------------------------------------------------------------

$("#new-case-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const title = e.target.title.value.trim();
  if (!title) return;
  const c = await api("/api/cases", { json: { title } });
  e.target.reset();
  await selectCase(c.id);
  $("#chat-input").focus();
});

$("#camera-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/cameras", { json: { name: e.target.name.value, url: e.target.url.value } });
    e.target.reset();
    loadCameras();
  } catch (err) { alert(err.message); }
});

$("#step-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  await api(`/api/cases/${state.caseId}/steps`, { json: { action: e.target.action.value, category: "other", outcome: "in_progress" } });
  e.target.reset();
  loadCaseDetails();
});

$("#chat-form").addEventListener("submit", sendMessage);
$("#chat-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#chat-form").requestSubmit(); }
});
$("#chat-input").addEventListener("paste", (e) => {
  const files = [...e.clipboardData.files].filter((f) => f.type.startsWith("image/"));
  if (files.length) { e.preventDefault(); uploadImages(files); }
});
$("#image-input").addEventListener("change", (e) => { uploadImages([...e.target.files]); e.target.value = ""; });
$("#profile-input").addEventListener("change", (e) => { uploadProfiles([...e.target.files]); e.target.value = ""; });
$("#camera-select").addEventListener("change", (e) => { if (e.target.value) takeSnapshot(e.target.value); });
$("#slicer-filter").addEventListener("input", (e) => renderSlicerFiles(e.target.value));

$("#case-title").addEventListener("change", (e) => patchCase({ title: e.target.value }));
$("#case-material").addEventListener("change", (e) => patchCase({ material: e.target.value }));
$("#case-printer").addEventListener("change", (e) => patchCase({ printer: e.target.value }));
$("#case-status").addEventListener("change", (e) => patchCase({ status: e.target.value }));
$("#delete-case").addEventListener("click", async () => {
  if (!confirm("Delete this case, its chat, log, profiles and photos?")) return;
  await api(`/api/cases/${state.caseId}`, { method: "DELETE" });
  state.caseId = null;
  $("#case-view").hidden = true;
  $("#side-pane").hidden = true;
  $("#empty-state").hidden = false;
  loadCases();
});

document.addEventListener("dragover", (e) => e.preventDefault());
document.addEventListener("drop", (e) => {
  e.preventDefault();
  if (!state.caseId) return;
  const files = [...e.dataTransfer.files];
  const imgs = files.filter((f) => f.type.startsWith("image/"));
  const profs = files.filter((f) => /\.(ini|json|3mf|orca_printer|orca_filament|orca_bundle)$/i.test(f.name));
  if (imgs.length) uploadImages(imgs);
  if (profs.length) uploadProfiles(profs);
});

loadCases();
loadCameras();
loadSlicerFiles();

/* vidscope desktop app. Plain JS, no build step. */
"use strict";

// ---------------------------------------------------------------- basics
const TOKEN = (() => {
  const m = location.hash.match(/t=([A-Za-z0-9_\-]+)/);
  if (m) {
    sessionStorage.setItem("vidscope-token", m[1]);
    history.replaceState(null, "", location.pathname);
  }
  return sessionStorage.getItem("vidscope-token") || "";
})();

const $ = (sel, root = document) => root.querySelector(sel);
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "style") Object.assign(el.style, v);
    else if (k === "text") el.textContent = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const fileUrl = (vid, path) => `/files/${encodeURIComponent(vid)}/${path.split("/").map(encodeURIComponent).join("/")}?t=${TOKEN}`;
const chatFileUrl = (cid, name) => `/chatfiles/${cid}/${encodeURIComponent(name)}?t=${TOKEN}`;

async function api(path, body) {
  const opts = { headers: { "X-Token": TOKEN } };
  if (body !== undefined) {
    opts.method = "POST";
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (r.status === 401) throw new Error("This window has no key. Close it and open vidscope from the Dock.");
  if (!r.ok) throw new Error(data.error || `request failed (${r.status})`);
  return data;
}

function upload(url, file, onProgress) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open("POST", url);
    x.setRequestHeader("X-Token", TOKEN);
    x.setRequestHeader("X-Filename", encodeURIComponent(file.name));
    x.setRequestHeader("Content-Type", "application/octet-stream");
    x.upload.onprogress = (e) => e.lengthComputable && onProgress && onProgress(e.loaded / e.total);
    x.onload = () => {
      let d = {};
      try { d = JSON.parse(x.responseText); } catch {}
      x.status < 300 ? resolve(d) : reject(new Error(d.error || `upload failed (${x.status})`));
    };
    x.onerror = () => reject(new Error("upload failed"));
    x.send(file);
  });
}

let toastTimer;
function toast(msg, err = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (err ? " err" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add("hidden"), err ? 6000 : 2200);
}

async function copy(text, what = "Copied") {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = h("textarea", {});
    ta.value = text;
    document.body.append(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
  }
  toast(what);
}

function md(text) {
  const html = window.DOMPurify.sanitize(window.marked.parse(text || "", { gfm: true, breaks: false }));
  const div = h("div", { class: "md" });
  div.innerHTML = html;
  div.querySelectorAll("a[href]").forEach((a) => { a.target = "_blank"; a.rel = "noopener noreferrer"; });
  return div;
}

const fmtDur = (s) => {
  if (!s && s !== 0) return "";
  s = Math.round(s);
  const hh = Math.floor(s / 3600), mm = Math.floor((s % 3600) / 60), ss = s % 60;
  return hh ? `${hh}:${String(mm).padStart(2, "0")}:${String(ss).padStart(2, "0")}` : `${mm}:${String(ss).padStart(2, "0")}`;
};
const fmtNum = (n) => (n == null ? null : n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "K" : String(n));
const fmtTs = (t) => { const m = Math.floor(t / 60); return `${m}:${(t - m * 60).toFixed(1).padStart(4, "0")}`; };
const platformName = (p) => ({ tiktok: "TikTok", instagram: "Instagram", facebook: "Facebook", youtube: "YouTube", youtube_short: "YouTube Short", local: "Your file", web: "Web" })[p] || p || "";
const MODE_LABEL = { full: "Full", style: "Style", info: "Info" };

// timestamps like 0:03.6, [1:12], 1:02:33 become clickable
const TS_RE = /(?<![\d.:])(\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?)(?![\d:])/g;
const tsSeconds = (s) => s.split(":").map(Number).reduce((a, b) => a * 60 + b, 0);
function linkTimestamps(root, onClick) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (n) => (n.parentElement.closest("code, pre, a, .ts") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  const nodes = [];
  while (walker.nextNode()) if (TS_RE.test(walker.currentNode.nodeValue)) nodes.push(walker.currentNode);
  for (const node of nodes) {
    const frag = document.createDocumentFragment();
    let last = 0;
    const text = node.nodeValue;
    TS_RE.lastIndex = 0;
    for (let m; (m = TS_RE.exec(text)); ) {
      frag.append(text.slice(last, m.index));
      const t = tsSeconds(m[1]);
      frag.append(h("span", { class: "ts", title: "Jump here", onclick: () => onClick(t) }, m[1]));
      last = m.index + m[0].length;
    }
    frag.append(text.slice(last));
    node.replaceWith(frag);
  }
}

// ---------------------------------------------------------------- state
const S = {
  lib: [], jobs: [], chats: [], usage: {}, contextSet: true,
  view: { kind: "home" },
  mode: "full",
  seenDone: new Set(),
};

async function refresh() {
  try {
    const st = await api("/api/state");
    const prevRunning = new Set(S.jobs.filter((j) => j.state === "running").map((j) => j.id));
    Object.assign(S, { lib: st.library, jobs: st.jobs, chats: st.chats, usage: st.usage, contextSet: st.context_set });
    renderSide();
    // a job that just finished: open its video (if you're waiting on it) or refresh the open one
    for (const j of S.jobs) {
      if (j.state === "done" && prevRunning.has(j.id) && !S.seenDone.has(j.id)) {
        S.seenDone.add(j.id);
        toast("Analysis done");
        if (S.view.kind === "job" && S.view.id === j.id && j.folder) openVideo(j.folder);
        else if (S.view.kind === "video" && S.view.id === j.folder) openVideo(j.folder, S.view.tab);
        else if (S.view.kind === "home") renderHome();
      }
    }
    if (S.view.kind === "job") renderJob();
  } catch (e) {
    toast(e.message, true);
  }
  const busy = S.jobs.some((j) => j.state === "running" || j.state === "queued");
  setTimeout(refresh, busy ? 1000 : 3000);
}

// ---------------------------------------------------------------- sidebar
const STEP_ORDER = ["download", "scan", "frames", "claude", "done"];
function stepBars(j) {
  const idx = STEP_ORDER.indexOf(j.stage === "gaps" ? "claude" : j.stage);
  return h("div", { class: "steps" }, STEP_ORDER.slice(0, 4).map((s, i) =>
    h("i", { class: j.state === "done" || i < idx ? "on" : i === idx && j.state === "running" ? "now" : "" })));
}

function elapsed(j) {
  if (!j.started) return "";
  const end = j.finished ? new Date(j.finished) : new Date();
  return fmtDur((end - new Date(j.started)) / 1000);
}

function renderSide() {
  const recent = S.jobs.filter((j) => ["queued", "running", "cancelling"].includes(j.state) ||
    (j.finished && Date.now() - new Date(j.finished) < 15 * 60 * 1000)).slice(0, 6);
  const jobsEl = $("#jobs");
  jobsEl.replaceChildren(...(recent.length ? recent.map((j) =>
    h("div", { class: `job ${j.state}`, onclick: () => (j.state === "done" && j.folder ? openVideo(j.folder) : openJob(j.id)) },
      h("div", { class: "src", title: j.source }, j.source.replace(/^https?:\/\/(www\.)?/, "")),
      h("div", { class: "lbl" }, j.state === "failed" ? "Failed" : j.label || j.state),
      stepBars(j),
      h("div", { class: "meta" }, h("span", {}, MODE_LABEL[j.mode] || j.mode), h("span", {}, [elapsed(j), j.cost ? ` · $${j.cost.toFixed(2)}` : ""].join(""))))) :
    [h("div", { class: "empty" }, "Nothing running. Paste a link above.")]));
  $("#jobs-section").classList.toggle("hidden", !recent.length && S.lib.length > 0);

  const f = ($("#lib-filter").value || "").toLowerCase();
  const lib = S.lib.filter((v) => !f || [v.title, v.creator, v.handle, v.platform].join(" ").toLowerCase().includes(f));
  $("#library").replaceChildren(...(lib.length ? lib.map((v) =>
    h("div", { class: "item" + (S.view.kind === "video" && S.view.id === v.id ? " on" : ""), onclick: () => openVideo(v.id) },
      h("div", { class: "thumb", style: v.thumb ? { backgroundImage: `url("${fileUrl(v.id, v.thumb)}")` } : {} }),
      h("div", { class: "info" },
        h("div", { class: "t" }, v.title),
        h("div", { class: "s" }, [v.creator, platformName(v.platform), fmtDur(v.duration)].filter(Boolean).join(" · "),
          h("span", { class: "badges" }, v.reports.map((r) => h("span", { class: "badge" }, MODE_LABEL[r] || r))))))) :
    [h("div", { class: "empty" }, S.lib.length ? "No match." : "Your analyzed videos show up here.")]));

  const chats = S.chats.filter((c) => c.kind === "create");
  $("#chats").replaceChildren(...(chats.length ? chats.map((c) =>
    h("div", { class: "item" + (S.view.kind === "chat" && S.view.id === c.id ? " on" : ""), onclick: () => openCreateChat(c.id) },
      h("div", { class: "info" }, h("div", { class: "t" }, c.title), h("div", { class: "s" }, `${c.videos.length} video${c.videos.length === 1 ? "" : "s"} · ${c.messages} messages`)))) :
    [h("div", { class: "empty" }, "Chats across several videos, for making your own content.")]));

  $("#context-dot").classList.toggle("hidden", S.contextSet);
  const u = S.usage || {};
  $("#usage").textContent = u.month != null ? `$${u.month.toFixed(2)} last 30 days · $${(u.year || 0).toFixed(2)} this year` : "";
}

// ---------------------------------------------------------------- new analysis
function setupNewForm() {
  $("#new-mode").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-mode]");
    if (!b) return;
    S.mode = b.dataset.mode;
    $("#new-mode").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
  });
  $("#new-more").addEventListener("click", () => $("#new-options").classList.toggle("hidden"));
  $("#new-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const source = $("#new-source").value.trim();
    if (!source) return $("#new-source").focus();
    await startJob(source, S.mode);
    $("#new-source").value = "";
  });
  $("#new-file").addEventListener("change", (e) => e.target.files[0] && uploadAndAnalyze(e.target.files[0]));
  const bar = $(".bar");
  bar.addEventListener("dragover", (e) => { e.preventDefault(); });
  bar.addEventListener("drop", (e) => {
    e.preventDefault();
    const f = [...e.dataTransfer.files].find((x) => x.type.startsWith("video/"));
    if (f) uploadAndAnalyze(f);
    else {
      const url = e.dataTransfer.getData("text/uri-list") || e.dataTransfer.getData("text/plain");
      if (url) $("#new-source").value = url.trim();
    }
  });
}

async function startJob(source, mode, extra = {}) {
  try {
    const j = await api("/api/jobs", {
      source, mode,
      focus: extra.focus ?? $("#new-focus").value.trim(),
      fresh: extra.fresh ?? $("#new-fresh").checked,
    });
    $("#new-focus").value = "";
    $("#new-fresh").checked = false;
    $("#new-options").classList.add("hidden");
    S.jobs = [j, ...S.jobs];
    renderSide();
    openJob(j.id);
  } catch (e) {
    toast(e.message, true);
  }
}

async function uploadAndAnalyze(file) {
  try {
    toast(`Uploading ${file.name}...`);
    const { path } = await upload("/api/upload-video", file, (p) => toast(`Uploading ${file.name}: ${Math.round(p * 100)}%`));
    await startJob(path, S.mode);
  } catch (e) {
    toast(e.message, true);
  }
}

// ---------------------------------------------------------------- views
const main = () => $("#main");

function renderHome() {
  S.view = { kind: "home" };
  renderSide();
  const el = h("div", { class: "home" },
    h("h1", {}, "Paste a link. Get the whole video."),
    h("p", { class: "lead" }, "Style mode for how it's made and said, Info for everything it teaches, Full for both. Then ask Claude about it, or use several videos to make your own content."),
    !S.contextSet ? h("div", { class: "banner" },
      h("div", {}, h("b", {}, "Add your context. "), "Your voice, audience and rules, so Claude writes like you when you make content from these videos."),
      h("button", { class: "primary", onclick: openContext }, "Add it")) : null,
    S.lib.length ? h("div", { class: "grid" }, S.lib.map((v) =>
      h("div", { class: "card", onclick: () => openVideo(v.id) },
        h("div", { class: "img", style: v.thumb ? { backgroundImage: `url("${fileUrl(v.id, v.thumb)}")` } : {} }),
        h("div", { class: "body" },
          h("div", { class: "t" }, v.title),
          h("div", { class: "s" }, [v.creator, platformName(v.platform), fmtDur(v.duration)].filter(Boolean).join(" · ")))))) :
      h("p", { class: "empty" }, "No videos yet."));
  main().replaceChildren(el);
}

function openJob(id) {
  S.view = { kind: "job", id };
  renderSide();
  renderJob();
}

function renderJob() {
  const j = S.jobs.find((x) => x.id === S.view.id);
  if (!j) return renderHome();
  const logBox = $("#joblog-lines");
  const lines = j.log.map((l) => h("div", { class: `log-line ${l.kind}` }, l.msg));
  if (logBox && $("#joblog-label")) {
    $("#joblog-label").textContent = j.state === "failed" ? "Failed" : j.label || j.state;
    $("#joblog-steps").replaceChildren(stepBars(j));
    $("#joblog-time").textContent = elapsed(j) + (j.cost ? ` · $${j.cost.toFixed(2)}` : "");
    const atBottom = logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight < 40;
    logBox.replaceChildren(...lines);
    if (atBottom) logBox.scrollTop = logBox.scrollHeight;
    $("#joblog-err").replaceChildren(j.error ? h("pre", { class: "log-line err" }, j.error) : "");
    $("#joblog-actions").replaceChildren(...jobActions(j));
    return;
  }
  main().replaceChildren(h("div", { class: "joblog" },
    h("div", { class: "src" }, h("a", { href: j.source.startsWith("http") ? j.source : null, target: "_blank", rel: "noopener" }, j.source)),
    h("h1", { id: "joblog-label" }, j.label || j.state),
    h("div", { id: "joblog-steps", style: { maxWidth: "420px", margin: "6px 0 10px" } }, stepBars(j)),
    h("div", { class: "s", id: "joblog-time" }, elapsed(j)),
    j.focus ? h("p", {}, "Focus: ", j.focus) : null,
    h("div", { id: "joblog-actions", style: { display: "flex", gap: "8px", margin: "14px 0" } }, jobActions(j)),
    h("div", { id: "joblog-err" }, j.error ? h("pre", { class: "log-line err" }, j.error) : ""),
    h("pre", { id: "joblog-lines" }, lines)));
}

function jobActions(j) {
  const out = [];
  if (["queued", "running"].includes(j.state)) out.push(h("button", { class: "ghost danger", onclick: () => api(`/api/jobs/${j.id}/cancel`, {}).catch((e) => toast(e.message, true)) }, "Stop"));
  if (j.folder && j.reports.length) out.push(h("button", { class: "primary", onclick: () => openVideo(j.folder) }, "Open the analysis"));
  if (j.state === "failed" && /Connections|needs a login|logged in/.test(j.error || "")) out.push(h("button", { class: "primary", onclick: openConnections }, "Open Connections"));
  if (["failed", "stopped"].includes(j.state)) out.push(h("button", { class: "ghost", onclick: () => startJob(j.source, j.mode, { focus: j.focus, fresh: false }) }, "Try again"));
  return out;
}

// ---------------------------------------------------------------- video view
let player = null;

async function openVideo(id, tab) {
  let d;
  try {
    d = await api(`/api/video/${encodeURIComponent(id)}`);
  } catch (e) {
    return toast(e.message, true);
  }
  S.view = { kind: "video", id, tab };
  renderSide();
  const s = d.summary, data = d.data || {}, meta = data.meta || {}, pace = data.pacing || {}, sp = data.speech || {};
  const order = ["full", "style", "info"].filter((m) => d.reports[m]);
  const tabs = [...order, d.transcript ? "transcript" : null, "frames"].filter(Boolean);
  let cur = tab && tabs.includes(tab) ? tab : tabs[0];

  const chips = [
    ["Views", fmtNum(meta.views)], ["Likes", fmtNum(meta.likes)], ["Comments", fmtNum(meta.comments)],
    ["Engagement", meta.engagement_rate_pct != null ? meta.engagement_rate_pct.toFixed(2) + "%" : null],
    ["Length", fmtDur(data.specs && data.specs.duration_s)], ["Cuts/min", pace.cuts_per_minute],
    ["Avg shot", pace.avg_shot_s != null ? pace.avg_shot_s + "s" : null], ["WPM", sp.wpm_while_talking],
    ["Posted", meta.upload_date],
  ].filter(([, v]) => v != null && v !== "");

  const body = h("div", { class: "doc-body" });
  const tabBar = h("div", { class: "tabs" });
  const seek = (t) => {
    if (player) {
      player.currentTime = t;
      player.play().catch(() => {});
    } else toast("No video file saved for this one (long videos are deleted after the scan).");
  };

  function drawTab() {
    S.view.tab = cur;
    tabBar.replaceChildren(
      ...tabs.map((t) => h("button", { class: t === cur ? "on" : "", onclick: () => { cur = t; drawTab(); } },
        MODE_LABEL[t] || (t === "transcript" ? "Transcript" : "Frames"))),
      h("span", { class: "spacer" }),
      h("div", { class: "tools" }, tabTools()));
    body.replaceChildren();
    body.scrollTop = 0;
    if (d.reports[cur]) {
      const el = md(d.reports[cur]);
      linkTimestamps(el, seek);
      body.append(el);
    } else if (cur === "transcript") {
      body.append(h("div", {}, d.transcript.map((seg) =>
        h("div", { class: "tr-line", "data-t": seg.start },
          h("span", { class: "ts", onclick: () => seek(seg.start) }, fmtTs(seg.start)),
          h("span", {}, seg.text))),
        h("p", { class: "empty" }, `Transcript: ${d.transcript_engine || ""}`)));
    } else if (cur === "frames") {
      const modes = Object.keys(d.frames);
      for (const m of modes) {
        body.append(h("h3", {}, `${MODE_LABEL[m] || m} frames (${d.frames[m].length})`),
          h("div", { class: "frames" }, d.frames[m].map((f) =>
            h("div", { class: "frame", onclick: () => seek(f.t) },
              h("img", { src: fileUrl(id, f.file), loading: "lazy", alt: "" }),
              h("div", { class: "cap" }, h("b", {}, fmtTs(f.t)), " ", f.label)))));
      }
      if (d.contact_sheet) body.append(h("h3", {}, "Contact sheet"), h("img", { class: "sheet", src: fileUrl(id, "contact_sheet.jpg"), alt: "" }));
    }
  }

  function tabTools() {
    const tools = [];
    if (d.reports[cur]) {
      tools.push(h("button", { class: "small", onclick: () => copy(d.reports[cur], "Report copied") }, "Copy report"));
      tools.push(h("button", { class: "small", title: "Report with a header that tells a Claude chat what it is",
        onclick: () => copy(`Below is a vidscope ${cur} report of a video: "${s.title}" by ${s.creator || "unknown"} (${platformName(s.platform)}, ${s.url || ""}). Use it as the source of truth about this video.\n\n${d.reports[cur]}`, "Copied for a Claude chat") }, "Copy for Claude"));
    }
    if (cur === "transcript") tools.push(h("button", { class: "small", onclick: () => copy(d.transcript.map((x) => `[${fmtTs(x.start)}] ${x.text}`).join("\n"), "Transcript copied") }, "Copy transcript"));
    for (const m of ["style", "info"]) {
      if (!d.reports[m] && !d.reports.full) {
        tools.push(h("button", { class: "small", title: `Run ${m} mode on this video (reuses the download)`, onclick: () => startJob(s.url, m, { focus: "", fresh: false }) }, `Run ${MODE_LABEL[m]}`));
      }
    }
    if (s.url && s.url.startsWith("http")) tools.push(h("a", { class: "small", href: s.url, target: "_blank", rel: "noopener" }, "Original"));
    tools.push(h("button", { class: "small danger", title: "Move this analysis to the Trash", onclick: async () => {
      if (!confirm(`Move "${s.title}" to the Trash? You can restore it from the Trash.`)) return;
      try { await api(`/api/video/${encodeURIComponent(id)}/trash`, {}); toast("Moved to the Trash"); await refresh(); renderHome(); } catch (e) { toast(e.message, true); }
    } }, "Trash"));
    return tools;
  }

  const doc = h("section", { class: "doc" },
    h("div", { class: "doc-head" },
      h("h1", {}, s.title),
      h("div", { class: "by" }, [s.creator, s.handle && !/^\d+$/.test(s.handle) ? "@" + s.handle : null, platformName(s.platform)].filter(Boolean).join(" · ")),
      h("div", { class: "chips" }, chips.map(([k, v]) => h("span", { class: "chip" }, `${k} `, h("b", {}, String(v))))),
      tabBar),
    body);

  // right panel: player + chat
  player = null;
  const right = h("section", { class: "right" });
  if (d.video) {
    player = h("video", { src: fileUrl(id, d.video), controls: true, preload: "metadata", playsinline: true });
    const tnow = h("span", { class: "tnow" }, "0:00.0");
    player.addEventListener("timeupdate", () => {
      tnow.textContent = fmtTs(player.currentTime);
      if (cur === "transcript") {
        const lines = body.querySelectorAll(".tr-line");
        let hit = null;
        lines.forEach((l) => { if (Number(l.dataset.t) <= player.currentTime + 0.05) hit = l; });
        lines.forEach((l) => l.classList.toggle("now", l === hit));
      }
    });
    const pl = h("div", { class: "player" }, player, h("div", { class: "player-tools" }, tnow,
      h("button", { class: "collapse", onclick: (e) => { player.classList.toggle("hidden"); e.target.textContent = player.classList.contains("hidden") ? "Show video" : "Hide video"; } }, "Hide video")));
    right.append(pl);
  } else {
    right.append(h("div", { class: "player" }, h("div", { class: "no-video" }, "No video file kept for this one. Timestamps still work in the transcript and frames.")));
  }
  const chatBox = h("div", { class: "chat" });
  right.append(chatBox);
  main().replaceChildren(h("div", { class: "video" }, doc, right));
  drawTab();
  try {
    const c = await api(`/api/video/${encodeURIComponent(id)}/chat`);
    mountChat(chatBox, c.id, {
      title: "Ask about this video",
      suggestions: [
        "Turn this into a reel script for me, using its structure and delivery but my voice.",
        "What are the 3 most reusable patterns in this video, and how would I use each?",
        "Write 5 hooks in this video's hook pattern for a topic I'll give you.",
        "Which claims here would you not repeat, and why?",
      ],
    });
  } catch (e) {
    chatBox.append(h("div", { class: "empty" }, e.message));
  }
}

// ---------------------------------------------------------------- chat
let chatPoll = null;

async function mountChat(box, cid, opts) {
  clearTimeout(chatPoll);
  const msgs = h("div", { class: "msgs" });
  const ta = h("textarea", { placeholder: "Ask anything, or ask for content. Enter sends, Shift+Enter for a new line. Drop files here." });
  const fileIn = h("input", { type: "file", multiple: true, hidden: true });
  const attached = h("div", { class: "attached" });
  const web = h("input", { type: "checkbox" });
  const model = h("select", {}, h("option", { value: "sonnet" }, "Sonnet"), h("option", { value: "opus" }, "Opus"), h("option", { value: "haiku" }, "Haiku"));
  model.value = localStorage.getItem("vidscope-model") || "sonnet";
  model.addEventListener("change", () => localStorage.setItem("vidscope-model", model.value));
  const sendBtn = h("button", { class: "primary" }, "Send");
  const stopBtn = h("button", { class: "ghost danger hidden" }, "Stop");
  const files = [];
  let chat = null;
  let shown = -1;

  const composer = h("div", { class: "composer" }, attached, ta,
    h("div", { class: "row" },
      h("label", { class: "small file-btn", title: "Attach files (images, PDFs, docs, text)" }, "Attach", fileIn),
      h("label", { class: "check", title: "Lets Claude search the web. Uses more." }, web, "Web"),
      model, h("span", { class: "grow" }), stopBtn, sendBtn));
  const head = h("div", { class: "chat-head" });
  box.replaceChildren(head, msgs, composer);

  function drawAttached() {
    attached.replaceChildren(...files.map((f, i) => h("span", { class: "badge y", title: "Remove", onclick: () => { files.splice(i, 1); drawAttached(); } }, f + " ×")));
  }
  async function addFiles(list) {
    for (const f of list) {
      try {
        toast(`Attaching ${f.name}...`);
        const r = await upload(`/api/chats/${cid}/upload`, f);
        files.push(r.name);
        drawAttached();
        toast(`Attached ${r.name}`);
      } catch (e) {
        toast(e.message, true);
      }
    }
  }
  fileIn.addEventListener("change", () => { addFiles([...fileIn.files]); fileIn.value = ""; });
  composer.addEventListener("dragover", (e) => { e.preventDefault(); composer.classList.add("drag"); });
  composer.addEventListener("dragleave", () => composer.classList.remove("drag"));
  composer.addEventListener("drop", (e) => { e.preventDefault(); composer.classList.remove("drag"); addFiles([...e.dataTransfer.files]); });
  ta.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
  });
  ta.addEventListener("input", () => { ta.style.height = "auto"; ta.style.height = Math.min(220, ta.scrollHeight) + "px"; });
  sendBtn.addEventListener("click", send);
  stopBtn.addEventListener("click", () => api(`/api/chats/${cid}/stop`, {}).catch(() => {}));

  async function send(textOverride) {
    const text = (typeof textOverride === "string" ? textOverride : ta.value).trim();
    if (!text || (chat && chat.live && chat.live.running)) return;
    try {
      await api(`/api/chats/${cid}/send`, { text, files: [...files], web: web.checked, model: model.value, budget: 1.0 });
      ta.value = "";
      ta.style.height = "";
      files.length = 0;
      drawAttached();
      await poll(true);
    } catch (e) {
      toast(e.message, true);
    }
  }

  function msgEl(m) {
    if (m.role === "user") {
      return h("div", { class: "msg user" }, m.text,
        m.files && m.files.length ? h("div", { class: "files" }, m.files.map((f) => h("a", { class: "badge", href: chatFileUrl(cid, f), target: "_blank", rel: "noopener" }, f))) : null);
    }
    const el = h("div", { class: "msg assistant" });
    if (m.text) {
      const body = md(m.text);
      if (player) linkTimestamps(body, (t) => { player.currentTime = t; player.play().catch(() => {}); });
      el.append(body);
    }
    if (m.error) el.append(h("div", { class: "err" }, m.error === "error_max_budget_usd" ? "Stopped at the $1 cap for one message. Ask a narrower question or split it." : m.error));
    el.append(h("div", { class: "foot" },
      m.text ? h("button", { class: "small", onclick: () => copy(m.text) }, "Copy") : null,
      m.cost ? h("span", {}, `$${m.cost.toFixed(2)}`) : null));
    return el;
  }

  function draw() {
    head.replaceChildren(...[h("div", { class: "title" }, opts.title || chat.title),
      opts.headExtra ? opts.headExtra(chat) : null].filter(Boolean));
    const n = chat.messages.length;
    if (shown !== n) {
      msgs.replaceChildren(...chat.messages.map(msgEl));
      if (!n && opts.suggestions) {
        msgs.append(h("div", { class: "suggest" }, opts.suggestions.map((s) => h("button", { onclick: () => { ta.value = s; ta.focus(); } }, s))));
      }
      shown = n;
      msgs.scrollTop = msgs.scrollHeight;
    }
    let liveEl = $(".live", msgs);
    if (chat.live && chat.live.running) {
      if (!liveEl) { liveEl = h("div", { class: "msg assistant live" }); msgs.append(liveEl); }
      const stick = msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight < 80;
      liveEl.replaceChildren(chat.live.partial ? md(chat.live.partial) : "", h("div", { class: "status" }, chat.live.status || "Thinking"));
      if (stick) msgs.scrollTop = msgs.scrollHeight;
    } else if (liveEl) liveEl.remove();
    const running = !!(chat.live && chat.live.running);
    sendBtn.disabled = running;
    stopBtn.classList.toggle("hidden", !running);
  }

  async function poll(force) {
    clearTimeout(chatPoll);
    if (!box.isConnected) return;
    try {
      chat = await api(`/api/chats/${cid}`);
      if (force) shown = -1;
      draw();
    } catch (e) {
      toast(e.message, true);
    }
    if (chat && chat.live && chat.live.running) chatPoll = setTimeout(() => poll(false), 350);
  }
  await poll(true);
}

// ---------------------------------------------------------------- create (multi-video chats)
function openCreatePicker(existing) {
  S.view = { kind: "create-pick" };
  renderSide();
  const chosen = new Set(existing ? existing.videos : []);
  const title = h("input", { type: "text", placeholder: "Name it (optional), e.g. Hooks for my GA4 series", value: existing ? existing.title : "" });
  const list = h("div", {}, S.lib.map((v) => {
    const cb = h("input", { type: "checkbox" });
    cb.checked = chosen.has(v.id);
    const row = h("label", { class: "pick" + (cb.checked ? " on" : "") }, cb,
      h("div", { class: "thumb", style: v.thumb ? { backgroundImage: `url("${fileUrl(v.id, v.thumb)}")` } : {} }),
      h("div", {}, h("div", {}, v.title), h("div", { class: "s" }, [v.creator, platformName(v.platform), v.reports.map((r) => MODE_LABEL[r]).join(", ")].filter(Boolean).join(" · "))));
    cb.addEventListener("change", () => { cb.checked ? chosen.add(v.id) : chosen.delete(v.id); row.classList.toggle("on", cb.checked); });
    return row;
  }));
  const go = h("button", { class: "primary", onclick: async () => {
    if (!chosen.size) return toast("Pick at least one video", true);
    try {
      const c = existing ? await api(`/api/chats/${existing.id}/videos`, { videos: [...chosen] }) : await api("/api/chats", { videos: [...chosen], title: title.value.trim() });
      if (existing && title.value.trim() && title.value.trim() !== existing.title) await api(`/api/chats/${existing.id}/rename`, { title: title.value.trim() });
      await refresh();
      openCreateChat(c.id);
    } catch (e) { toast(e.message, true); }
  } }, existing ? "Save" : "Start");
  main().replaceChildren(h("div", { class: "picker" },
    h("h1", {}, existing ? "Videos in this chat" : "Make content from your videos"),
    h("p", {}, "Pick the videos Claude should draw from. It reads their reports and transcripts, plus your context, then writes in your voice."),
    h("div", { style: { display: "flex", gap: "8px", marginBottom: "16px" } }, title, go),
    S.lib.length ? list : h("p", { class: "empty" }, "Analyze a few videos first.")));
}

async function openCreateChat(cid) {
  S.view = { kind: "chat", id: cid };
  renderSide();
  player = null;
  const box = h("div", { class: "chat" });
  main().replaceChildren(h("section", { class: "right wide" }, box));
  const titles = Object.fromEntries(S.lib.map((v) => [v.id, v.title]));
  mountChat(box, cid, {
    headExtra: (c) => h("div", { class: "ctx" },
      c.videos.map((v) => h("span", { class: "badge", title: titles[v] || v, onclick: () => openVideo(v) }, (titles[v] || v).slice(0, 28))),
      h("button", { class: "small", onclick: () => openCreatePicker(c) }, "Edit"),
      h("button", { class: "small danger", onclick: async () => {
        if (!confirm("Move this chat to the Trash?")) return;
        await api(`/api/chats/${c.id}/delete`, {}).catch((e) => toast(e.message, true));
        await refresh();
        renderHome();
      } }, "Delete")),
    suggestions: [
      "Compare the hooks in these videos. What pattern do the strongest ones share?",
      "Write me a reel script that uses the best structure and delivery from these videos, on a topic I'll give you.",
      "Make a list of 10 content ideas for me based on what these videos do well.",
      "What do these videos teach that I could turn into a carousel? Draft the slides.",
    ],
  });
}

// ---------------------------------------------------------------- my context
const CONTEXT_TEMPLATE = `# My context

## Who I am
(name, what I do, what I'm known for)

## Who I make content for
(the audience, what they want, what they already know)

## My voice
(how I talk: sentence length, humor, words I use, examples of lines that sound like me)

## Rules
(never use em dashes, words I never use, claims I can and can't make, numbers I'm allowed to use)

## What I'm making now
(series, formats, platforms, posting rhythm)
`;

async function openContext() {
  S.view = { kind: "context" };
  renderSide();
  let text = "";
  try { text = (await api("/api/context")).text; } catch (e) { toast(e.message, true); }
  const ta = h("textarea", { spellcheck: "true" });
  ta.value = text || CONTEXT_TEMPLATE;
  const save = async () => {
    try { await api("/api/context", { text: ta.value }); toast("Saved"); S.contextSet = !!ta.value.trim(); renderSide(); } catch (e) { toast(e.message, true); }
  };
  ta.addEventListener("keydown", (e) => { if ((e.metaKey || e.ctrlKey) && e.key === "s") { e.preventDefault(); save(); } });
  main().replaceChildren(h("div", { class: "context" },
    h("h1", {}, "My context"),
    h("p", {}, "Claude reads this in every chat before it writes anything for you. Paste your brand rules, voice notes and the facts you're allowed to use. Saved to ~/vidscope/_context.md. ⌘S saves."),
    ta,
    h("div", {}, h("button", { class: "primary", onclick: save }, "Save"))));
}

// ---------------------------------------------------------------- connections
const PLATFORMS = [
  { key: "instagram", name: "Instagram", site: "instagram.com", need: "Needed: Instagram stopped letting anyone download without a login (late Dec 2026)." },
  { key: "facebook", name: "Facebook", site: "facebook.com", need: "Needed for most Facebook reels." },
  { key: "tiktok", name: "TikTok", site: "tiktok.com", need: "Only for age-restricted or private TikToks." },
  { key: "youtube", name: "YouTube", site: "youtube.com", need: "Only for age-restricted YouTube videos." },
];
const ago = (iso) => {
  if (!iso) return "";
  const s = (Date.now() - new Date(iso)) / 1000;
  return s < 90 ? "just now" : s < 5400 ? `${Math.round(s / 60)} min ago` : s < 172800 ? `${Math.round(s / 3600)} h ago` : `${Math.round(s / 86400)} days ago`;
};

async function openConnections() {
  S.view = { kind: "connections" };
  renderSide();
  const wrap = h("div", { class: "conn" }, h("p", { class: "empty" }, "Checking your browsers..."));
  main().replaceChildren(wrap);
  let st;
  try { st = await api("/api/connections"); } catch (e) { return toast(e.message, true); }
  if (S.view.kind !== "connections") return;

  const fileCard = (p) => {
    const f = st.files[p.key] || {};
    const fileIn = h("input", { type: "file", accept: ".txt,text/plain", hidden: true });
    let pill;
    if (f.connected && f.last_error && (!f.last_ok || f.last_fail > f.last_ok)) pill = h("span", { class: "pill bad" }, "Logged out: add a fresh file");
    else if (f.connected) pill = h("span", { class: "pill ok" }, "Connected");
    else pill = h("span", { class: "pill" }, "Not connected");
    const send = async (file) => {
      try {
        toast(`Checking ${file.name}...`);
        await upload(`/api/connections/cookies?platform=${p.key}`, file);
        toast(`${p.name} login saved`);
        openConnections();
      } catch (e) { toast(e.message, true); }
    };
    fileIn.addEventListener("change", () => fileIn.files[0] && send(fileIn.files[0]));
    const card = h("div", { class: "conn-card" },
      h("div", { class: "conn-row" },
        h("span", { class: "conn-name" }, p.name), pill, h("span", { class: "grow" }),
        h("label", { class: "ghost file-btn" }, f.connected ? "Replace file" : "Add login file", fileIn),
        f.connected ? h("button", { class: "small danger", onclick: async () => {
          if (!confirm(`Remove the ${p.name} login file from vidscope?`)) return;
          try { await api("/api/connections/cookies-remove", { platform: p.key }); openConnections(); } catch (e) { toast(e.message, true); }
        } }, "Remove") : null),
      h("div", { class: "conn-meta" }, [p.need,
        f.added ? ` File added ${ago(f.added)}.` : "",
        f.last_ok ? ` Last worked ${ago(f.last_ok)} (${f.via}).` : ""].join("")),
      f.last_error && (!f.last_ok || f.last_fail > f.last_ok) ? h("div", { class: "conn-err" }, f.last_error.slice(0, 400)) : null);
    card.addEventListener("dragover", (e) => { e.preventDefault(); card.classList.add("drag"); });
    card.addEventListener("dragleave", () => card.classList.remove("drag"));
    card.addEventListener("drop", (e) => { e.preventDefault(); card.classList.remove("drag"); e.dataTransfer.files[0] && send(e.dataTransfer.files[0]); });
    return card;
  };

  // browser choice
  const opts = [{ spec: "", label: "Automatic", sub: "Try every browser below until one works, then remember it" }];
  for (const b of st.browsers) {
    if (b.profiles.length) {
      for (const pr of b.profiles) opts.push({ spec: pr.spec, label: `${b.label}: ${pr.name}`, sub: pr.state, warn: pr.state !== "login data found" });
    } else opts.push({ spec: b.spec, label: b.label, sub: b.state, warn: b.state !== "login data found" && b.state !== "installed" });
  }
  const radios = h("div", { class: "conn-card" }, opts.map((o) => {
    const r = h("input", { type: "radio", name: "browser", value: o.spec });
    r.checked = (st.saved || "") === o.spec;
    r.addEventListener("change", async () => {
      try { st = await api("/api/connections/browser", { spec: o.spec }); toast(o.spec ? `vidscope will use ${o.label}` : "Automatic"); } catch (e) { toast(e.message, true); }
    });
    return h("label", { class: "radio" }, r, h("div", {}, h("div", {}, o.label), h("div", { class: "s" + (o.warn ? " danger" : "") }, o.sub)));
  }));

  // test
  const testUrl = h("input", { type: "text", class: "grow", placeholder: "Paste any Instagram, TikTok, Facebook or YouTube link" });
  testUrl.value = st.last_instagram || "";
  const out = h("div", { class: "test-out" });
  const testBtn = h("button", { class: "primary", onclick: async () => {
    if (!testUrl.value.trim()) return testUrl.focus();
    testBtn.disabled = true;
    out.replaceChildren(h("div", { class: "status" }, "Testing (5 to 60 seconds)"));
    try {
      const r = await api("/api/connections/test", { url: testUrl.value.trim() });
      out.replaceChildren(r.ok
        ? h("div", {}, h("span", { class: "pill ok" }, "Works"), ` Reached "${r.title || "the video"}" using ${r.via}. You can run it now.`)
        : h("div", {}, h("span", { class: "pill bad" }, "Didn't work"), r.hint ? ` ${r.hint}` : "",
            h("pre", {}, (r.tried || []).join("\n"))));
      const fresh = await api("/api/connections");
      st = fresh;
    } catch (e) {
      out.replaceChildren(h("div", { class: "conn-err" }, e.message));
    } finally { testBtn.disabled = false; }
  } }, "Test");

  wrap.replaceChildren(...[
    h("h1", {}, "Connections"),
    h("p", {}, "Some videos only download through a logged-in account. vidscope never asks for a password: it uses a login file you export from your browser, or your browser's saved login."),
    h("div", { class: "note" }, h("b", {}, "Use a spare account. "), "Downloading lots of reels through an account is something Instagram can flag. Log in with a second account that just follows the creators you study, not @thatmikefam or your personal one."),
    h("h2", {}, "Login files (most reliable)"),
    PLATFORMS.map(fileCard),
    h("div", { class: "conn-card" },
      h("div", { class: "conn-name" }, "How to get a login file (about 2 minutes)"),
      h("ol", { class: "steps-list" },
        h("li", {}, "In Chrome, install the extension ", h("b", {}, "Get cookies.txt LOCALLY"), " from the Chrome Web Store (it's open source and keeps everything on your Mac)."),
        h("li", {}, "Go to instagram.com and log in with your spare account."),
        h("li", {}, "Click the extension's icon, keep the format on Netscape, and click ", h("b", {}, "Export"), ". It saves a file like www.instagram.com_cookies.txt to Downloads."),
        h("li", {}, "Drop that file on the Instagram card above (or click Add login file). Then press Test below."),
        h("li", {}, "Delete the file from Downloads afterward. vidscope keeps its own copy in ~/.vidscope, readable by you only."))),
    h("h2", {}, "Browser login (backup)"),
    st.browser_error ? h("div", { class: "conn-err" }, st.browser_error) : null,
    st.browsers.length ? radios : h("p", { class: "empty" }, "No browsers found that vidscope can read."),
    h("h2", {}, "Test"),
    h("div", { class: "conn-card" }, h("div", { class: "conn-row" }, testUrl, testBtn), out),
  ].flat().filter(Boolean));
}

// ---------------------------------------------------------------- boot
document.addEventListener("DOMContentLoaded", () => {
  if (!TOKEN) {
    document.body.replaceChildren(h("div", { class: "home" }, h("h1", {}, "Open vidscope from the Dock"), h("p", { class: "lead" }, "This window has no key, so it can't read your library.")));
    return;
  }
  setupNewForm();
  $("#go-home").addEventListener("click", renderHome);
  $("#lib-filter").addEventListener("input", renderSide);
  $("#new-create").addEventListener("click", () => openCreatePicker(null));
  $("#open-context").addEventListener("click", openContext);
  $("#open-connections").addEventListener("click", openConnections);
  renderHome();
  refresh().then(() => S.view.kind === "home" && renderHome());
});

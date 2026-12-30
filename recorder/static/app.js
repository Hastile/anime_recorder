"use strict";
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const store = {
  get(k, d = "") { try { return localStorage.getItem(k) ?? d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* 사생활 보호 모드 */ } },
};
let token = store.get("token");
let state = null;
let sheet = null;

// ---------- 공유받은 주소 ----------
// 안드로이드 앱: #token=...&share=...   /   설치한 웹앱(PWA) 공유: ?url=...&text=...&title=...
const hashParams = new URLSearchParams(location.hash.slice(1));
const queryParams = new URLSearchParams(location.search);
if (hashParams.get("token")) { token = hashParams.get("token"); store.set("token", token); }
const sharedText = [hashParams.get("share"), queryParams.get("url"), queryParams.get("text")].filter(Boolean).join(" ");
const sharedUrl = (sharedText.match(/https?:\/\/[^\s]+/) || [])[0] || "";
const sharedTitle = queryParams.get("title") || hashParams.get("title") || "";
if (location.hash || location.search) history.replaceState(null, "", location.pathname);
const nativeApp = window.AnimeRecorderApp; // 안드로이드 앱 안에서 실행 중이면 존재

// ---------- 공통 ----------
function toast(msg, isErr = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast show" + (isErr ? " error" : "");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (t.className = "toast"), 2800);
}
function buzz(ms = 40) { try { navigator.vibrate?.(ms); } catch { } }

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { Authorization: "Bearer " + token, ...(opts.body ? { "Content-Type": "application/json" } : {}) },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (res.status === 401) { askToken(); throw new Error("PC 연결이 필요합니다"); }
  if (!res.ok) {
    let msg = res.statusText;
    try { const j = await res.json(); msg = typeof j.detail === "string" ? j.detail : (j.detail?.[0]?.msg || JSON.stringify(j.detail)); } catch { }
    throw new Error(msg);
  }
  if (res.status === 204) return null;
  return (res.headers.get("content-type") || "").includes("json") ? res.json() : res.blob();
}
async function act(fn, okMsg) {
  try { const r = await fn(); if (okMsg) toast(okMsg); await refresh(); return r; }
  catch (e) { toast(e.message, true); }
}

function askToken() {
  const dlg = $("#token-dlg");
  if (dlg.open || nativeApp) return;
  $("#token-input").value = token;
  dlg.showModal();
}
$("#token-dlg").addEventListener("close", () => {
  token = $("#token-input").value.trim();
  store.set("token", token);
  refresh();
});

const fmt = (sec) => {
  if (sec == null || !isFinite(sec)) return "--:--";
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  const p = (n) => String(n).padStart(2, "0");
  return h ? `${h}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
};
const gb = (b) => (b / 1024 ** 3).toFixed(b > 100 * 1024 ** 3 ? 0 : 1) + "GB";
const fileName = (p) => (p || "").split(/[\\/]/).pop();

const post = (path, body = {}) => api(path, {method:"POST", body});
const click = (id, fn) => $(id).onclick = fn;
const text = (id, value) => $(id).textContent = value;
const option = (label, value) => new Option(label, value);
const setList = (id, items, handler) => {
  $(id).replaceChildren(...items.map(item => {
    const button = document.createElement("button");
    if (item.display) {
      const name = document.createElement("span"); name.className = "display-name";
      name.textContent = item.display;
      const sub = document.createElement("small"); sub.className = "original-title";
      sub.textContent = item.title;
      button.append(name, sub);
    } else button.textContent = item.title || item.url;
    button.onclick = () => handler(item);
    return button;
  }));
};
let pairId;
click("#pair", async () => {
  try {
    pairId = (await post("/api/pair/start", {device:"모바일 웹"})).pair_id;
    $("#pin-box").hidden = false;
    text("#pair-message","PC에 표시된 PIN을 입력하세요.");
  } catch(e) {text("#pair-message",e.message);}
});
click("#confirm-pin", async () => {
  try {
    const result = await post("/api/pair/confirm", {pair_id:pairId, pin:$("#pin").value});
    $("#token-input").value = result.token;
    $("#token-dlg").close();
  } catch(e) {text("#pair-message",e.message);}
});

function go(name) {  // 시트(자막/녹화본/상태) 열기/닫기. 탐색은 메인 화면에 항상 있다.
  sheet = name;
  document.querySelectorAll(".sheet").forEach(s => s.hidden = s.id !== name);
  $("#sheet-backdrop").hidden = !name;
  document.querySelectorAll("nav button[data-sheet]").forEach(b => b.classList.toggle("on", b.dataset.sheet === name));
  if (name === "list") act(loadFiles);
  if (name === "health") preview();
}
document.querySelectorAll("nav button[data-sheet]").forEach(b => b.onclick = () => go(sheet === b.dataset.sheet ? null : b.dataset.sheet));
click("#nav-explore", () => { go(null); $("#sites").scrollIntoView({behavior: "smooth"}); $("#query").focus({preventScroll: true}); });
document.querySelectorAll("[data-close]").forEach(b => b.onclick = () => go(null));
$("#sheet-backdrop").onclick = () => go(null);
click("#mixer",() => {
  if (confirm("전용 창을 빈 페이지로 바꾸고 무음 신호를 90초 동안 보낼까요?"))
    act(() => post("/api/audio/setup"), "볼륨 믹서에서 전용 앱을 CABLE Input으로 지정하세요");
});
click("#warning", () => go("health"));

let presets = JSON.parse(store.get("names","[]"));
function loadPresets() {
  $("#preset").replaceChildren(option("프리셋",""),option("현재 이름 저장","add"),
    ...presets.map((p,i) => option(p,String(i))),option("선택 삭제","remove"));
}
loadPresets();
$("#preset").onchange = e => {
  const v = e.target.value, title = $("#title").value.trim();
  if (v === "add" && title) presets = [title,...presets.filter(p => p !== title)].slice(0,20);
  else if (v === "remove") presets = presets.filter(p => p !== title);
  else if (presets[v]) $("#title").value = presets[v];
  else if (v === "add") toast("저장할 파일명을 먼저 입력하세요");
  store.set("names",JSON.stringify(presets)); loadPresets();
};
if (sharedUrl) {
  $("#direct").open = true;
  $("#url").value = sharedUrl;
  $("#title").value = sharedTitle;
  $("#address").value = sharedUrl;
}
let browsing = false;
function selectedSource() {
  return !$("#url").value.trim() && state?.player?.found ? state.source : null;
}
function prefixFor(s) { return store.get("prefix:"+s.key, s.prefix); }
function renderName() {
  const s = selectedSource(), auto = !!s && $("#automatic").checked;
  $("#naming").hidden = !s;
  $("#title").placeholder = auto ? "장면 메모 · 생략 가능" : "파일명 · 기본은 페이지 제목";
  if (!s) return;
  const raw = $("#start-at").value.trim();
  const sec = raw ? raw.split(":").reduce((n,x)=>60*n+Number(x),0) : state.player.time;
  const timestamp = fmt(sec).replaceAll(":","").padStart(sec>=3600?6:4,"0");
  const stem = [prefixFor(s),s.label,timestamp].filter(Boolean).join(" ");
  text("#stem",stem+" ✎");
  text("#playing",s.label+" · "+s.name);
}
$("#automatic").onchange = renderName;
$("#start-at").oninput = $("#url").oninput = renderName;
click("#stem", () => {
  const s = selectedSource();
  if (!s) return;
  const v = prompt(s.name+"\n이 작품의 접두어 (예: S2, TYBW)\n빈칸은 생략, *는 기본값 복원",prefixFor(s));
  if (v===null) return;
  const key = "prefix:"+s.key;
  if (v.trim()==="*") localStorage.removeItem(key);
  else store.set(key,v.trim().slice(0,24));
  renderName();
});
function editNote(source, title) {
  const stem = source.stem;
  const note = prompt(source.name+"\n"+stem+" · 장면 메모",title.startsWith(stem)?title.slice(stem.length).trim():"");
  return note===null ? null : (stem+" "+note.trim()).trim();
}
let busy = false;
click("#start", async () => {
  if (busy || browsing) return;
  const url = $("#url").value.trim(), current = !url && !!state?.player?.found;
  if (!url && !current && !confirm("열린 영상이 없습니다. 현재 OBS 장면을 그대로 녹화할까요?")) return;
  busy = true;
  $("#start").disabled = true;
  const s = selectedSource(), name = $("#title").value.trim();
  const naming = s && $("#automatic").checked ?
    {scene_note:name,prefix:prefixFor(s),expected_episode:s.key+":"+s.episode} :
    {title:name || (s ? state.player.title : "")};
  const r = await act(() => post("/api/record/start",{url,current,...naming,
    start_at:$("#start-at").value.trim() || null, stop_on_end:$("#auto").checked, source:"pc"}), "녹화 시작");
  busy = false;
  if (r && s) $("#title").value = "";
  if (r) {buzz(); $("#url").value = ""; $("#start-at").value = ""; $("#direct").open = false;}
  refresh();
});
click("#stop",async () => {
  if (!confirm("녹화를 멈추고 저장할까요?")) return;
  const saved = await act(() => post("/api/record/stop"),"녹화 종료");
  if (saved?.id) setList("#saved",[{title:saved.title+" · "+(saved.source?"메모 수정":"이름 변경")}],() => renameSession(saved));
});
function renameSession(s) {
  const title = s.source ? editNote(s.source,s.title) : prompt("새 이름",s.title);
  if (title) s.title = title;
  if (title) return act(() => api("/api/recordings/"+s.id,{method:"PATCH",body:{title}}),"이름 변경 완료");
}
click("#rename",() => act(() => api("/api/recordings/"+state.session.id,
  {method:"PATCH",body:{title:$("#live-title").value}}),"종료 후 적용됩니다"));
click("#pause",() => act(() => post("/api/record/"+(state.obs.paused?"resume":"pause"))));
click("#play",() => {
  // 재생이 곧 소리 켜기: 같은 탭으로 스트림(영상+소리)도 시작한다.
  if (state.player.paused) window.ensureStream?.();
  act(() => post("/api/player/"+(state.player.paused?"play":"pause")));
});
for (const [id,delta] of [["#back",-10],["#forward",10]])
  click(id,() => act(() => post("/api/player/seek",{delta})));

function renderStatus() {
  const {obs,session,player:p,browser:b,audio:a,disk,isolation} = state;
  const dot = (id, ok, warn) => { const el = $(id); el.className = "dot " + (ok ? "ok" : warn ? "warn" : "bad"); };
  dot("#dot-obs", obs.connected, false);
  dot("#dot-browser", b.alive, false);
  dot("#dot-audio", a.route_checked, !a.error);
  $("#stage-msg").hidden = document.body.classList.contains("streaming");
  text("#conn",obs.connected ? "OBS 연결" : "OBS 끊김");
  $("#conn").className = obs.connected?"ok":"bad";
  text("#disk",disk ? gb(disk.free) : "");
  $("#idle").hidden = obs.recording;
  $("#live").hidden = !obs.recording;
  $("#start").disabled = busy || browsing || state.starting || !obs.connected;
  $("#stop").disabled = $("#pause").disabled = !session;
  text("#start",busy || state.starting ? "준비 중…" : "● REC");
  text("#timer",fmt(obs.duration_ms/1000));
  text("#mode",obs.recording ? (session?.mode==="phone"?"폰 시청 · PC 녹화 중":"PC 플레이어 녹화 중")+(obs.paused?" · 일시정지":"") : (state.mode==="pc"?"PC 플레이어 대기 · 폰 시청은 브라우저 ● REC":"폰 시청 모드 · 스트림은 폴백"));
  text("#playing",session?.title || p?.title || b.title || "재생할 영상을 선택하세요");
  if (!session) renderName();
  text("#position",fmt(p?.time)); text("#duration",fmt(p?.duration));
  $("#progress").value = p?.duration ? p.time/p.duration : 0;
  text("#play",p?.found && !p.paused ? "일시정지":"재생");
  for (const id of ["#back","#forward","#play"]) $(id).disabled = !p?.found;
  for (const id of ["#prev","#next","#episode-list"]) $(id).disabled = obs.recording;
  text("#pause",obs.paused?"녹화 재개":"녹화 일시정지");
  $("#rename").disabled = !session;
  if (session && $("#live-title").dataset.id !== session.id) {
    $("#live-title").value = session.title; $("#live-title").dataset.id = session.id;
  }
  const warnings = isolation.filter(x => x.level==="warn");
  const streamError = state.stream?.error;
  const lastError = !obs.recording && state.last_error;
  $("#warning").hidden = !(lastError || a.error || streamError || warnings.length);
  text("#warning", lastError || a.error || streamError ||
    ("상태 점검 · 확인 필요 "+warnings.length+"건 ›"));
  const lines = [
    "OBS  " + (obs.error || (obs.recording ? (obs.paused ? "일시정지":"녹화 중") : "대기")),
    "녹화 폴더  " + (obs.record_directory || "미확인"),
    "남은 공간  " + (disk ? gb(disk.free) : "미확인"),
    "장면  " + (obs.scene || "미확인"),
    ...Object.values(obs.bindings || {}).map(x => x.name+" · "+(x.bound?"창 일치":"미확인")+" · "+
       (x.enabled?"활성":"꺼짐")+(x.monitoring?" · "+x.monitoring:"")+"\n"+(x.window || "")),
    "브라우저  " + (b.alive?"실행 중":"미감지")+" · RAM "+(b.ram_bytes ? Math.round(b.ram_bytes/1048576)+" MB":"미확인"),
    ...b.tabs.map(t => (t.current?"▶ ":"")+t.title+"\n"+t.url),
    b.error,
    p?.found ? (p.paused?"일시정지":"재생")+" · "+fmt(p.time)+" / "+fmt(p.duration)+" · "+
      (p.muted?"음소거":"볼륨 "+Math.round((p.volume??1)*100)+"%") : "영상 없음",
    "출력  "+a.render+" · "+(a.route_checked?"무음 경로 시험 통과":"미확인"),
    "폰 오디오  "+a.listeners+"대 · 예상 지연 "+(a.latency_ms??"—")+" ms · 누락 "+a.drops,
    "폰 스트림  "+(state.stream?.connected ? "연결 · 프레임 "+state.stream.frames : "꺼짐"),
    state.stream?.error,
    a.error
  ];
  text("#report",lines.filter(Boolean).join("\n"));
  $("#checks").innerHTML = isolation.map(i => '<li class="'+(i.level==="warn"?"bad":"ok")+'">'+esc(i.msg)+'</li>').join("");
  text("#events",state.events.map(e => e.time+" · "+e.msg).join("\n"));
}
let polling = false;
async function refresh() {
  if (!token) return askToken();
  if (polling) return;
  polling = true;
  try {
    state = await api("/api/status"); renderStatus();
    nativeApp?.onStatus(JSON.stringify({recording:state.obs.recording}));
  } catch(e) {text("#conn","PC 연결 안 됨"); $("#conn").className="bad";}
  finally {polling=false;}
}
let lastImage;
async function preview() {
  if (sheet!=="health" || !$("#preview-box").open || document.hidden || !token) return;
  try {
    const blob = await api("/api/preview?width=640");
    if (blob) {
      if (lastImage) URL.revokeObjectURL(lastImage);
      $("#preview").src = lastImage = URL.createObjectURL(blob);
    }
  } catch(e) {toast(e.message,true);}
}
$("#preview-box").ontoggle = preview;

let sites = [];
// 탐색 상태 유지: 검색→작품→회차로 들어가도 이전 목록으로 돌아올 수 있고,
// 시트를 닫았다 열어도 마지막 목록이 남아 있다(재생 중 탐색 포함).
let browseStack = [], browseView = null;
function renderBrowse(view) {
  browseView = view;
  $("#site-back").hidden = !browseStack.length;
  text("#site-status", view.status || "");
  $("#range").hidden = !view.range;
  if (view.range) {
    const jump = $("#jump");
    jump.placeholder = "1~" + view.range.count + "화 중 바로 이동"; jump.max = view.range.count; jump.value = "";
    click("#jump-play", () => {
      const n = Number(jump.value);
      if (!jump.value || n < 1 || n > view.range.count) return toast("1~" + view.range.count + "화 사이 번호를 입력하세요");
      siteAction("watch", view.range.base + jump.value);
    });
    // 긴 작품은 100화 구간 칩으로 목록을 바로 만든다(서버 호출 없음).
    const chips = $("#range-chips");
    chips.replaceChildren();
    if (view.range.count > 100) {
      for (let from = 1; from <= view.range.count; from += 100) {
        const to = Math.min(from + 99, view.range.count);
        const b = document.createElement("button");
        b.textContent = from + "–" + to;
        b.onclick = () => renderBrowse({...view, generated: [from, to],
          items: Array.from({length: to - from + 1}, (_, i) =>
            ({url: view.range.base + (from + i), title: (from + i) + "화"}))});
        chips.append(b);
      }
    }
  }
  setList("#results", view.items, item => siteAction(view.next, item.url));
  if (view.current)  // 지금 보는 회차 표시
    [...$("#results").children].forEach((b, i) => {
      const ep = (view.items[i]?.url.match(/[?&]ep=([0-9.]+)/) || [])[1];
      if (ep === String(view.current)) { b.classList.add("current"); b.textContent += " · 재생 중"; }
    });
}
click("#site-back", () => { const prev = browseStack.pop(); if (prev) renderBrowse(prev); });
async function loadSites() {
  const data = await api("/api/sites");
  sites = data.sites;
  $("#site-list").replaceChildren(option("저장한 사이트",""),...sites.map((s,i) => option(new URL(s.home).host,String(i))));
  setList("#recent",data.recent,item => siteAction("watch",item.url));
}
$("#site-list").onchange = e => {
  const s = sites[e.target.value]; if (!s) return;
  $("#address").value = s.home;
  $("#spec").value = JSON.stringify(s,null,2);
  text("#suggestions","저장된 규칙");
  $("#editor").hidden = false;
};
async function siteAction(action,url="",value="") {
  if (browsing) return;
  browsing = true;
  $("#sites").setAttribute("aria-busy","true");
  $("#start").disabled = true;
  text("#site-status","PC에서 처리 중…");
  try {
    const r = await post("/api/sites",{action,url,value});
    text("#site-status",r.title || "완료");
    if (action === "discover") {
      $("#editor").hidden = false;
      text("#suggestions",["제목 후보 · "+r.titles.join(", "),"에피소드 · "+(r.patterns.join(", ")||"미확인"),
        "영상 "+r.videos+"개 · 검색창 "+(r.spec.search || "미확인"),"다른 페이지 규칙도 확인하고 저장하세요."].join("\n"));
      $("#spec").value = JSON.stringify(r.spec,null,2);
    }
    if (r.results || r.episodes) {
      // 새 목록으로 들어가기 전 현재 목록을 쌓아 둔다. 검색을 새로 하면 초기화.
      if (action === "search") browseStack = [];
      else if (browseView) browseStack.push(browseView);
      renderBrowse({
        items: r.results || r.episodes,
        next: r.results ? "episodes" : "watch",
        status: r.title || "완료",
        current: r.current || null,
        // 특정 화수 이동은 목록이 다 보여도 항상 연다.
        range: r.base && r.count ? {base: r.base, count: r.count} : null,
      });
      $("#sites").scrollIntoView({behavior: "smooth"});
    }
    if (r.qualities) {
      $("#quality").disabled = !r.qualities.length;
      $("#quality").replaceChildren(...(r.qualities.length ? r.qualities.map(q => new Option(q.title,q.value,false,q.selected)) : [option("화질","")]));
    }
    if (["watch","next","previous"].includes(action)) {
      $("#url").value = ""; $("#start-at").value = ""; $("#automatic").checked=true; go(null);
      window.scrollTo({top: 0, behavior: "smooth"});
      window.ensureStream?.();  // 재생 시작이 곧 소리 켜기
      setTimeout(() => loadCcTracks(true), 2500);  // 한글자막 우선 적용
    }
    await refresh();
  } catch(e) {text("#site-status",e.message); toast(e.message,true);}
  finally {
    browsing = false;
    $("#sites").removeAttribute("aria-busy");
    if (state) renderStatus();
  }
}
click("#rea",()=>{
  $("#address").value="https://reanime.cz";
  $("#site-list").value=""; $("#editor").hidden=true; $("#query").focus();
  text("#site-status","Reanime · 영문 또는 자주 쓰는 한글 작품명으로 검색");
});
$("#query").onkeydown=e=>{if(e.key==="Enter" && !e.isComposing) $("#search").click();};
click("#episode-list", () => siteAction("episodes", ""));  // 지금 작품 회차 목록(재생 유지)
for (const name of ["discover","search","episodes","watch"])
  click("#"+name,() => siteAction(name,$("#address").value.trim(),$("#query").value.trim()));
click("#prev",() => siteAction("previous"));
click("#next",() => siteAction("next"));
$("#quality").onchange = e => siteAction("quality","",e.target.value);
click("#save-spec",() => act(async () => {
  const body = JSON.parse($("#spec").value);
  await api("/api/sites",{method:"PUT",body});
  $("#editor").hidden = true; $("#address").value = body.home;
  await loadSites();
},"사이트 규칙 저장 완료"));

function button(parent,label,fn,danger=false) {
  const b = document.createElement("button"); b.textContent=label;
  if (danger) b.className="danger";
  b.onclick = () => act(fn); parent.append(b);
}
async function loadFiles() {
  text("#root",state?.recordings_dir || "");
  const history = await api("/api/recordings");
  let files = [], error = "";
  try { files = await api("/api/files"); } catch(e) {error = e.message;}
  text("#files",error || (files.length?"":"녹화 파일이 없습니다"));
  for (const file of files) {
    const path = file.path, name=fileName(path);
    const card = document.createElement("article");
    card.innerHTML = "<b>"+esc(path)+"</b><p>"+(file.size/1048576).toFixed(1)+" MB · "+
      new Date(file.modified*1000).toLocaleString()+" · <time>"+fmt(file.duration)+"</time></p><div class=row></div>";
    const row = card.querySelector(".row");
    if (file.duration == null) button(row,"길이",async () => {
      const {duration} = await api("/api/files/duration?path="+encodeURIComponent(path));
      card.querySelector("time").textContent = duration==null ? "ffprobe 확인 필요" : fmt(duration);
    });
    if (file.source) {
      const info = document.createElement("p");
      info.textContent = file.source.name+" · "+file.source.label+" · 원본 "+fmt(file.source.position)+" / "+fmt(file.source.duration);
      card.insertBefore(info,row);
      button(row,"메모",async () => {
        const title = editNote(file.source,name.replace(/\.[^.]+$/,""));
        if (title) {await api("/api/files",{method:"PATCH",body:{path,title}}); await loadFiles();}
      });
    }
    button(row,"이름",async () => {
      const title = prompt("새 이름 (확장자 제외)",name.replace(/\.[^.]+$/,""));
      if (title) {await api("/api/files",{method:"PATCH",body:{path,title}}); await loadFiles();}
    });
    button(row,"이동",async () => {
      const folder = prompt("하위 폴더 (빈칸은 최상위)",path.split("/").slice(0,-1).join("/"));
      if (folder!==null) {await api("/api/files",{method:"PATCH",body:{path,folder}}); await loadFiles();}
    });
    button(row,"삭제",async () => {
      if (!confirm("PC에서 "+path+" 파일을 삭제할까요?")) return;
      const ticket = await post("/api/files/confirm-delete",{path});
      if (!confirm("영구 삭제합니다. 복구할 수 없습니다.\n"+ticket.path)) return;
      await api("/api/files",{method:"DELETE",body:ticket}); await loadFiles();
    },true);
    $("#files").append(card);
  }
  text("#history","");
  for (const s of history) {
    const card = document.createElement("article");
    card.textContent = s.started_at+" · "+s.title;
    if (s.ended_at) button(card,"이력에서만 삭제",async () => {
      if (confirm("파일은 그대로 두고 기록만 지울까요?")) {
        await api("/api/recordings/"+s.id,{method:"DELETE"}); await loadFiles();
      }
    });
    $("#history").append(card);
  }
}
click("#reload",() => act(loadFiles));
if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js").catch(() => {});
refresh();
act(loadSites);
setInterval(() => !document.hidden && refresh(), 1500);
// 자막 오버레이: PC 플레이어의 소프트 자막을 따로 받아 영상 위에 얹는다.
// 영상 스트림 지연만큼 늦춰 표시해야 입모양과 맞는다.
// 설정은 비디오 안 팝업이 아니라 큰 시트에서 한다.
let captionText = "", captionTimer = null;
const cc = {
  on: store.get("cc:on", "1") !== "0",
  size: store.get("cc:size", "17"),
  korean: store.get("cc:korean", "1") !== "0",  // 한글자막 우선
  label: store.get("cc:label", ""),             // 마지막으로 고른 트랙 라벨
};
let ccTracks = [], ccAppliedFor = "";
function applyCc() {
  $("#cc-on").checked = cc.on;
  $("#cc-korean").checked = cc.korean;
  $("#caption").style.fontSize = cc.size + "px";
  $("#cc-btn").classList.toggle("off", !cc.on);
  document.querySelectorAll("#cc-sizes button").forEach(b =>
    b.classList.toggle("on", b.dataset.size === cc.size));
  if (!cc.on) { captionText = ""; $("#caption").hidden = true; }
}
click("#cc-btn", () => { go("cc-sheet"); loadCcTracks(false); });
$("#cc-on").onchange = e => { cc.on = e.target.checked; store.set("cc:on", cc.on ? "1" : "0"); applyCc(); };
$("#cc-korean").onchange = e => { cc.korean = e.target.checked; store.set("cc:korean", cc.korean ? "1" : "0"); if (cc.korean) loadCcTracks(true); };
document.querySelectorAll("#cc-sizes button").forEach(b => b.onclick = () => {
  cc.size = b.dataset.size; store.set("cc:size", cc.size); applyCc();
});
click("#cc-reload", () => loadCcTracks(false));
applyCc();
const isKorean = t => /korean|한국/i.test((t.label || "") + " " + (t.language || ""));
function renderCcTracks() {
  const box = $("#cc-tracks");
  box.replaceChildren();
  const mk = (label, sub, selected, fn) => {
    const b = document.createElement("button");
    b.className = "cc-track" + (selected ? " on" : "");
    b.innerHTML = "<span>" + esc(label) + "</span>" + (sub ? "<small>" + esc(sub) + "</small>" : "");
    b.onclick = fn;
    box.append(b);
  };
  mk("끄기", "", ccTracks.length > 0 && ccTracks.every(t => t.mode !== "showing"),
     () => setCcTrack({index: -1, label: "끄기"}));
  for (const t of ccTracks)
    mk(t.label || t.language || ("트랙 " + (t.index + 1)),
       isKorean(t) ? "한글자막" : (t.language || ""),
       t.mode === "showing", () => setCcTrack(t));
}
async function setCcTrack(t) {
  text("#cc-status", "자막 변경 중…");
  try {
    const r = await post("/api/player/caption/track",
      {index: t.index ?? -2, label: t.label || "", language: t.language || ""});
    cc.label = t.label || ""; store.set("cc:label", cc.label);
    if (r.tracks?.length) { ccTracks = r.tracks; renderCcTracks(); }
    text("#cc-status", r.message || "자막 변경 완료");
    toast(r.message || "자막 변경 완료");
    refresh();
  } catch (e) { text("#cc-status", e.message); toast(e.message, true); }
}
async function loadCcTracks(autoApply) {
  if (!token) return;
  text("#cc-status", "플레이어 자막 메뉴에서 트랙을 읽는 중…");
  try {
    const r = await api("/api/player/caption/tracks");
    ccTracks = r.tracks || [];
    renderCcTracks();
    text("#cc-status", r.message || (ccTracks.length
      ? "트랙 " + ccTracks.length + "개 · 눌러서 변경" : "자막 트랙이 없습니다"));
    // 한글자막 우선: 재생 시작 후 한 번만 자동 적용한다.
    const title = state?.player?.title || "";
    if (autoApply && cc.korean && ccTracks.length && ccAppliedFor !== title) {
      const ko = ccTracks.find(isKorean);
      if (ko && ko.mode !== "showing") { ccAppliedFor = title; await setCcTrack(ko); }
      else if (ko) ccAppliedFor = title;
    }
  } catch (e) { text("#cc-status", e.message); }
}
async function pollCaption() {
  if (!cc.on) return;
  if (document.hidden || !state?.player?.found || state.player.paused) {
    if (state?.player?.paused && captionText) { captionText = ""; $("#caption").hidden = true; }
    return;
  }
  try {
    const c = await api("/api/player/caption");
    const next = c?.text || "";
    if (next === captionText) return;
    captionText = next;
    clearTimeout(captionTimer);
    const delay = Math.min(2000, Math.max(0, window.streamDelayMs || 0));
    captionTimer = setTimeout(() => {
      const el = $("#caption");
      el.textContent = captionText;
      el.hidden = !captionText;
    }, delay);
  } catch { /* 자막 실패는 조용히 무시 */ }
}
setInterval(pollCaption, 400);
setInterval(preview, 3000);
document.addEventListener("visibilitychange",() => {if(!document.hidden) refresh();});

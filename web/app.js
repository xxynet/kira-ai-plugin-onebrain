const $ = id => document.getElementById(id);
let state, index = -1, chosen = new Set(), selectedOnly = false, busy = false;
const group = () => state.groups[index];
const dirty = () => {
  const old = group();
  return old ? old.name !== $("name").value || chosen.size !== old.members.length ||
    old.members.some(id => !chosen.has(id)) : !!($("name").value || chosen.size);
};
function node(tag, text, className) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (className) el.className = className;
  return el;
}
function notice(text, error = false) {
  $("notice").textContent = text;
  $("notice").className = error ? "error" : "";
}
function translate(context) {
  if (context?.locale) lang = context.locale.startsWith("zh") ? 0 : 1;
  document.documentElement.lang = lang ? "en" : "zh";
  document.querySelectorAll("[data-t]").forEach(el => el.textContent = t(el.dataset.t));
  document.querySelectorAll("[data-placeholder]").forEach(el => {
    el.placeholder = t(el.dataset.placeholder);
    el.setAttribute("aria-label", el.placeholder);
  });
  if (state) { render(); updateLimitSummary(); }
}
function edit(i) {
  index = i;
  chosen = new Set(group()?.members);
  $("name").value = group()?.name || "";
  $("search").value = "";
  selectedOnly = false;
  $("list").scrollTop = 0;
  notice("");
  render();
}
async function switchGroup(i) {
  if (dirty() && !await ask(t("discard"))) return;
  edit(i);
  if (i === -1) $("name").focus();
}
function render() {
  $("count").textContent = state.groups.length;
  $("remove").hidden = !group();
  $("groups").replaceChildren();
  const groups = [...state.groups];
  if (!group()) groups.push({name:t("draft"),members:[]});
  groups.forEach((g, i) => {
    const id = i === state.groups.length ? -1 : i;
    const b = node("button");
    b.append(node("span",g.name),node("small",id === index ? chosen.size : g.members.length));
    b.setAttribute("aria-pressed",id === index);
    b.onclick = () => switchGroup(id);
    $("groups").append(b);
  });
  renderList();
}
function status() {
  $("total").textContent = t("amount").replace("{n}", chosen.size);
  $("warning").hidden = !state.sessions.some(s => chosen.has(s.id) && s.type === "gm");
  $("save").disabled = !dirty() || busy;
  $("status").textContent = dirty() ? t("dirty") : "";
}
function renderList() {
  status();
  $("all").setAttribute("aria-pressed",!selectedOnly);
  $("selected").setAttribute("aria-pressed",selectedOnly);
  const list = $("list"), q = $("search").value.trim().toLowerCase();
  const owners = new Map();
  state.groups.forEach((g,i) => {
    if (i !== index) g.members.forEach(id => owners.set(id,g.name));
  });
  const sessions = [...state.sessions];
  const known = new Set(sessions.map(s => s.id));
  for (const id of chosen) {
    if (!known.has(id)) sessions.unshift({id,title:t("missing"),sid:id,missing:true});
  }
  const rows = document.createDocumentFragment();
  for (const s of sessions) {
    if (selectedOnly && !chosen.has(s.id)) continue;
    if (!(s.title+" "+s.sid).toLowerCase().includes(q)) continue;
    const row = node("label",null,"row");
    const check = node("input");
    check.type = "checkbox";
    check.checked = chosen.has(s.id);
    check.disabled = owners.has(s.id);
    check.onchange = () => {
      if (check.checked) chosen.add(s.id);
      else chosen.delete(s.id);
      notice("");
      $("groups").querySelector('[aria-pressed=true] small').textContent = chosen.size;
      if (selectedOnly || s.missing) renderList();
      else status();
    };
    const text = node("div",null,"identity");
    text.title = s.title+" · "+s.sid;
    text.append(node("strong",s.title),node("code",s.sid));
    const av = node("span",s.missing ? "!" : [...s.adapter][0].toUpperCase(),"avatar");
    av.dataset.color = s.missing ? 3 : s.adapter.charCodeAt(0)%4;
    row.append(av,text);
    if (!s.missing) row.append(node("span",owners.get(s.id) || t(s.type),"tag"));
    row.append(check);
    rows.append(row);
  }
  if (!rows.childNodes.length) rows.append(node("p",t(sessions.length ? "none":"empty"),"empty"));
  list.replaceChildren(rows);
}
function readLimits() {
  return {max_records:$("maxRecords").valueAsNumber, max_chars:$("maxChars").valueAsNumber};
}
function limitsDirty() {
  const values = readLimits();
  return values.max_records !== state.limits.max_records || values.max_chars !== state.limits.max_chars;
}
function updateLimitSummary() {
  const {max_records, max_chars} = state.limits;
  $("limitSummary").textContent = t("limitSummary").replace("{n}",max_records).replace("{c}",max_chars.toLocaleString(lang ? "en" : "zh"));
  $("saveLimits").disabled = busy || !limitsDirty();
}
$("limitForm").oninput = updateLimitSummary;
$("limitForm").onsubmit = event => {
  event.preventDefault();
  const limits = readLimits();
  if (Object.values(limits).some(n => !Number.isSafeInteger(n) || n < 1)) return notice(t("invalidLimits"),true);
  request(state.groups, index, limits);
};
async function request(groups, next = 0, limits) {
  if (busy) return;
  busy = true;
  $("workspace").inert = true;
  $("limitForm").inert = true;
  $("refresh").disabled = true;
  notice(t(groups ? "saving":"loading"));
  try {
    // Folder pages can load before the host bridge receives its context.
    const pluginId = bridge?.getContext()?.pluginId ?? decodeURIComponent(location.pathname.split("/")[3]);
    const res = await fetch(`/api/plugin/${encodeURIComponent(pluginId)}/groups`,{
      method:groups ? "POST":"GET",
      headers:{"Content-Type":"application/json"},
      body:groups ? JSON.stringify({groups,limits,revision:state.revision}) : undefined,
      signal:AbortSignal.timeout(15000)
    });
    const data = await res.json();
    if (!res.ok) throw new Error(t(data.detail || String(res.status)));
    state = data;
    $("workspace").hidden = false;
    $("limits").hidden = false;
    if (!groups || limits) {
      $("maxRecords").value = state.limits.max_records;
      $("maxChars").value = state.limits.max_chars;
    }
    if (limits) {
      notice(t("limitsSaved"));
    } else {
      edit(Math.min(next,state.groups.length-1));
      if (groups) notice(t("saved"));
    }
  } catch (e) {
    notice(t("error")+" · "+e.message,true);
  } finally {
    busy = false;
    $("workspace").inert = false;
    $("refresh").disabled = false;
    $("limitForm").inert = false;
    if (state) { status(); updateLimitSummary(); }
  }
}
$("save").onclick = async () => {
  const name = $("name").value.trim();
  if (!name || state.groups.some((g,i) => i !== index && g.name.toLowerCase() === name.toLowerCase()))
    return notice(t("nameError"),true);
  if (chosen.size < 2) return notice(t("minimum"),true);
  if ([...chosen].some(id => !group()?.members.includes(id)) && !await ask(t("privacy"))) return;
  const groups = [...state.groups], target = group() ? index : groups.length;
  groups[target] = {name,members:[...chosen]};
  request(groups,target);
};
$("remove").onclick = async () => {
  if (await ask(t("confirm"))) request(state.groups.filter((_,i) => i !== index));
};
$("add").onclick = () => switchGroup(-1);
$("refresh").onclick = async () => {
  if (!state || (!dirty() && !limitsDirty()) || await ask(t("discard"))) request();
};
$("name").oninput = () => { notice(""); status(); };
$("search").oninput = renderList;
$("all").onclick = () => {selectedOnly = false; renderList();};
$("selected").onclick = () => {selectedOnly = true; renderList();};
translate();
const bridge = window.PluginPageContext;
if (bridge) {
  bridge.onContext(translate);
  bridge.ready().then(translate).catch(() => {});
}
request();
function ask(text) {
  const dialog = node("dialog");
  const buttons = node("div");
  const ok = node("button",t("accept")), cancel = node("button",t("cancel"));
  ok.id = "accept";
  buttons.append(cancel,ok);
  dialog.append(node("p",text),buttons);
  document.body.append(dialog);
  return new Promise(resolve => {
    cancel.onclick = () => dialog.close();
    ok.onclick = () => dialog.close("ok");
    dialog.onclose = () => {
      dialog.remove();
      resolve(dialog.returnValue === "ok");
    };
    dialog.showModal();
  });
}

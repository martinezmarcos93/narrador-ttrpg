"use strict";
// Interfaz de la partida. Todo pasa por la API v1; acá no hay reglas de juego.
const $ = (id) => document.getElementById(id);
const OPENING = "Comenzá la aventura: presentá una escena inicial atmosférica acorde al sistema, " +
  "sin crear ni modificar mi personaje, y terminá preguntándome qué hago.";
let session = null;
let busy = false;

// ── API ──────────────────────────────────────────────────────
function headers(json = true) {
  const h = json ? { "Content-Type": "application/json" } : {};
  const key = $("api-key").value.trim();
  if (key) h.Authorization = `Bearer ${key}`;
  return h;
}

async function api(path, body, method = body ? "POST" : "GET") {
  const isFile = body instanceof FormData;
  const res = await fetch(`/api/v1${path}`, {
    method, headers: headers(!isFile), body: isFile ? body : body ? JSON.stringify(body) : undefined,
  });
  if (res.status === 204) return {};
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(explain(data.error, res.status));
  return data;
}

const MESSAGES = {
  "a campaign with that name already exists": "Ya hay una campaña con ese nombre.",
  "campaign name needs letters or numbers and cannot be 'principal'": "Elegí otro nombre: tiene que tener letras o números.",
  "the file is not a readable PDF": "Ese archivo no es un PDF legible.",
  "the PDF has no text (scanned images need OCR first)": "El PDF no tiene texto: si es un escaneo, primero pasalo por un OCR.",
  "that manual is already loaded": "Ese manual ya está cargado.",
  "load a manual first": "Primero cargá un manual.",
  "authentication required": "El servidor pide una clave de acceso.",
  "only the administrator can change the model": "Solo quien administra el servidor puede cambiar los modelos.",
};
function explain(error, status) {
  if (status === 413) return "El archivo supera el tamaño permitido.";
  if (!error) return `El servidor respondió con un error (${status}).`;
  return MESSAGES[error.message] || error.message;
}

function showError(message) { $("error").textContent = message || ""; }
function guard(fn) {
  return async (ev) => {
    if (ev && ev.type === "submit") ev.preventDefault();
    showError("");
    try { await fn(ev); } catch (err) { showError(err.message); }
  };
}
const on = (id, type, fn) => $(id).addEventListener(type, guard(fn));
const path = (rest = "") => `/sessions/${encodeURIComponent(session.session_id)}${rest}`;

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}

// ── Inicio: campañas y modelos ───────────────────────────────
async function loadHome() {
  const [{ campanias, plantillas }, { sessions }] = await Promise.all([api("/campaigns"), api("/sessions")]);
  $("campaigns").replaceChildren(...campanias.map((c) => {
    const li = el("li");
    const last = sessions.filter((s) => s.campaign === c.id && s.messages).pop();
    li.append(el("span", c.nombre, "name"));
    if (last) li.append(button("Seguir", () => openSession(last.session_id)));
    li.append(button(last ? "Sesión nueva" : "Jugar", () => newSession(c), last ? "secondary" : ""));
    const label = [...$("system").options].find((o) => o.value === c.sistema);
    li.append(el("small", `${label ? label.text : c.sistema} · sesión ${c.sesion}`));
    return li;
  }));
  if (!campanias.length) $("campaigns").append(el("li", "Todavía no hay ninguna. Creá la primera."));
  $("template").replaceChildren(new Option("En blanco", ""), ...plantillas.map((p) => new Option(p.nombre, p.id)));
  $("system-row").hidden = false;
}

function button(text, fn, cls) {
  const b = el("button", text, cls);
  b.type = "button";
  b.addEventListener("click", guard(async () => {
    b.disabled = true;
    try { await fn(); } finally { b.disabled = false; }
  }));
  return b;
}

async function newSession(campaign) {
  const s = await api("/sessions", { campaign: campaign.id, system: campaign.sistema });
  await openSession(s.session_id);
}

on("template", "change", () => {
  const chosen = $("template").selectedOptions[0];
  $("system-row").hidden = Boolean(chosen.value);
  if (chosen.value && !$("name").value) $("name").value = chosen.text;
});
on("campaign-form", "submit", async () => {
  const campaign = await api("/campaigns", {
    name: $("name").value, system: $("system").value, template: $("template").value,
  });
  $("name").value = "";
  await newSession(campaign);
});

function showModels(m) {
  $("backend").replaceChildren(...m.opciones.map((o) => new Option(o.nombre, o.id, false, o.id === m.backend)));
  $("backend").disabled = false;
  $("local-model").replaceChildren(...m.modelos_locales.map((n) => new Option(n, n, false, n === m.modelo)));
  $("local-model-row").hidden = m.modelos_locales.length === 0;
  const lines = [m.disponible ? "Conectado." : "Sin conexión: no va a poder narrar."];
  if (m.sale_de_la_maquina) {
    lines.push("Modelos locales apagados. El texto de la partida sale de esta computadora y los proveedores gratuitos pueden usarlo para entrenar.");
    if (m.ultimo_modelo) lines.push(`Último en responder: ${m.ultimo_modelo}.`);
  }
  $("models-status").textContent = lines.join(" ");
}
async function changeModels(body) {
  $("models-status").textContent = "Cambiando…";
  try { showModels(await api("/models", body, "PUT")); } catch (err) { showModels(await api("/models")); throw err; }
}
$("models-form").addEventListener("submit", (ev) => ev.preventDefault());
on("backend", "change", () => changeModels({ backend: $("backend").value }));
on("local-model", "change", () => changeModels({ backend: "ollama", local_model: $("local-model").value }));

// ── Partida ──────────────────────────────────────────────────
async function openSession(id) {
  render(await api(`/sessions/${encodeURIComponent(id)}`), true);
  sessionStorage.setItem("session", id);
  await loadIdeas();
  $("action").focus();
}

async function refresh() { render(await api(path())); }

function render(view, withLog = false) {
  session = view;
  $("home").hidden = true;
  $("table").hidden = false;
  $("leave").hidden = false;
  $("session-status").textContent = `${view.campaign_name} · sesión ${view.session_number}`;
  if (withLog) {
    $("log").replaceChildren();
    for (const m of view.messages) if (m.content !== OPENING) addLine(m.content, m.role === "user" ? "user" : "narrator");
    hintRoll(null);
  }
  $("open-adventure").hidden = view.messages.length > 0;
  $("world").textContent = [view.world.split("\nRelojes:")[0], view.scenes].filter(Boolean).join("\n");
  $("fronts").replaceChildren(...view.fronts.map((f) => {
    const li = el("li", `${f.nombre} · ${f.tick}/${f.max}`);
    const meter = el("meter");
    Object.assign(meter, { max: f.max, value: f.tick });
    meter.setAttribute("aria-label", `Reloj de ${f.nombre}`);
    li.append(meter);
    return li;
  }));
  if (!view.fronts.length) $("fronts").append(el("li", "Ningún frente en marcha.", "hint"));
  $("vault-path").textContent = view.vault_path ? `Notas para Obsidian: ${view.vault_path}` : "";
  $("manuals").replaceChildren(...view.manuals.map((n) => el("li", n)));
  if (!view.manuals.length) $("manuals").append(el("li", "Sin manuales. Podés jugar igual; con uno, el narrador cita sus reglas.", "hint"));
  $("build-vault").disabled = $("clear-manuals").disabled = !view.manuals.length;
  renderSheet(view);
}

function renderSheet(view) {
  $("sheet-json").value = JSON.stringify(view.character, null, 2);
  $("sheet").replaceChildren(...view.sheet.flatMap((section) => {
    const list = el("dl");
    for (const f of section.campos) {
      const row = el("div", undefined, "sheet-row");
      const value = el("dd", f.texto);
      if (f.max && section.nombre !== "Salud" && f.max <= 10) {
        value.replaceChildren(el("span", "●".repeat(f.puntos) + "○".repeat(f.max - f.puntos), "dots"));
        value.setAttribute("aria-label", `${f.texto} de ${f.max}`);
      }
      row.append(el("dt", f.etiqueta), value);
      list.append(row);
    }
    return [el("h3", section.nombre), list];
  }));
  if (!view.sheet.length) $("sheet").append(el("p", "Sin personaje. Cargá su planilla en PDF o escribí la ficha a mano.", "hint"));
}

function addLine(text, cls) {
  const li = el("li", text, cls);
  $("log").append(li);
  li.scrollIntoView({ block: "end" });
  return li;
}

function setBusy(value) {
  busy = value;
  for (const id of ["send", "roll", "open-adventure", "leave"]) $(id).disabled = value;
}

async function play(text, visible = true) {
  if (busy) return;
  setBusy(true);
  const mine = visible ? addLine(text, "user") : null;
  const out = addLine("El narrador piensa…", "narrator waiting");
  (mine || out).scrollIntoView({ block: "start" });
  const slow = setTimeout(() => {
    out.textContent = "Los primeros modelos están ocupados; sigo probando con los demás…";
  }, 20000);
  let streamed = "";
  try {
    const res = await fetch("/api/v1/turns/stream", {
      method: "POST", headers: headers(), body: JSON.stringify({ session_id: session.session_id, text }),
    });
    if (!res.ok) throw new Error(explain((await res.json().catch(() => ({}))).error, res.status));
    const result = await readEvents(res, (chunk) => {
      clearTimeout(slow);
      streamed += chunk;
      out.classList.remove("waiting");
      out.textContent = streamed;
    });
    if (result.error) throw new Error(`El narrador no respondió, y el turno no se jugó. ${result.error}`);
    out.classList.remove("waiting");
    out.textContent = result.text;
    (mine || out).scrollIntoView({ block: "start" });
    hintRoll(result.suggested_roll);
  } catch (err) {
    out.remove();
    if (mine) { mine.remove(); $("action").value = text; }
    throw err;
  } finally {
    clearTimeout(slow);
    setBusy(false);
    $("action").focus();
  }
  await refresh();
}

async function readEvents(res, onChunk) {
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) throw new Error("Se cortó la conexión con el servidor.");
    buffer += decoder.decode(value, { stream: true });
    let cut;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      const event = /event: (\w+)/.exec(block);
      const data = /data: (.*)/s.exec(block);
      if (!event || !data) continue;
      const payload = JSON.parse(data[1]);
      if (event[1] === "chunk") onChunk(payload.text);
      if (event[1] === "done") return payload;
      if (event[1] === "error") throw new Error("El turno falló; el detalle está en el registro del servidor.");
    }
  }
}

on("turn-form", "submit", async () => {
  const text = $("action").value.trim();
  if (!text || busy) return;
  $("action").value = "";
  await play(text);
});
$("action").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); $("turn-form").requestSubmit(); }
});
on("open-adventure", "click", () => play(OPENING, false));

// ── Dados ────────────────────────────────────────────────────
function hintRoll(roll) {
  $("dice-hint").textContent = roll ? `El narrador pide ${roll[0]}D${roll[1]}.` : "";
  if (roll) { $("dice-count").value = roll[0]; $("dice-sides").value = String(roll[1]); }
}
on("dice-form", "submit", async () => {
  if (busy) return;
  // Sin texto, el servidor toma la acción anterior y lo que pidió el narrador.
  const action = $("action").value.trim();
  const { rolls, sides, result } = await api("/rolls/resolve", {
    session_id: session.session_id, action_text: action || "Resultado de mi tirada",
    count: Number($("dice-count").value), sides: Number($("dice-sides").value), system_slug: session.system,
  });
  addLine(`${rolls.length}D${sides}: ${rolls.join(", ")}${result ? ` — ${result.detalle}` : ""}`, "roll");
  hintRoll(null);
  $("action").value = "";
  await play(action || `Tiré ${rolls.length}D${sides} y saqué ${rolls.join(", ")}.`, Boolean(action));
});

// ── Paneles ──────────────────────────────────────────────────
const tabs = [...document.querySelectorAll("[role=tab]")];
function selectTab(tab) {
  for (const t of tabs) {
    const active = t === tab;
    t.setAttribute("aria-selected", String(active));
    t.tabIndex = active ? 0 : -1;
    $(t.getAttribute("aria-controls")).hidden = !active;
  }
}
tabs.forEach((tab, i) => {
  tab.addEventListener("click", () => selectTab(tab));
  tab.addEventListener("keydown", (ev) => {
    const step = { ArrowRight: 1, ArrowLeft: -1 }[ev.key];
    if (!step) return;
    const next = tabs[(i + step + tabs.length) % tabs.length];
    selectTab(next);
    next.focus();
  });
});

async function runJob(start, waiting) {
  const box = $("job");
  box.hidden = false;
  box.textContent = waiting;
  try {
    const { job_id: id } = await start();
    for (;;) {
      await new Promise((resolve) => setTimeout(resolve, 1000));
      const job = await api(`/jobs/${id}`);
      if (job.status === "error") throw new Error(job.error);
      box.textContent = job.status === "done" ? job.result : job.steps.at(-1) || waiting;
      if (job.status === "done") break;
    }
  } catch (err) { box.hidden = true; throw err; }
  await refresh();
}

function fileForm(input) {
  const form = new FormData();
  form.append("file", input.files[0]);
  input.value = "";
  return form;
}
on("sheet-file", "change", (ev) => {
  if (!ev.target.files.length) return;
  const form = fileForm(ev.target);
  return runJob(() => api(path("/sheet"), form), "Leyendo la planilla…");
});
on("sheet-form", "submit", async () => {
  let character;
  try { character = JSON.parse($("sheet-json").value || "{}"); } catch { throw new Error("El JSON de la ficha tiene un error de escritura."); }
  render(await api(path("/character"), character, "PUT"));
});
on("manual-file", "change", async (ev) => {
  if (!ev.target.files.length) return;
  const name = ev.target.files[0].name;
  $("job").hidden = false;
  $("job").textContent = `Leyendo ${name}…`;
  try {
    const { warning } = await api(path("/manuals"), fileForm(ev.target));
    $("job").textContent = warning || `${name} cargado.`;
  } catch (err) { $("job").hidden = true; throw err; }
  await refresh();
});
on("clear-manuals", "click", async () => { await api(path("/manuals"), null, "DELETE"); await refresh(); });
on("build-vault", "click", () => runJob(() => api(path("/vault"), {}), "Leyendo los manuales…"));
on("advance-world", "click", () => runJob(() => api(path("/world/advance"), {}), "Pasan los días…"));
on("export", "click", async () => {
  const res = await fetch(`/api/v1${path("/export")}`, { headers: headers() });
  if (!res.ok) throw new Error(explain(null, res.status));
  const link = el("a");
  link.href = URL.createObjectURL(await res.blob());
  link.download = /filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") || "")?.[1] || "sesion.md";
  link.click();
  URL.revokeObjectURL(link.href);
});

function showIdeas(ideas) {
  $("ideas").replaceChildren(...ideas.map((idea) => {
    const li = el("li");
    li.append(el("span", idea.titulo, "name"));
    if (idea.estado === "implemented") li.append(el("span", "En el mundo", "hint"));
    else for (const [kind, label] of [["npc", "Volver NPC"], ["locacion", "Volver lugar"]]) {
      li.append(button(label, async () => {
        const data = await api(path(`/ideas/${encodeURIComponent(idea.id)}/promote`), { kind });
        showIdeas(data.ideas);
      }, "secondary"));
    }
    return li;
  }));
}
async function loadIdeas() { showIdeas((await api(path("/ideas"))).ideas); }
on("idea-form", "submit", async () => {
  const data = await api(path("/ideas"), { title: $("idea-title").value, content: $("idea-content").value });
  $("idea-title").value = $("idea-content").value = "";
  showIdeas(data.ideas);
});

// ── Arranque ─────────────────────────────────────────────────
on("leave", "click", async () => {
  session = null;
  sessionStorage.removeItem("session");
  $("table").hidden = $("leave").hidden = true;
  $("home").hidden = false;
  $("job").hidden = true;
  $("session-status").textContent = "Sin partida abierta";
  await start();
});
async function start() { await loadHome(); showModels(await api("/models")); }
on("api-key", "change", start);
guard(async () => {
  const last = sessionStorage.getItem("session");
  if (last) {
    try { return await openSession(last); } catch { sessionStorage.removeItem("session"); }
  }
  await start();
})();

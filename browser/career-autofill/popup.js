const el = id => document.getElementById(id);
let tab, key, packet;

function show(data) {
  packet = data;
  el("job").textContent = data ? `${data.title} · ${data.target.host}` : "";
  el("first").value = data?.facts.firstName || "";
  el("last").value = data?.facts.lastName || "";
  for (const id of ["fill", "resume", "clear"]) el(id).disabled = !data;
}

async function ready() {
  [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  key = `career:${tab.id}`;
  show((await chrome.storage.session.get(key))[key]);
}
ready().catch(() => { el("result").textContent = "Could not read the active tab."; });

el("file").onchange = async () => {
  try {
    const file = el("file").files[0];
    if (!file || file.size > 4_000_000) throw Error();
    const p = JSON.parse(await file.text());
    if (p.format !== "mayavi-career-autofill-v1" || !p.target?.job || !p.facts || !Array.isArray(p.answers)) throw Error();
    await chrome.storage.session.set({[key]: p});
    show(p);
    el("result").textContent = "Loaded. Check the names before filling.";
  } catch {
    el("result").textContent = "Choose a valid Mayavi job autofill file.";
  }
};

el("clear").onclick = async () => {
  await chrome.storage.session.remove(key);
  el("file").value = "";
  el("result").textContent = "Autofill file cleared from this tab.";
  show(null);
};

async function run(mode) {
  const fill = el("fill"), resume = el("resume");
  fill.disabled = resume.disabled = true;
  try {
    const data = {...packet, facts: {...packet.facts, firstName: el("first").value.trim(), lastName: el("last").value.trim()}};
    await chrome.storage.session.set({[key]: data});
    const [{result}] = await chrome.scripting.executeScript({target: {tabId: tab.id},
      func: fillCareerForm, args: [data, mode]});
    el("result").textContent = result;
  } catch {
    el("result").textContent = "Could not access this page. Open the employer’s application in this tab.";
  } finally {
    fill.disabled = resume.disabled = !packet;
  }
}
el("fill").onclick = () => run("fields");
el("resume").onclick = () => run("resume");

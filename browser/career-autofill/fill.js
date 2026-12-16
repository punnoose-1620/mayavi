// Executed in Chromium's isolated extension world, in the active top-level tab.
async function fillCareerForm(packet, mode) {
  const {target, facts} = packet;
  const path = location.pathname.replace(/\/+$/, "");
  const sameJob = (() => {
    if (location.protocol !== "https:" || location.hostname !== target.host || location.port) return false;
    if (target.method === "teamtailor" && location.hostname.endsWith(".teamtailor.com")) {
      return /^\/jobs\/(\d+)(?:-[^/]+)?\/applications\/new$/.exec(path)?.[1] === target.job;
    }
    if (target.method !== "workday" ||
        !/^(?:[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com|wd\d+\.myworkdaysite\.com)$/.test(location.hostname)) return false;
    const match = /^\/(?:[a-z]{2}(?:-[a-zA-Z]{2})?\/)?((?:recruiting\/[^/]+\/)?[^/]+)\/(?:job|details)\/(.+)\/apply(?:\/applyManually)?$/.exec(path);
    return !!match && match[1] === target.site && match[2].split("/").at(-1) === target.job;
  })();
  if (!sameJob) return "Open the application form for this exact posting. If prompted, sign in and choose Apply Manually first.";

  const visible = e => !e.closest('[hidden], [aria-hidden="true"]') && !!e.getClientRects().length;
  if ([...document.querySelectorAll('input[type="password"]')].some(visible)) {
    return "Sign in to Workday yourself. Mayavi never fills passwords.";
  }
  const teamtailor = target.method === "teamtailor";
  const root = teamtailor ? document.querySelector("form#job-application-form") : document;
  if (!root) return "No supported application form was found on this page.";

  if (mode === "resume") {
    if (typeof packet.resume !== "string" || packet.resume.length > 2_800_000) return "No usable résumé in the autofill file.";
    const input = root.querySelector(teamtailor
      ? '#upload_resume_field input[type="file"]'
      : 'input[type="file"][data-automation-id="file-upload-input-ref"], [data-automation-id="file-upload-drop-zone"] input[type="file"]');
    const drop = teamtailor && root.querySelector(
      '#upload_resume_field[data-controller~="forms--inputs--upload"] [data-forms--inputs--upload-target~="trigger"]');
    if ((!input || input.disabled) && !drop) return "No supported résumé uploader on this step. Attach the résumé from Career Search manually.";
    if (input?.files.length || (teamtailor && root.querySelector('input[name="candidate[resume_remote_url]"]:enabled')?.value)) {
      return "A résumé is already present. Remove it on the site to replace it.";
    }
    const bytes = Uint8Array.from(atob(packet.resume), c => c.charCodeAt(0));
    if (new TextDecoder().decode(bytes.slice(0, 5)) !== "%PDF-") return "The exported résumé is not a PDF.";
    const files = new DataTransfer();
    files.items.add(new File([bytes], "resume.pdf", {type: "application/pdf"}));
    if (input && !input.disabled) {
      input.files = files.files;
      input.dispatchEvent(new Event("input", {bubbles: true}));
      input.dispatchEvent(new Event("change", {bubbles: true}));
    } else {
      drop.dispatchEvent(new DragEvent("drop", {bubbles: true, cancelable: true, dataTransfer: files}));
    }
    return "Résumé passed to the uploader. Confirm the site shows it as attached before continuing.";
  }

  const selectors = teamtailor ? {
    'input[name="candidate[first_name]"]': facts.firstName,
    'input[name="candidate[last_name]"]': facts.lastName,
    'input[name="candidate[email]"]': facts.email,
    'input[name="candidate[phone]"]': facts.phone,
    'textarea[name="candidate[job_applications_attributes][0][cover_letter]"]': packet.letter
  } : {
    'input[data-automation-id="legalNameSection_firstName"], input[data-fkit-id="name--legalName--firstName"]': facts.firstName,
    'input[data-automation-id="legalNameSection_lastName"], input[data-fkit-id="name--legalName--lastName"]': facts.lastName,
    'input[data-automation-id="email"][type="email"], input[data-automation-id="email"][type="text"]': facts.email,
    'input[data-automation-id="phone-number"][type="tel"]': facts.phone,
  };
  const normalize = s => s.replace(/\s+/g, " ").trim().replace(/[\s*✱]*(?:\bRequired)?[\s*✱]*$/i, "").toLowerCase();
  const label = e => normalize([...e.labels || []].map(l => l.innerText).join(" ") || e.getAttribute("aria-label") || "");
  const writable = e => visible(e) && !e.disabled && !e.readOnly &&
    (e instanceof HTMLTextAreaElement || ["text", "email", "tel", "url", "number", "search"].includes(e.type));
  const immediate = new Map(), existing = new Set();
  for (const [selector, value] of Object.entries(selectors)) {
    const fields = [...root.querySelectorAll(selector)].filter(writable);
    if (fields.length !== 1) continue;
    existing.add(fields[0]);
    if (typeof value === "string" && value.trim()) immediate.set(fields[0], value.trim());
  }
  // Only saved answers for this posting are in the packet. Match the complete
  // visible label unambiguously; do not infer consent, eligibility or choices.
  const custom = [...root.querySelectorAll(teamtailor
    ? 'input[name^="candidate[answers_attributes]"], textarea[name^="candidate[answers_attributes]"]'
    : '[data-automation-id^="formField-question"] input, [data-automation-id^="formField-question"] textarea')]
    .filter(e => writable(e) && !existing.has(e));
  for (const answer of packet.answers) {
    if (typeof answer.label !== "string" || !answer.label.trim() || typeof answer.value !== "string" || !answer.value.trim()) continue;
    const fields = custom.filter(e => label(e) === normalize(answer.label));
    if (fields.length === 1 && !immediate.has(fields[0])) immediate.set(fields[0], answer.value.trim());
  }
  let filled = 0, unchanged = 0, failed = 0;
  for (const [e, value] of immediate) {
    if (!e.isConnected || !writable(e)) { failed++; continue; }
    if (e.value.trim()) { unchanged++; continue; }
    const proto = e instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value").set.call(e, value);
    e.dispatchEvent(new Event("input", {bubbles: true}));
    e.dispatchEvent(new Event("change", {bubbles: true}));
    await new Promise(resolve => setTimeout(resolve, 0));
    if (e.isConnected && e.value === value) filled++; else failed++;
  }
  return `Filled ${filled} field(s).${unchanged ? ` Left ${unchanged} existing value(s) unchanged.` : ""}` +
    `${failed ? ` The site did not retain ${failed} value(s).` : ""} Review the page and finish any remaining fields.`;
}

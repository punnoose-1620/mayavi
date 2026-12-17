"""Inspect and fill employer forms in Chromium using verified applicant values."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit


class NeedsAnswers(Exception):
    def __init__(self, questions, inventory=None):
        self.questions = questions
        self.inventory = inventory


class OutcomeUnknown(Exception):
    pass


class TemporaryUnavailable(Exception):
    def __init__(self, retry_after=0):
        self.retry_after = retry_after


class ManualRequired(ValueError):
    pass


class BotRejected(ManualRequired):
    def __init__(self, retry_after=0):
        super().__init__("The site blocked Chromium or requested human verification.")
        self.retry_after = retry_after


def retry_after(raw):
    try:
        if raw.isdecimal():
            return min(int(raw), 86400 * 365)
        stamp = parsedate_to_datetime(raw)
        return max(0, int((stamp - datetime.now(timezone.utc)).total_seconds()) + 1)
    except (AttributeError, OverflowError, TypeError, ValueError):
        return 0


def check_availability(browser, page, status):
    challenge = r"\b(?:verify (?:that )?you are human|checking your browser|bot (?:detected|protection)|captcha)\b"
    text = page.locator("body").inner_text()[:4000] if status in {403, 429, 503} else ""
    frames = page.locator('iframe[src*="captcha" i]:not([title*="badge" i])').all()
    if any(frame.is_visible() for frame in frames) or re.search(challenge, page.title() + "\n" + text, re.I):
        raise BotRejected(retry_after(getattr(browser, "navigation_retry_after", "")))
    if status == 401 or page.locator('input[type="password"]:visible').count():
        raise ManualRequired("The site requires sign-in. Open the posting to continue in your browser.")
    if status == 403:
        raise ManualRequired("The site denied access to the application. Try again later on the posting.")
    if status in {429, 503}:
        raise TemporaryUnavailable(retry_after(getattr(browser, "navigation_retry_after", "")))


def question_key(label: str, *, scope: str = "", descriptive: bool = True) -> str:
    spaced = " ".join(unicodedata.normalize("NFKC", label).casefold().split()).strip(" .?*")
    # Only curated aliases share answers. The subject and the kind of answer
    # (description vs. duration, eligibility, compensation, etc.) must match.
    skill = re.fullmatch(r"(?:describe your experience (?:with|in)|how have you used|"
                         r"how well do you work with|experience (?:with|in)) ([\w+#. -]+)", spaced)
    if descriptive and skill and len(skill[1].split()) <= 3 and not re.search(r"\b(?:here|this|our|company|role|job)\b", skill[1]):
        spaced = "experience-description:" + skill[1]
    elif scope:
        # Exact wording alone can't establish equivalent meaning across jobs:
        # e.g. "Are you authorized to work here?" in different countries.
        spaced = scope + "\0" + spaced
    return hashlib.sha256(spaced.encode()).hexdigest()[:32]


def answered(question, answers) -> bool:
    value = (answers.get(question["key"]) or {}).get("answer")
    if question.get("multiple"):
        return bool(isinstance(value, list) and value and all(isinstance(x, str) and x in question["options"] for x in value)
                    and len(set(value)) == len(value))
    return bool(isinstance(value, str) and value.strip() and
                ("options" not in question or value in question["options"]))


def application_url(url: str) -> str:
    u = urlsplit(url)
    if u.hostname not in {"jobs.lever.co", "jobs.eu.lever.co"} or not re.fullmatch(
        r"/[\w.-]+/[a-fA-F0-9-]{36}(?:/apply)?", u.path
    ):
        return ""
    return f"https://{u.hostname}{u.path.removesuffix('/apply')}/apply"


def browser_url(url: str) -> str:
    from career_sources import public_url

    url = public_url(url, canonical=False)
    host = urlsplit(url).hostname or ""
    if not url or host == "linkedin.com" or host.endswith(".linkedin.com"):
        return ""
    return application_url(url) or url


_SUBMIT = re.compile(
    r"^(?:submit(?: (?:your |my )?application)?|send (?:your |my )?application|apply(?: now)?|"
    r"skicka (?:din )?ansökan|ansök(?: nu)?|send søknad|søke?|lähetä hakemus|hae nyt|"
    r"bewerbung (?:absenden|einreichen)|jetzt bewerben|envoyer (?:ma |la )?candidature|postuler)$", re.I
)
_OPEN = re.compile(
    r"^(?:apply(?: now| here| for (?:this )?(?:job|position|role))?|apply manually|"
    r"ansök(?: nu| här)?|søk(?: nå| her)?|hae nyt|jetzt bewerben|postuler)$", re.I
)
_SUCCESS = re.compile(
    r"\b(?:application (?:was |has been )?(?:successfully )?(?:submitted|received)|thank you for applying|"
    r"tack för din ansökan|vi har mottagit din ansökan|takk for din søknad|kiitos hakemuksestasi|"
    r"vielen dank für ihre bewerbung|merci pour votre candidature)\b", re.I
)
_SUBMIT_SELECTOR = 'button:is([type="submit"], :not([type])), input[type="submit"]'


def _labelled(locators, pattern):
    labels = locators.evaluate_all("""els => els.map(e => e.getClientRects().length &&
        (e.getAttribute('aria-label') || (e.tagName === 'INPUT' ? e.value : e.innerText)))""")
    return [locators.nth(i) for i, label in enumerate(labels)
            if label and pattern.fullmatch(" ".join(label.split())) and locators.nth(i).is_visible()]


def application_controls(page):
    return _labelled(page.locator('button[type="button"], a[href^="#"][role="button"]'), _OPEN)


def has_application_entry(page):
    try:
        return _form(page) is not None or len(application_controls(page)) == 1
    except ManualRequired:
        return False


_FIELDS = """els => els.filter(e => !e.matches(':disabled') && e.type !== 'hidden' && (e.type === 'file' || e.getClientRects().length))
  .map(e => ({
    name: e.name, tag: e.tagName.toLowerCase(), type: e.type,
    autocomplete: e.getAttribute('autocomplete') || '',
    readonly: e.readOnly || false,
    required: e.required || e.getAttribute('aria-required') === 'true',
    multiple: e.multiple, value: e.value, checked: e.checked,
    group: e.closest('.application-field')?.parentElement.querySelector(':scope > .application-label')?.innerText.trim()
           || (e.type === 'radio' ? e.closest('fieldset')?.querySelector(':scope > legend')?.innerText.trim() : ''),
    options: e.tagName === 'SELECT' ? [...e.options].filter(o => o.value && !o.matches(':disabled'))
             .map(o => [o.text.trim(), o.value]) : [],
    label: [...(e.labels || [])].map(l => l.innerText).join(' ').trim()
           || e.getAttribute('aria-label')
           || (e.getAttribute('aria-labelledby') || '').split(/\\s+/).map(id => document.getElementById(id)?.innerText || '').join(' ').trim()
           || e.placeholder || e.name
  }))"""


def _form(page, *, lever=False):
    if lever:
        form = page.locator("form").filter(has=page.locator('input[name="email"]'))
        return form if form.count() == 1 else None
    candidates = []
    for form in page.locator("form:visible").all():
        fields = form.locator("input").evaluate_all(_FIELDS)
        if not any(f["name"] and _fact_key(f) == "email" for f in fields):
            continue
        buttons = _labelled(form.locator(_SUBMIT_SELECTOR), _SUBMIT)
        # A plain “Submit” on a newsletter or contact form is not an application.
        if len(buttons) == 1 and (not _labelled(form.locator(_SUBMIT_SELECTOR), re.compile("submit", re.I))
                                  or any(_asset_key(f) == "resume" for f in fields if f["type"] == "file")):
            candidates.append(form)
    if len(candidates) > 1:
        raise ManualRequired("Multiple application forms were found. Choose the correct form on the employer’s site.")
    return next(iter(candidates), None)


def _open_form(browser, page, status, target, *, lever):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    check_availability(browser, page, status)
    if status != 200:
        raise ManualRequired("The employer’s application page is unavailable.")
    form = _form(page, lever=lever)
    if form is None and not lever:
        controls = application_controls(page)
        if not controls:
            controls = [
                link for link in _labelled(page.locator("a[href]:not([target]):not([download])"), _OPEN)
                if (url := link.evaluate("e => e.href")) != page.url and browser_url(url)
                and urlsplit(url).netloc == urlsplit(target).netloc
            ]
        if len(controls) == 1:
            try:
                controls[0].click(timeout=5000)
                page.locator('form:visible input:not([type="hidden"]):visible').first.wait_for(timeout=5000)
            except BrowserTimeout:
                raise ManualRequired("The employer didn’t open a verifiable application form.") from None
            check_availability(browser, page, status)
            form = _form(page)
    if form is None:
        raise ManualRequired("Mayavi couldn’t verify an application form. Open the employer’s site to continue.")
    if urlsplit(page.url).hostname != urlsplit(target).hostname:
        raise ManualRequired("The application moved to another site. Open the employer’s site to continue.")
    return form


def contact_values(profile, docs):
    contact = profile.get("contact") or {}
    links = contact.get("links") or []
    linkedin = next((str(x.get("url") or "") for x in links if isinstance(x, dict)
                     and re.search(r"(^|[/.])linkedin\.com/in/", str(x.get("url") or ""), re.I)), "")
    if linkedin and not linkedin.startswith("https://"):
        linkedin = "https://" + linkedin
    return {
        "name": contact.get("name"), "email": contact.get("email"), "phone": contact.get("phone"),
        "location": contact.get("location"), "urls[LinkedIn]": linkedin,
        "org": next((row.get("company") for row in profile.get("experience", [])
                     if str(row.get("end") or "").casefold() in {"present", "current", "now"}
                     and row.get("company")), None),
        "comments": docs.get("letterText"),
    }


def _words(text):
    return " ".join(re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", text).casefold()).split())


_FACT_LABELS = {
    "name": {"full name", "your name", "name", "fullständigt namn", "ditt namn", "namn", "vollständiger name", "nom complet"},
    "firstName": {"first name", "given name", "förnamn", "fornavn", "etunimi", "vorname", "prénom"},
    "lastName": {"last name", "surname", "family name", "efternamn", "etternavn", "sukunimi", "nachname", "nom de famille"},
    "email": {"email", "e mail", "email address", "your email", "e post", "e postadress", "sähköposti", "adresse e mail", "e mail adresse"},
    "phone": {"phone", "phone number", "mobile", "mobile number", "telephone", "telefon", "telefonnummer", "puhelinnumero", "téléphone"},
    "urls[LinkedIn]": {"linkedin", "linkedin url", "linkedin profile", "linkedin profile url"},
}
_AUTOCOMPLETE = {
    "name": "name", "given-name": "firstName", "family-name": "lastName",
    "email": "email", "tel": "phone",
}


def _fact_key(field):
    if field["type"] not in {"text", "email", "tel", "url"} or field["tag"] != "input":
        return ""
    # Prefer the visible question to opaque DOM names; never infer a reference's
    # contact information from a candidate contact field with a similar name.
    label = _words(field["label"])
    fact = next((key for key, labels in _FACT_LABELS.items() if label in labels), "")
    if fact:
        return fact
    if label and label != _words(field["name"]):
        return ""
    auto = field["autocomplete"].lower().split()
    if auto and auto[-1] in _AUTOCOMPLETE:
        return _AUTOCOMPLETE[auto[-1]]
    name = field["name"].casefold()
    for key, aliases in {
        "firstName": ("firstname", "first_name", "given_name"), "lastName": ("lastname", "last_name", "surname"),
        "email": ("email_address", "emailaddress"), "phone": ("phone_number", "phonenumber"),
    }.items():
        if any(name == alias or name.endswith("[" + alias + "]") for alias in aliases):
            return key
    if field["type"] == "email" and name.endswith("[email]"):
        return "email"
    return ""


def _asset_key(field):
    label = _words(field["label"])
    if label in {"cv", "resume", "résumé", "upload cv", "upload resume", "upload résumé", "attach cv", "attach resume", "attach résumé",
                 "ladda upp cv", "bifoga cv", "lebenslauf", "curriculum vitae"}:
        return "resume"
    if label in {"cover letter", "upload cover letter", "attach cover letter", "personligt brev", "anschreiben", "lettre de motivation"}:
        return "coverLetter"
    if label == _words(field["name"]):
        name = field["name"].casefold()
        if name in {"resume", "cv"} or name.endswith(("[resume]", "[cv]")):
            return "resume"
        if name in {"coverletter", "cover_letter"} or name.endswith("[cover_letter]"):
            return "coverLetter"
    return ""


def _plan(form, profile, answers, docs, target, *, lever=False):
    facts = contact_values(profile, docs)
    parts = str(facts.get("name") or "").split()
    if len(parts) == 2:
        facts.update(firstName=parts[0], lastName=parts[1])
    assets = {"resume": ("resume.pdf", docs.get("resume")),
              "coverLetter": ("cover-letter.pdf", docs.get("coverLetter"))}
    fields = form.locator("input, textarea, select").evaluate_all(_FIELDS)
    if not fields or not any(f["name"] and (f["name"] == "email" if lever else _fact_key(f) == "email") for f in fields):
        raise ValueError("Application fields could not be verified.")
    if lever and not any(f["name"] == "resume" and f["type"] == "file" for f in fields):
        raise ValueError("The application’s résumé attachment could not be verified.")
    missing, inventory, planned = {}, {}, []
    groups = {}
    for field in fields:
        groups.setdefault(field["name"], []).append(field)
    seen_groups = set()
    for field in fields:
        name, kind = field["name"], field["type"]
        if kind in {"submit", "button", "reset"}:
            continue
        group = groups[name]
        grouped = kind == "radio" or (kind == "checkbox" and len(group) > 1)
        if grouped:
            if name in seen_groups:
                continue
            seen_groups.add(name)
            if (not name or any(x["type"] != kind or x.get("group") != field.get("group") for x in group)
                    or not field.get("group")):
                if any(x["required"] or x.get("checked") for x in group):
                    raise ValueError("This required form control isn’t supported. Apply on the posting.")
                continue
            field = {**field, "required": any(x["required"] for x in group), "checked": any(x["checked"] for x in group),
                     "options": [[x["label"], x["value"]] for x in group], "multiple": kind == "checkbox"}
        elif not name or len(group) != 1 or (field["multiple"] and field["tag"] != "select"):
            if field["required"] or field.get("checked"):
                raise ValueError("This required form control isn’t supported. Apply on the posting.")
            if field["value"] and kind != "checkbox":
                raise ValueError("An unexpected prefilled form control needs manual review.")
            continue
        if kind == "file":
            asset = assets.get(name if lever else _asset_key(field))
            if asset and asset[1]:
                planned.append((field, asset))
            elif field["required"]:
                raise ValueError("This application requires an attachment Mayavi cannot verify.")
            continue
        label = (field.get("group") or field["label"]).strip(" *✱\r\n")
        if not label and field["required"]:
            raise ValueError("An unlabeled required form field needs manual review.")
        choice_control = kind in {"radio", "checkbox"} or field["tag"] == "select"
        key = question_key(label, scope=target + "\0" + name, descriptive=not choice_control)
        factual_value = facts.get(name if lever else _fact_key(field))
        value = factual_value or (answers.get(key) or {}).get("answer")
        required = bool(field["required"] or (field["value"] and kind not in {"checkbox", "radio"}) or field.get("checked"))
        question = {"key": key, "label": label[:500], "required": required}
        if choice_control:
            choices = field["options"] if kind != "checkbox" or grouped else [["yes", "yes"], ["no", "no"]]
            labels = [x[0] for x in choices]
            if (not labels or len(set(labels)) != len(labels) or len({x[1] for x in choices}) != len(choices)
                    or any(not item or len(item) > 500 for item in labels)):
                raise ValueError("The application options can’t be identified reliably. Apply on the posting.")
            question["options"] = labels
            if field["multiple"]:
                question["multiple"] = True
        if not factual_value:
            inventory[key] = question
        if choice_control and value and not answered(question, {key: {"answer": value}}):
            missing[key] = {**question, "required": True}
            continue
        # A non-required field may be left blank, but never silently submit a
        # preset answer or explicit consent that wasn't supplied by the user.
        if not value and required:
            missing[key] = question
        elif value:
            if field["readonly"] and field["value"] != value:
                raise ValueError("A read-only application field needs manual review.")
            planned.append(({**field, "label": label, "answerKey": "" if factual_value else key},
                            value if field["multiple"] else str(value)))
    inventory.update(missing)
    return planned, list(missing.values()), list(inventory.values())


def inspect(browser, url, profile, answers, docs):
    target = browser_url(url)
    if not target:
        return []
    lever = bool(application_url(target))
    context, page, status = browser.open(target, application=True)
    try:
        form = _open_form(browser, page, status, target, lever=lever)
        _destination(form, target, lever=lever)
        return _plan(form, profile, answers, docs, target, lever=lever)[2]
    finally:
        context.close()


def _destination(form, target, *, lever):
    endpoint, method, frame = form.evaluate("e => [e.action, e.method, e.target]")
    if (method != "post" or frame not in {"", "_self"} or browser_url(endpoint) == ""
            or urlsplit(endpoint).netloc != urlsplit(target).netloc
            or urlsplit(endpoint).fragment or (lever and endpoint != target)):
        raise ManualRequired("The form does not submit to a verified destination on the employer’s site.")
    return endpoint


def submit(browser, job, *, before_submit, review=None):
    target = browser_url(job["url"])
    if not target:
        raise ManualRequired("Mayavi couldn’t identify a public application page. Use Open posting.")
    lever = bool(application_url(target))
    context, page, status = browser.open(target, application=True)
    attempted = False
    try:
        browser.confirmation_url = ""
        browser.submission_accepted = False
        form = _open_form(browser, page, status, target, lever=lever)
        if lever and urlsplit(getattr(browser, "navigation_url", page.url)).path != urlsplit(target).path:
            raise ManualRequired("The application page changed. Open the employer’s site to continue.")
        endpoint = _destination(form, target, lever=lever)
        if not lever and _SUCCESS.search(page.locator("body").inner_text()):
            raise ManualRequired("The page already displays an application confirmation. Verify it on the employer’s site.")
        snapshot = job["applySnapshot"]
        known = {q["key"]: q for q in job.get("applicationQuestions", [])}

        def verify_questions(missing, inventory):
            # A newly revealed question (even optional) belongs in the review
            # before submission. Keep questions from earlier conditional branches.
            changed = [q for q in inventory if any(
                q.get(k) != known.get(q["key"], {}).get(k) for k in ("label", "options", "multiple")
            )]
            if missing or ("applicationQuestions" in job and changed):
                raise NeedsAnswers(missing, list({**known, **{q["key"]: q for q in changed + missing}}.values()))

        planned, missing, inventory = _plan(form, snapshot["profile"], snapshot["answers"], job, target, lever=lever)
        verify_questions(missing, inventory)
        checks = []

        def fill(entries):
            for field, value in entries:
                loc = form.locator(f'[name={_css_string(field["name"])}]')
                if field["type"] == "file":
                    filename, blob = value
                    loc.set_input_files({"name": filename, "mimeType": "application/pdf", "buffer": bytes(blob)})
                    checks.append((loc, "file", [filename, len(blob)]))
                elif field["type"] == "checkbox" and field["multiple"]:
                    for label, choice in field["options"]:
                        option = form.locator(f'[name={_css_string(field["name"])}][value={_css_string(choice)}]')
                        checked = label in value
                        option.set_checked(checked)
                        checks.append((option, "check", checked))
                elif field["type"] == "checkbox":
                    if value.casefold() not in {"yes", "no"}:
                        raise ValueError("A checkbox answer needs an explicit yes or no.")
                    checked = value.casefold() == "yes"
                    loc.set_checked(checked)
                    checks.append((loc, "check", checked))
                elif field["type"] == "radio" or field["tag"] == "select":
                    options = dict(field["options"])
                    if field["type"] == "radio":
                        choice = options[value]
                        loc = form.locator(f'[name={_css_string(field["name"])}][value={_css_string(choice)}]')
                        loc.set_checked(True)
                        checks.append((loc, "check", True))
                    elif field["multiple"]:
                        choices = [options[label] for label in value]
                        loc.select_option(value=choices)
                        checks.append((loc, "multi-select", sorted(choices)))
                    else:
                        choice = options[value]
                        loc.select_option(value=choice)
                        checks.append((loc, "value", choice))
                else:
                    if not field["readonly"] and (lever or loc.input_value() != value):
                        if lever or field["type"] not in {"text", "email", "tel", "url", "textarea", "search"}:
                            loc.fill(value)
                        else:
                            loc.fill("")
                            if "\n" in value or "\r" in value:
                                page.keyboard.insert_text(value)
                            else:
                                loc.press_sequentially(value)
                    checks.append((loc, "value", value))

        def project(entries):
            return {f["name"]: (f["label"], f["type"], f["multiple"], f["options"], value) for f, value in entries}

        pending = planned
        for _ in range(3):
            fill(pending)
            latest, missing, inventory = _plan(form, snapshot["profile"], snapshot["answers"], job, target, lever=lever)
            verify_questions(missing, inventory)
            previous, current = project(planned), project(latest)
            if previous == current:
                break
            pending = [(f, value) for f, value in latest if f["name"] not in previous]
            if (not pending or any(current.get(name) != prior for name, prior in previous.items())
                    or any(f["answerKey"] not in known for f, _ in pending)):
                raise ValueError("The form changed while filling it; open the posting to review.")
            planned = latest
        else:
            raise ManualRequired("The employer’s form keeps changing. Continue on the application site.")
        buttons = form.locator(_SUBMIT_SELECTOR)
        candidates = ([buttons] if buttons.count() == 1 else []) if lever else _labelled(buttons, _SUBMIT)
        if len(candidates) != 1:
            raise ManualRequired("The site’s submit button could not be verified.")
        button = candidates[0]

        def verify():
            for loc, kind, expected in checks:
                if kind == "file":
                    actual = loc.evaluate("e => e.files.length === 1 ? [e.files[0].name, e.files[0].size] : null")
                elif kind == "check":
                    actual = loc.is_checked()
                elif kind == "multi-select":
                    actual = loc.evaluate("e => [...e.selectedOptions].map(o => o.value).sort()")
                else:
                    actual = loc.input_value()
                if actual != expected:
                    raise ValueError("A form value could not be verified after filling.")
            if not form.evaluate("e => e.checkValidity()"):
                raise ValueError("The site rejected one or more required fields.")
            if button.count() != 1 or not button.is_visible() or not button.is_enabled():
                raise ValueError("The site’s submit button could not be verified.")
            if any(button.get_attribute(attr) is not None for attr in ("formaction", "formmethod", "formtarget")):
                raise ValueError("This submit button overrides the application form.")
            if _destination(form, target, lever=lever) != endpoint:
                raise ValueError("The application form posts to an unexpected destination.")

        verify()
        if review is not None:
            review([{"label": field["label"], "value": value, "answerKey": field["answerKey"]}
                    for field, value in planned if field["type"] != "file"])
            # The page can change while the local model checks the evidence.
            latest, missing, inventory = _plan(form, snapshot["profile"], snapshot["answers"], job, target, lever=lever)
            verify_questions(missing, inventory)
            if project(latest) != project(planned):
                raise ValueError("The form changed during application review.")
            if not button.is_visible():
                raise ValueError("The form changed during application review.")
            verify()
        check_availability(browser, page, status)
        if not lever and _SUCCESS.search(page.locator("body").inner_text()):
            raise ManualRequired("The page already displays an application confirmation. Verify it on the employer’s site.")
        before_submit()
        attempted = True
        browser.allowed_submission = endpoint
        button.click(timeout=10000)
        if not lever:
            page.get_by_text(_SUCCESS).first.wait_for(state="visible", timeout=8000)
            if not browser.submission_accepted or not _SUCCESS.search(page.locator("body").inner_text()):
                raise OutcomeUnknown("The employer did not confirm submission.")
            return "Employer application confirmation"
        thanks = re.compile(re.escape(target.removesuffix("/apply")) + r"/(?:thanks|thank-you)/?(?:\?.*)?$")
        if not thanks.fullmatch(browser.confirmation_url or page.url) or not re.search(
            r"\b(?:application submitted|thank you for applying|application (?:was )?received)\b",
            page.locator("body").inner_text(), re.I,
        ):
            raise OutcomeUnknown("The site did not confirm submission.")
        return "Lever confirmation page"
    except Exception as exc:
        if attempted:
            raise OutcomeUnknown("Submission could not be confirmed. Verify on the posting before retrying.") from exc
        if not lever and isinstance(exc, ValueError) and not isinstance(exc, ManualRequired):
            raise ManualRequired(str(exc)) from exc
        raise
    finally:
        browser.allowed_submission = None
        context.close()


def _css_string(text):
    return '"' + "".join(ch if ch.isalnum() or ch in "[]_-." else f"\\{ord(ch):x} " for ch in text) + '"'

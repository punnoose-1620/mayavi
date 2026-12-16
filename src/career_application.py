"""Supported hosted application flow; form values never come from model output."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit


class NeedsAnswers(Exception):
    def __init__(self, questions):
        self.questions = questions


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
    if status == 401 or page.locator('input[type="password"]').count():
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


_FIELDS = """els => els.filter(e => !e.matches(':disabled') && e.type !== 'hidden' && (e.type === 'file' || e.getClientRects().length))
  .map(e => ({
    name: e.name, tag: e.tagName.toLowerCase(), type: e.type,
    required: e.required || e.getAttribute('aria-required') === 'true',
    multiple: e.multiple, value: e.value, checked: e.checked,
    group: e.closest('.application-field')?.parentElement.querySelector(':scope > .application-label')?.innerText.trim()
           || (e.type === 'radio' ? e.closest('fieldset')?.querySelector(':scope > legend')?.innerText.trim() : ''),
    options: e.tagName === 'SELECT' ? [...e.options].filter(o => o.value && !o.matches(':disabled'))
             .map(o => [o.text.trim(), o.value]) : [],
    label: [...(e.labels || [])].map(l => l.innerText).join(' ').trim()
           || e.getAttribute('aria-label') || e.placeholder || e.name
  }))"""


def _form(page):
    form = page.locator("form").filter(has=page.locator('input[name="email"]'))
    if form.count() != 1:
        raise ValueError("Application form unavailable; open the posting to continue manually.")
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


def _plan(form, profile, answers, docs, target):
    facts = contact_values(profile, docs)
    assets = {"resume": ("resume.pdf", docs.get("resume")),
              "coverLetter": ("cover-letter.pdf", docs.get("coverLetter"))}
    fields = form.locator("input, textarea, select").evaluate_all(_FIELDS)
    if not fields or not any(f["name"] == "email" for f in fields):
        raise ValueError("Application fields could not be verified.")
    if not any(f["name"] == "resume" and f["type"] == "file" for f in fields):
        raise ValueError("The application’s résumé attachment could not be verified.")
    missing, planned = {}, []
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
        elif not name or len(group) != 1 or field["multiple"]:
            if field["required"] or field.get("checked"):
                raise ValueError("This required form control isn’t supported. Apply on the posting.")
            if field["value"] and kind != "checkbox":
                raise ValueError("An unexpected prefilled form control needs manual review.")
            continue
        if kind == "file":
            asset = assets.get(name)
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
        factual_value = facts.get(name)
        value = factual_value or (answers.get(key) or {}).get("answer")
        question = {"key": key, "label": label[:500]}
        if choice_control:
            choices = field["options"] if kind != "checkbox" or grouped else [["yes", "yes"], ["no", "no"]]
            labels = [x[0] for x in choices]
            if (not labels or len(set(labels)) != len(labels) or len({x[1] for x in choices}) != len(choices)
                    or any(not item or len(item) > 500 for item in labels)):
                raise ValueError("The application options can’t be identified reliably. Apply on the posting.")
            question["options"] = labels
            if field["multiple"]:
                question["multiple"] = True
            if value and not answered(question, {key: {"answer": value}}):
                missing[key] = question
                continue
        # A non-required field may be left blank, but never silently submit a
        # preset answer or explicit consent that wasn't supplied by the user.
        if not value and (field["required"] or (field["value"] and kind not in {"checkbox", "radio"}) or field.get("checked")):
            missing[key] = question
        elif value:
            planned.append(({**field, "label": label, "answerKey": "" if factual_value else key},
                            value if field["multiple"] else str(value)))
    return planned, list(missing.values())


def inspect(browser, url, profile, answers, docs):
    target = application_url(url)
    if not target:
        return []
    context, page, status = browser.open(target, application=True)
    try:
        check_availability(browser, page, status)
        if status != 200:
            raise ValueError("Application form is unavailable")
        return _plan(_form(page), profile, answers, docs, target)[1]
    finally:
        context.close()


def submit(browser, job, *, before_submit, review=None):
    target = application_url(job["url"])
    if not target:
        raise ValueError("Automatic submission isn’t supported for this site. Use Open posting.")
    context, page, status = browser.open(target, application=True)
    attempted = False
    try:
        browser.confirmation_url = ""
        check_availability(browser, page, status)
        if status != 200 or urlsplit(page.url).path != urlsplit(target).path:
            raise ValueError("Application page changed or is unavailable.")
        form = _form(page)
        snapshot = job["applySnapshot"]
        planned, missing = _plan(form, snapshot["profile"], snapshot["answers"], job, target)
        if missing:
            raise NeedsAnswers(missing)
        checks = []
        for field, value in planned:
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
                choice = dict(field["options"])[value]
                if field["type"] == "radio":
                    loc = form.locator(f'[name={_css_string(field["name"])}][value={_css_string(choice)}]')
                    loc.set_checked(True)
                    checks.append((loc, "check", True))
                else:
                    loc.select_option(value=choice)
                    checks.append((loc, "value", choice))
            else:
                loc.fill(value)
                checks.append((loc, "value", value))
        # Re-read dynamic form before submitting; don't auto-answer newly revealed fields.
        latest, missing = _plan(form, snapshot["profile"], snapshot["answers"], job, target)
        if missing:
            raise NeedsAnswers(missing)
        def project(entries):
            return [(f["name"], f["label"], f["type"], f["multiple"], f["options"], value) for f, value in entries]

        if project(latest) != project(planned):
            raise ValueError("The form changed while filling it; open the posting to review.")
        button = form.locator('button[type="submit"], input[type="submit"]')

        def verify():
            for loc, kind, expected in checks:
                if kind == "file":
                    actual = loc.evaluate("e => e.files.length === 1 ? [e.files[0].name, e.files[0].size] : null")
                elif kind == "check":
                    actual = loc.is_checked()
                else:
                    actual = loc.input_value()
                if actual != expected:
                    raise ValueError("A form value could not be verified after filling.")
            if not form.evaluate("e => e.checkValidity()"):
                raise ValueError("The site rejected one or more required fields.")
            if button.count() != 1 or not button.is_enabled():
                raise ValueError("The site’s submit button could not be verified.")
            if button.get_attribute("formaction") or button.get_attribute("formmethod"):
                raise ValueError("This submit button overrides the application form.")
            if form.evaluate("e => e.method.toLowerCase()") != "post" or form.evaluate("e => e.action") != target:
                raise ValueError("The application form posts to an unexpected destination.")

        verify()
        if review is not None:
            review([{"label": field["label"], "value": value, "answerKey": field["answerKey"]}
                    for field, value in planned if field["type"] != "file"])
            # The page can change while the local model checks the evidence.
            latest, missing = _plan(form, snapshot["profile"], snapshot["answers"], job, target)
            if missing:
                raise NeedsAnswers(missing)
            if project(latest) != project(planned):
                raise ValueError("The form changed during application review.")
            if not button.is_visible():
                raise ValueError("The form changed during application review.")
            verify()
        check_availability(browser, page, status)
        before_submit()
        attempted = True
        browser.allowed_submission = target
        button.click(timeout=10000)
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
        raise
    finally:
        browser.allowed_submission = None
        context.close()


def _css_string(text):
    return '"' + "".join(ch if ch.isalnum() or ch in "[]_-." else f"\\{ord(ch):x} " for ch in text) + '"'

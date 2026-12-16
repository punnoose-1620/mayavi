"""Job-bound data export for the optional Chromium Career Autofill companion."""

import base64
import re
from urllib.parse import urlsplit


def target(url):
    u = urlsplit(url)
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.port not in (None, 443):
        return None
    host = u.hostname
    if host.endswith(".teamtailor.com") and (match := re.match(r"^/jobs/(\d+)(?:[-/]|$)", u.path)):
        return {"method": "teamtailor", "host": host, "site": "", "job": match[1]}
    if not re.fullmatch(r"(?:[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com|wd\d+\.myworkdaysite\.com)", host):
        return None
    path = u.path
    if (match := re.match(r"^/(?:[a-z]{2}(?:-[a-zA-Z]{2})?/)?((?:recruiting/[^/]+/)?[^/]+)/(?:job|details)/(.+)", path)):
        slug = re.split(r"/apply(?:/|$)", match[2], maxsplit=1)[0].rstrip("/").rsplit("/", 1)[-1]
        if slug:
            return {"method": "workday", "host": host, "site": match[1], "job": slug}
    return None


def packet(row, profile, answers, *, destination):
    binding = target(destination)
    if not binding:
        return None
    contact = profile.get("contact") or {}
    name = str(contact.get("name") or "").strip().split()
    facts = {key: str(contact.get(key) or "") for key in ("name", "email", "phone", "location")}
    if len(name) == 2:
        facts.update(firstName=name[0], lastName=name[1])
    return {
        "format": "mayavi-career-autofill-v1",
        "target": binding,
        "title": row["title"],
        "facts": facts,
        "answers": [{"label": a["question"], "value": a["answer"]} for a in answers.values()
                    if a.get("posting") == row["url"] and isinstance(a.get("answer"), str)],
        "letter": row.get("letterText") or "",
        "resume": base64.b64encode(row["resume"]).decode("ascii"),
    }

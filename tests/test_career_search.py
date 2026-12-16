import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

import app
import career
import career_application as application
import career_browser
import career_search as service
import career_sources as sources
import profiledoc
import static_prompts


@pytest.fixture
def db():
    return pytest.importorskip("mongomock").MongoClient().career_test


@pytest.fixture
def core(db):
    return service.CareerSearch(app._ModelTask(), db=lambda: db)


@pytest.fixture
def candidate():
    return {
        "contact": {"name": "Sam Person", "email": "sam@example.com", "phone": "+46 701234567",
                    "location": "Gothenburg, Sweden", "links": [{"url": "linkedin.com/in/sam"}]},
        "summary": "Builds reliable data processing systems.",
        "experience": [{"position": "Engineer", "company": "Example"}],
        "education": [{"school": "University", "degree": "Physics"}],
        "projects": [{"title": "Data Project", "description": "Built a data pipeline"}],
        "skills": ["Python"],
    }


def job(db, number=0, **patch):
    key = f"{number:064x}"
    stamp = "2026-12-01T00:00:00+00:00"
    db.jobs.insert_one({
        "_id": key, "owner": "mine", "id": str(number), "title": f"Engineer {number}",
        "url": "https://jobs.lever.co/example/12345678-1234-1234-1234-123456789abc",
        "foundDate": stamp, "sortDate": stamp, "lastUpdated": stamp,
        "resume": b"%PDF sample", "coverLetter": b"%PDF letter", "hasDocuments": True,
        "status": "found", "version": "v1", "attemptCount": 0, "applied": False, **patch,
    })
    return key


def test_profile_requirements_and_phone_isolation(tmp_path, monkeypatch, candidate):
    assert not service.missing_profile(candidate)
    assert "Summary" in service.missing_profile({**candidate, "summary": "lorem ipsum the and"})
    assert service.phone_key("0046 (70) 123-45-67") == service.phone_key("+46 701234567")
    monkeypatch.setattr(career, "read_resume", lambda _: profiledoc.normalize_profile(candidate))
    monkeypatch.setattr(career, "resume_path", lambda name: tmp_path / (name + ".json"))
    for name, phone in [("local1", "+46 701234567"), ("local2", "0046701234567"), ("other", "+46 709998877")]:
        data = {**candidate, "contact": {**candidate["contact"], "phone": phone, "name": name}}
        profiledoc.save_profile(tmp_path / (name + ".json"), data)
    assert service.profile_for("local1")[0] == service.profile_for("local2")[0]
    assert service.profile_for("local1")[0] != service.profile_for("other")[0]
    assert service.profile_for("other")[1]["contact"]["name"] == "other"


def test_pagination_and_pdf_isolation(db, core):
    for i in range(54):
        job(db, i)
    hidden = job(db, 100, owner="other")
    job(db, 101, status="applied")
    first = core.page("mine", "found")
    second = core.page("mine", "found", first["next"])
    third = core.page("mine", "found", second["next"])
    assert [len(x["jobs"]) for x in (first, second, third)] == [25, 25, 4]
    keys = [x["key"] for page in (first, second, third) for x in page["jobs"]]
    assert keys == [f"{i:064x}" for i in range(53, -1, -1)]
    assert "resume" not in first["jobs"][0]
    assert len(core.page("mine", "applied")["jobs"]) == 1
    with pytest.raises(service.Problem, match="not_found"):
        core.document("mine", hidden, "resume")
    assert core.document("mine", keys[0], "resume").startswith(b"%PDF")


def test_required_answers_override_no_matches_and_snapshot(db, core, candidate):
    py = application.question_key("Describe your experience with Python")
    assert py == application.question_key("How have you used Python?")
    assert py != application.question_key("How have you used Go?")
    assert py != application.question_key("How many years of Python experience?")
    assert application.question_key("Authorized to work?", scope="Sweden") != application.question_key(
        "Authorized to work?", scope="Norway")
    key = job(db, requiredQuestions=[{"key": py, "label": "Describe your experience with Python"}],
              matchEvaluationParams={"overall": "Not a match"})
    with pytest.raises(service.Problem, match="all_required_answers_needed"):
        core.change("mine", candidate, "apply", {"key": key, "version": "v1"})
    core.change("mine", candidate, "answers", {"key": key, "answers": {py: "Built data tooling in Python."}})
    assert core.page("mine", "found")["jobs"][0]["missingQuestions"] == []
    with pytest.raises(service.Problem, match="review_current_documents"):
        core.change("mine", candidate, "apply", {"key": key, "version": "old"})
    core.change("mine", candidate, "apply", {"key": key, "version": "v1"})
    stored = db.jobs.find_one({"_id": key})
    assert stored["status"] == "queued" and stored["attemptCount"] == 0
    assert stored["applySnapshot"]["answers"][py]["answer"].startswith("Built")
    assert "applySnapshot" not in core.page("mine", "queued")["jobs"][0]


def test_recovery_fifo_and_unconfirmed_never_retried(db, core, candidate, monkeypatch):
    aborted = job(db, 1, status="applying", applyWorker="dead", attemptCount=1, submissionUncertain=True)
    first, second = job(db, 2), job(db, 3)
    for key in (first, second):
        core.change("mine", candidate, "apply", {"key": key, "version": "v1"})
    core._recover(db)
    with pytest.raises(service.Problem, match="verify_previous_submission"):
        core.change("mine", candidate, "apply", {"key": aborted, "version": "v1"})
    seen = []

    @contextmanager
    def browser():
        yield object()

    def submit(_, row, *, before_submit, review):
        seen.append(row["_id"])
        before_submit()
        if row["_id"] == first:
            raise application.OutcomeUnknown("No confirmation returned.")
        return "Confirmed"

    monkeypatch.setattr(sources, "Browser", browser)
    monkeypatch.setattr(application, "submit", submit)
    assert core.step(db) and core.step(db) and not core.step(db)
    assert seen == [first, second]
    assert db.jobs.find_one({"_id": first})["status"] == "interrupted"
    assert db.jobs.find_one({"_id": second})["status"] == "applied"
    assert db.jobs.find_one({"_id": aborted})["attemptCount"] == 1
    assert db.jobs.find_one({"_id": second})["attemptCount"] == 1


def test_temporary_application_error_waits_for_an_explicit_retry(db, core, candidate, monkeypatch):
    limited, other = job(db, 20), job(db, 21)
    for key in (limited, other):
        core.change("mine", candidate, "apply", {"key": key, "version": "v1"})
    attempted = []

    @contextmanager
    def browser():
        yield object()

    def submit(_, row, **kw):
        attempted.append(row["_id"])
        if row["_id"] == limited:
            raise application.TemporaryUnavailable(420)
        kw["before_submit"]()
        return "Confirmed"

    monkeypatch.setattr(sources, "Browser", browser)
    monkeypatch.setattr(application, "submit", submit)
    assert core.step(db)
    paused = db.jobs.find_one({"_id": limited})
    assert paused["status"] == "failed" and paused["manualHandoff"] and not paused["submissionUncertain"]
    assert 415 < (service.datetime.fromisoformat(paused["retryAfter"]) -
                  service.datetime.fromisoformat(service.now())).total_seconds() <= 420
    assert core.page("mine", "queued")["jobs"][0]["queuePosition"] == 1
    with pytest.raises(service.Problem, match="application_retry_later"):
        core.change("mine", candidate, "apply", {"key": limited, "version": "v1"})
    # Other jobs proceed, and a restart never requeues the blocked job.
    restarted = service.CareerSearch(app._ModelTask(), db=lambda: db)
    restarted._recover(db)
    assert restarted.step(db) and not restarted.step(db)
    assert attempted == [limited, other]
    monkeypatch.setattr(service, "now", lambda: paused["retryAfter"])
    assert not restarted.step(db)
    restarted.change("mine", candidate, "apply", {"key": limited, "version": "v1"})
    assert restarted.step(db) and not restarted.step(db)
    assert attempted == [limited, other, limited]
    failed = db.jobs.find_one({"_id": limited})
    assert failed["status"] == "failed" and failed["manualHandoff"] and not failed.get("manualApplication")
    assert failed["attemptCount"] == 2 and "applySnapshot" not in failed
    assert restarted.state("mine", candidate)["manualHandoffCount"] == 1


def test_bot_challenge_and_uncertain_submission_do_not_retry(db, core, candidate, monkeypatch):
    challenged, unconfirmed = job(db, 30), job(db, 31)
    for key in (challenged, unconfirmed):
        core.change("mine", candidate, "apply", {"key": key, "version": "v1"})

    @contextmanager
    def browser():
        yield object()

    def submit(_, row, **kw):
        if row["_id"] == challenged:
            raise application.ManualRequired("The employer requires human verification.")
        kw["before_submit"]()
        raise application.TemporaryUnavailable()

    monkeypatch.setattr(sources, "Browser", browser)
    monkeypatch.setattr(application, "submit", submit)
    assert core.step(db) and core.step(db) and not core.step(db)
    blocked = db.jobs.find_one({"_id": challenged})
    uncertain = db.jobs.find_one({"_id": unconfirmed})
    assert blocked["status"] == "failed" and blocked["manualHandoff"] and "retryAfter" not in blocked
    assert uncertain["status"] == "interrupted" and uncertain["submissionUncertain"] and "retryAfter" not in uncertain


def test_second_explicit_bot_rejection_switches_to_website(db, core, candidate, monkeypatch):
    key = job(db, 32, applicationMethod="lever")
    attempts = []

    @contextmanager
    def browser():
        yield object()

    def rejected(_, row, **kw):
        attempts.append(row["_id"])
        raise application.BotRejected()

    monkeypatch.setattr(sources, "Browser", browser)
    monkeypatch.setattr(application, "submit", rejected)
    core.change("mine", candidate, "apply", {"key": key, "version": "v1"})
    assert core.step(db) and not core.step(db)
    first = core.page("mine", "failed")["jobs"][0]
    assert first["botRejections"] == 1 and "1 of 2" in first["error"]
    assert not first.get("manualApplication") and "websiteApplyUrl" not in first

    restarted = service.CareerSearch(app._ModelTask(), db=lambda: db)
    restarted._recover(db)
    assert not restarted.step(db)
    restarted.change("mine", candidate, "apply", {"key": key, "version": "v1"})
    assert restarted.step(db) and not restarted.step(db)
    second = restarted.page("mine", "failed")["jobs"][0]
    assert second["botRejections"] == 2 and second["manualApplication"]
    assert second["websiteApplyUrl"] == second["url"] + "/apply"
    with pytest.raises(service.Problem, match="manual_application_required"):
        restarted.change("mine", candidate, "apply", {"key": key, "version": "v1"})
    assert not restarted.step(db) and attempts == [key, key]


def test_apply_duplicate_click_is_atomic(db, core, candidate):
    key = job(db)
    def click(_):
        try:
            core.change("mine", candidate, "apply", {"key": key, "version": "v1"})
            return True
        except service.Problem:
            return False
    with ThreadPoolExecutor(max_workers=4) as executor:
        assert sum(executor.map(click, range(4))) == 1


def test_failed_rebuild_keeps_documents_and_expiry_requires_confirmation(db, core, candidate, monkeypatch):
    key = job(db, lastDate="2001-01-01")
    core.change("mine", candidate, "rebuild", {"key": key})
    browser_state = {"result": {}}
    @contextmanager
    def browser():
        yield type("Browser", (), {"listing": lambda _, url: browser_state["result"]})()
    monkeypatch.setattr(sources, "Browser", browser)
    monkeypatch.setattr(core, "_prepare", lambda *_: (_ for _ in ()).throw(ValueError("Preparation failed")))
    assert core.step(db)
    row = db.jobs.find_one({"_id": key})
    assert row["rebuildStatus"] == "failed" and row["version"] == "v1" and row["resume"] == b"%PDF sample"
    core._expire(db, "mine", key)
    assert db.jobs.find_one({"_id": key})["status"] == "found"
    browser_state["result"] = {"closed": True}
    core._expire(db, "mine", key)
    assert db.jobs.find_one({"_id": key})["status"] == "expired"


def test_rebuild_generates_both_pdfs_and_switches_versions(db, core, candidate, monkeypatch):
    key = job(db, url="https://public-jobs.example/posting/42", status="failed", manualApplication=True,
              manualHandoff=True, error="Apply manually.")
    core.change("mine", candidate, "rebuild", {"key": key})
    destination = "https://jobs.lever.co/example/12345678-1234-1234-1234-123456789abc/apply"
    listing = {"description": "Engineer with Python experience.", "applicationMethod": "lever",
               "postedDate": "2026-12-01T10:00:00+00:00", "lastDate": None,
               "sourceDomain": "public-jobs.example", "listingUrl": "https://public-jobs.example/posting/42",
               "applicationUrl": destination, "applicationDomain": "jobs.lever.co"}

    @contextmanager
    def browser():
        yield SimpleNamespace(listing=lambda _: listing)

    def complete(messages, max_tokens=512):
        system = messages[0]["content"]
        if system.startswith(static_prompts.JOB_RESUME):
            return "# Sam Person\n\nEngineer at Example. Python."
        if system.startswith(static_prompts.JOB_LETTER):
            return "I built data pipelines and work with Python."
        if system.startswith("Check the resume"):
            return "supported: Engineer at Example.\nsupported: Built a data pipeline."
        if system.startswith("Return a JSON object"):
            return '{"skills":"Python is documented","language":"Not stated in posting"}'
        return "Engineer. Python. Built data pipelines."

    monkeypatch.setattr(core, "_complete", complete)
    monkeypatch.setattr(sources, "Browser", browser)
    inspected = []
    monkeypatch.setattr(application, "inspect", lambda _, url, *_args: inspected.append(url) or [])
    assert core.step(db)
    row = db.jobs.find_one({"_id": key})
    assert row["rebuildStatus"] == "completed", row.get("rebuildError")
    assert row["version"] != "v1" and row["description"] == listing["description"]
    assert row["resume"].startswith(b"%PDF-") and row["coverLetter"].startswith(b"%PDF-")
    assert row["matchEvaluationParams"]["skills"] == "Python is documented"
    assert inspected == [destination]
    assert row["manualHandoff"] is False and row["error"] == ""
    assert core.page("mine", "failed")["jobs"][0]["applicationDomain"] == "jobs.lever.co"
    core.change("mine", candidate, "apply", {"key": key, "version": row["version"]})
    submitted = []
    monkeypatch.setattr(application, "submit", lambda _, row, **kw: submitted.append(row["url"]) or "Confirmed")
    assert core.step(db)
    assert submitted == [destination]


def test_discovery_first_expansion_and_partial_cutoff(db, core, candidate, monkeypatch):
    events = []
    core.change("mine", candidate, "preferences", {
        "roles": ["Data analyst", "AI developer"], "locations": ["Gothenburg, Sweden"],
        "sources": ["board.example", "bad.example"],
    })
    core.change("mine", candidate, "search", {})
    monkeypatch.setattr(sources, "region", lambda place: ("SWE", ["Norway"] if "," in place else []))
    monkeypatch.setattr(core, "_variants", lambda role, _: ["Adj " + role])
    def discover(role, location, level, domain, cutoff):
        events.append(("discover", role, location, domain, cutoff))
        if domain == "bad.example":
            raise RuntimeError("Unavailable source")
        return [{"url": "https://board.example/job/1", "title": "Job", "id": "1"}]
    monkeypatch.setattr(sources, "discover", discover)

    @contextmanager
    def browser():
        events.append(("enrich",))
        yield object()
    monkeypatch.setattr(sources, "Browser", browser)
    monkeypatch.setattr(core, "_prepare", lambda *_: {"matchEvaluationParams": {"skills": "Documented"}})
    assert core.step(db)
    plan = db.career_plans.find_one({"_id": "mine"})
    assert db.jobs.count_documents({}) == 1 and events[-1] == ("enrich",)
    assert any(e[1:3] == ("AI developer", "Norway") for e in events[:-1])
    assert any(e[1:3] == ("Adj Data analyst", "Gothenburg, Sweden") for e in events[:-1])
    assert len(plan["cutoffs"]) == sum(e[3] == "board.example" for e in events[:-1])
    assert plan["search"]["error"] and plan["search"]["status"] == "completed"
    assert service.sources.date(events[0][4])[:10] == service._ago(days=28)[:10]


@contextmanager
def serve(core, candidate, monkeypatch):
    monkeypatch.setattr(app, "_CAREER", core)
    monkeypatch.setattr(service, "profile_for", lambda _: ("mine", candidate))
    with ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_port}"
        finally:
            httpd.shutdown()
            thread.join()


def test_http_page_routes_and_documents(db, core, candidate, monkeypatch):
    key = job(db)
    with serve(core, candidate, monkeypatch) as base:
        assert b"Career Search" in urlopen(base + "/career").read()
        with urlopen(base + "/career/api/state") as state:
            cookie = state.headers["Set-Cookie"].split(";", 1)[0]
            assert json.load(state)["missingProfile"] == []
        with urlopen(Request(base + "/career/api/jobs?status=found", headers={"Cookie": cookie})) as response:
            assert json.load(response)["jobs"][0]["key"] == key
        with urlopen(Request(base + f"/career/api/document?key={key}&kind=resume", headers={"Cookie": cookie})) as pdf:
            assert pdf.headers["Cache-Control"] == "no-store" and pdf.read().startswith(b"%PDF")
        with pytest.raises(HTTPError) as malformed:
            urlopen(Request(base + "/career/api/apply", method="POST", data=b"[]",
                            headers={"Cookie": cookie, "Content-Type": "application/json"}))
        assert malformed.value.code == 400


def test_browser_filters_and_answers(db, core, candidate, monkeypatch):
    driver = pytest.importorskip("playwright.sync_api")
    question = application.question_key("How have you used Python?")
    eligibility = application.question_key("Authorized to work?")
    languages = application.question_key("Languages?")
    job(db, 0, requiredQuestions=[
        {"key": question, "label": "How have you used Python?"},
        {"key": eligibility, "label": "Authorized to work?", "options": ["Yes", "No"]},
        {"key": languages, "label": "Languages?", "options": ["English", "Norwegian"], "multiple": True},
    ], applicationMethod="lever")
    job(db, 27, status="queued", queuedAt=service.now(), url="https://public-jobs.example/job/61",
        applicationUrl="https://example.teamtailor.com/jobs/61-engineer",
        applicationDomain="example.teamtailor.com")
    job(db, 28, status="failed", manualHandoff=True, manualApplication=True, botRejections=2, letterText="My reviewed letter.",
        requiredQuestions=[{"key": "missing", "label": "Expected salary"}])
    for number in range(1, 27):
        job(db, number, status="applied", appliedAt=service.now())
    with serve(core, candidate, monkeypatch) as base, driver.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True)
        except driver.Error as exc:
            pytest.skip(f"Chromium unavailable: {str(exc).splitlines()[0]}")
        page = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        requested = []
        page.on("request", lambda r: requested.append(r.url) if "/career/api/jobs?" in r.url else None)
        page.goto(base + "/career")
        page.get_by_role("button", name="Answer required questions").wait_for()
        queued = page.locator('[data-status="queued"]')
        driver.expect(queued.get_by_text("Waiting in queue")).to_be_visible()
        driver.expect(queued.get_by_text("Found on: public-jobs.example", exact=True)).to_be_visible()
        driver.expect(queued.get_by_text("Application site: example.teamtailor.com", exact=True)).to_be_visible()
        driver.expect(queued.get_by_role("link", name="Open application site")).to_have_attribute(
            "href", "https://example.teamtailor.com/jobs/61-engineer")
        driver.expect(queued).to_have_css("border-top-style", "dashed")
        driver.expect(page.locator('[data-status="found"]')).to_have_css("border-top-style", "solid")
        driver.expect(page.get_by_role("button", name="Apply", exact=True)).to_have_css("border-top-style", "dashed")
        assert set(url.split("status=")[1].split("&")[0] for url in requested) == {"found", "queued"}
        page.get_by_role("button", name="Applied", exact=True).click()
        page.get_by_role("button", name="Load more · Applied").click()
        page.wait_for_function("document.querySelectorAll('[data-status=applied]').length === 26")
        before = len(requested)
        page.get_by_role("button", name="Applied", exact=True).click()
        assert not page.locator("[data-status=applied]").count() and len(requested) == before
        page.get_by_role("button", name="Answer required questions").click()
        page.get_by_role("textbox", name="How have you used Python?").fill("Built a test pipeline.")
        page.get_by_role("combobox", name="Authorized to work?").select_option(label="Yes")
        page.get_by_role("listbox", name="Languages?").select_option(label=["English", "Norwegian"])
        page.get_by_role("button", name="Save answers").click()
        driver.expect(page.get_by_role("button", name="Apply", exact=True)).to_be_enabled()
        driver.expect(page.get_by_role("button", name="Apply", exact=True)).to_have_css("border-top-style", "solid")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.get_by_role("button", name="Show failed applications").click()
        failed = page.locator('[data-status="failed"]')
        website = failed.get_by_role("link", name="Apply on Website")
        job_destination = db.jobs.find_one({"id": "28"})["url"] + "/apply"
        driver.expect(website).to_have_attribute("href", job_destination)
        driver.expect(failed.get_by_role("button", name="Apply", exact=True)).to_have_count(0)
        page.context.route(job_destination, lambda route: route.fulfill(body="Fake external application site"))
        with page.expect_popup() as popup:
            website.click()
        popup.value.wait_for_url(job_destination)
        popup.value.close()
        failed.get_by_text("Manual application details", exact=True).click()
        driver.expect(failed.get_by_text("sam@example.com", exact=True)).to_be_visible()
        driver.expect(failed.get_by_text("My reviewed letter.", exact=True)).to_be_visible()
        driver.expect(failed.get_by_text("Answer not available · enter this yourself")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        browser.close()


def test_hosted_form_submit_verifies_fields_and_waits_for_confirmation(core, candidate, monkeypatch):
    driver = pytest.importorskip("playwright.sync_api")
    url = "https://jobs.lever.co/example/12345678-1234-1234-1234-123456789abc"
    target = url + "/apply"
    page_html = f'''<form method="post" enctype="multipart/form-data" action="{target}">
      <label>Full name<input name="name" required></label>
      <label>Email<input name="email" type="email" required></label>
      <label>Résumé<input name="resume" type="file" required></label>
      <label>How have you used Python?<textarea name="custom-python" required></textarea></label>
      <div>
        <div class="application-label">Authorized to work? ✱</div>
        <div class="application-field">
          <label><input name="authorization" required type="radio" value="allow">Yes</label>
          <label><input name="authorization" required type="radio" value="deny">No</label>
        </div>
      </div>
      <div>
        <div class="application-label">Languages? ✱</div>
        <div class="application-field">
          <label><input name="language" type="checkbox" aria-required="true" value="eng">English</label>
          <label><input name="language" type="checkbox" aria-required="true" value="swe">Swedish</label>
          <label><input name="language" type="checkbox" aria-required="true" value="nor">Norwegian</label>
        </div>
      </div>
      <button type="submit">Submit application</button>
    </form>'''
    with driver.sync_playwright() as pw:
        try:
            chromium = pw.chromium.launch(headless=True)
        except driver.Error as exc:
            pytest.skip(f"Chromium unavailable: {str(exc).splitlines()[0]}")

        class FixtureBrowser:
            allowed_submission = None
            recorded = []
            response_status = 200
            challenge = False
            navigation_retry_after = "420"
            def open(self, address, *, application=False):
                assert application and address == target
                context = chromium.new_context()
                page = context.new_page()
                def serve(route):
                    if route.request.method == "POST":
                        assert self.allowed_submission == target
                        payload = route.request.post_data_buffer
                        self.recorded.append(payload)
                        self.confirmation_url = url + "/thanks"
                        return route.fulfill(status=200, content_type="text/html", body="Thank you for applying")
                    return route.fulfill(
                        status=self.response_status,
                        content_type="text/html; charset=utf-8",
                        body="<title>Verify you are human</title>" if self.challenge else page_html,
                    )
                page.route("**/*", serve)
                return context, page, page.goto(address).status

        fixture = FixtureBrowser()
        snapshot = {"profile": candidate, "answers": {}}
        row = {"url": url, "resume": b"%PDF sample", "applySnapshot": snapshot}
        calls = []
        fixture.response_status = 429
        with pytest.raises(application.TemporaryUnavailable) as rate_limited:
            application.submit(fixture, row, before_submit=lambda: calls.append("claimed"))
        assert rate_limited.value.retry_after == 420
        fixture.challenge = True
        with pytest.raises(application.BotRejected):
            application.submit(fixture, row, before_submit=lambda: calls.append("claimed"))
        assert not calls and not fixture.recorded
        fixture.response_status = 200
        fixture.challenge = False
        with pytest.raises(application.NeedsAnswers) as missing:
            application.submit(fixture, row, before_submit=lambda: calls.append("claimed"))
        assert not calls and not fixture.recorded
        key = missing.value.questions[0]["key"]
        eligibility = missing.value.questions[1]
        languages = missing.value.questions[2]
        assert eligibility["label"] == "Authorized to work?" and eligibility["options"] == ["Yes", "No"]
        assert languages["multiple"] and languages["options"] == ["English", "Swedish", "Norwegian"]
        snapshot["answers"][key] = {"answer": "Built tooling with Python."}
        snapshot["answers"]["unrelated"] = {"answer": "Unrelated answer."}
        snapshot["answers"][eligibility["key"]] = {"answer": "Maybe"}
        snapshot["answers"][languages["key"]] = {"answer": ["English", "Norwegian"]}
        with pytest.raises(application.NeedsAnswers):
            application.submit(fixture, row, before_submit=lambda: calls.append("claimed"))
        assert not calls and not fixture.recorded
        snapshot["answers"][eligibility["key"]] = {"answer": "Yes"}

        def verify(_, data, __):
            assert any(x["value"] == "Built tooling with Python." for x in data["fields"])
            assert {"label": "Authorized to work?", "value": "Yes"} in data["fields"]
            assert data["answers"] == [{"answer": "Built tooling with Python."}, {"answer": "Yes"},
                                       {"answer": ["English", "Norwegian"]}]
            return {"verified": True}

        monkeypatch.setattr(core, "_json", verify)
        assert application.submit(fixture, row, before_submit=lambda: calls.append("claimed"),
                                  review=lambda fields: core._review(row, fields)) == "Lever confirmation page"
        assert calls == ["claimed"] and len(fixture.recorded) == 1
        payload = fixture.recorded[0]
        assert all(value in payload for value in (b"Sam Person", b"sam@example.com",
                                                   b"Built tooling with Python.", b"resume.pdf", b"%PDF sample"))
        assert b'name="authorization"\r\n\r\nallow\r\n' in payload and b"\r\ndeny\r\n" not in payload
        assert all(b'name="language"\r\n\r\n' + x + b"\r\n" in payload for x in (b"eng", b"nor"))
        assert b"\r\nswe\r\n" not in payload
        chromium.close()


def test_government_defaults_and_land_border_expansion():
    assert sources.region("Gothenburg, Sweden") == ("SWE", ["Finland", "Norway"])
    assert sources.region("Oslo")[0] == "NOR"
    assert sources.GOVERNMENT[sources.region("Bonn")[0]] == "arbeitsagentur.de"


def test_listing_tracks_redirect_and_resolves_apply_links_without_submitting():
    driver = pytest.importorskip("playwright.sync_api")
    source = "https://public-jobs.example/posting/42"
    landing = "https://board.example/roles/42"
    intermediary = "https://board.example/apply/42?ref=public"
    company = "https://careers.example/positions/software"
    final = "https://example.teamtailor.com/jobs/42-software/applications/new"
    listing = '<script type="application/ld+json">' + json.dumps({
        "@type": "JobPosting",
        "description": "Work with the team to build accessible software and improve it through collaboration, testing, and review.",
    }) + '</script><a href="../apply/42?ref=public">Apply now</a><a href="/news">Company news</a>'
    responses = {
        source: (landing, listing),
        intermediary: (company, f'<a href="{final}">Apply for this job</a>'),
        final: (final, '<h1>Application form</h1>'),
    }
    visited = []
    with driver.sync_playwright() as pw:
        try:
            chromium = pw.chromium.launch(headless=True)
        except driver.Error as exc:
            pytest.skip(f"Chromium unavailable: {str(exc).splitlines()[0]}")

        class Fixture(sources.Browser):
            def open(self, addr, **kwargs):
                landed, markup = responses[addr]
                visited.append(addr)
                self.navigation_url = landed
                context = chromium.new_context()
                page = context.new_page()
                def serve(route):
                    assert route.request.method == "GET"
                    route.fulfill(content_type="text/html; charset=utf-8", body=markup)
                page.route("**/*", serve)
                return context, page, page.goto(addr).status

        info = Fixture().listing(source)
        assert visited == [source, intermediary, final]
        assert info["listingUrl"] == landing and info["sourceDomain"] == "public-jobs.example"
        assert info["applicationUrl"] == final and info["applicationDomain"] == "example.teamtailor.com"
        assert info["applicationMethod"] == "teamtailor"
        responses[source] = (landing, listing + '<a href="https://another.example/apply/42">Apply here</a>')
        assert Fixture().listing(source)["applicationUrl"] == ""
        chromium.close()


def test_legacy_job_domains_do_not_guess_application_site(db, core):
    job(db, 0, url="https://public-jobs.example/posting/42")
    job(db, 1)
    known, unknown = core.page("mine", "found")["jobs"]
    assert known["sourceDomain"] == known["applicationDomain"] == "jobs.lever.co"
    assert unknown["sourceDomain"] == "public-jobs.example"
    assert unknown["applicationDomain"] == unknown["applicationUrl"] == ""


@pytest.mark.parametrize(("method", "posting", "form_path", "markup", "expected"), [
    ("teamtailor", "https://employer.teamtailor.com/jobs/1234-engineer", "/applications/new",
     """<form id="job-application-form">
        <input name="candidate[first_name]"><input name="candidate[last_name]">
        <input type="email" name="candidate[email]" value="existing@example.com">
        <label>Relevant experience<textarea name="candidate[answers_attributes][0][text]"></textarea></label>
        <input type="checkbox" name="candidate[consent_given]" required>
        <div id="upload_resume_field" data-controller="forms--inputs--upload">
          <div data-forms--inputs--upload-target="trigger" ondrop="this.textContent = event.dataTransfer.files[0].name"></div>
        </div>
        <input type="submit">
        </form>""",
     'input[name="candidate[first_name]"]'),
    ("workday", "https://employer.wd1.myworkdayjobs.com/en-US/External/job/Oslo/Engineer_R1234", "/apply/applyManually",
     """<form>
        <input data-automation-id="legalNameSection_firstName" type="text">
        <input data-automation-id="legalNameSection_lastName" type="text">
        <input type="email" data-automation-id="email" value="existing@example.com">
        <div data-automation-id="formField-question-1"><label>Relevant experience<textarea></textarea></label></div>
        <input type="checkbox" name="candidate[consent_given]" required>
        <input type="file" data-automation-id="file-upload-input-ref">
        <input type="submit">
        </form>""",
     'input[data-automation-id="legalNameSection_firstName"]'),
])
def test_browser_companion_fills_bound_job_and_never_submits(db, core, candidate, method, posting, form_path, markup, expected):
    driver = pytest.importorskip("playwright.sync_api")
    key = job(db, url=posting, letterText="My reviewed letter.", resume=service._pdf("Fake CV", "Sam Person"))
    db.career_plans.insert_one({"_id": "mine", "answers": {
        "known": {"posting": posting, "question": "Relevant experience", "answer": "Built data pipelines."},
        "other": {"posting": posting + "-other", "question": "Relevant experience", "answer": "Never export this."},
    }})
    packet = core.browser_packet("mine", candidate, key)
    assert packet["target"]["method"] == method
    assert packet["answers"] == [{"label": "Relevant experience", "value": "Built data pipelines."}]
    assert core.page("mine", "found")["jobs"][0]["browserAutofill"]
    with pytest.raises(service.Problem, match="not_found"):
        core.browser_packet("another-owner", candidate, key)
    script = Path(app.__file__).parent / "browser" / "career-autofill" / "fill.js"
    with driver.sync_playwright() as pw:
        try:
            chromium = pw.chromium.launch(headless=True)
        except driver.Error as exc:
            pytest.skip(f"Chromium unavailable: {str(exc).splitlines()[0]}")
        page = chromium.new_page()
        requests = []
        def route_form(route):
            requests.append(route.request.method)
            route.fulfill(content_type="text/html; charset=utf-8", body=markup)
        page.route("**/*", route_form)
        page.goto(posting + form_path)
        page.add_script_tag(path=script)
        fixture = "([packet, mode]) => fillCareerForm(packet, mode)"
        wrong = {**packet, "target": {**packet["target"], "job": "other"}}
        assert "exact posting" in page.evaluate(fixture, [wrong, "fields"])
        assert page.locator(expected).input_value() == ""
        assert "Filled 3" in page.evaluate(fixture, [packet, "fields"])
        assert page.locator(expected).input_value() == "Sam"
        assert page.locator("textarea").input_value() == "Built data pipelines."
        assert page.locator('input[type="email"]').input_value() == "existing@example.com"
        assert not page.locator('input[type="checkbox"]').is_checked()
        assert "passed to the uploader" in page.evaluate(fixture, [packet, "resume"])
        if method == "teamtailor":
            assert page.locator('[data-forms--inputs--upload-target="trigger"]').text_content() == "resume.pdf"
        else:
            assert page.locator('input[type="file"]').evaluate("e => e.files[0].name") == "resume.pdf"
        assert not any(method == "POST" for method in requests)
        chromium.close()


def test_browser_autofill_recognizes_only_expected_postings():
    assert career_browser.target("https://wd3.myworkdaysite.com/recruiting/acme/external/job/Oslo/Engineer_R7") == {
        "method": "workday", "host": "wd3.myworkdaysite.com", "site": "recruiting/acme/external", "job": "Engineer_R7",
    }
    assert career_browser.target("https://acme.teamtailor.com/jobs/123-role/applications/new")["job"] == "123"
    assert not career_browser.target("https://acme.teamtailor.com.example.net/jobs/123-role")
    assert not career_browser.target("https://www.linkedin.com/jobs/view/123")


def test_browser_packet_http_attachment_is_not_cached(db, core, candidate, monkeypatch):
    key = job(db, url="https://public-jobs.example/posting/42",
              applicationUrl="https://employer.teamtailor.com/jobs/1234-engineer")
    hidden = job(db, 2, owner="other", url="https://employer.teamtailor.com/jobs/5678-engineer")
    with serve(core, candidate, monkeypatch) as base:
        with urlopen(base + "/career/api/state") as state:
            headers = {"Cookie": state.headers["Set-Cookie"].split(";", 1)[0]}
        with urlopen(Request(base + "/career/api/browser-packet?key=" + key, headers=headers)) as response:
            assert response.headers["Content-Disposition"] == 'attachment; filename="mayavi-autofill.json"'
            assert response.headers["Cache-Control"] == "no-store"
            assert json.load(response)["target"]["job"] == "1234"
        with pytest.raises(HTTPError) as missing:
            urlopen(Request(base + "/career/api/browser-packet?key=" + hidden, headers=headers))
        assert missing.value.code == 404


def test_manual_details_only_include_this_postings_questions(db, core, candidate):
    key = job(db, 50, status="failed", manualHandoff=True, letterText="My reviewed letter.",
              requiredQuestions=[{"key": "py", "label": "Describe your Python experience"},
                                 {"key": "salary", "label": "Expected salary"}])
    url = db.jobs.find_one({"_id": key})["url"]
    db.career_plans.insert_one({"_id": "mine", "answers": {
        "py": {"question": "How have you used Python?", "answer": "Built ETL tooling."},
        "hours": {"posting": url, "question": "Preferred hours", "answer": ["Full time"]},
        "other": {"posting": "https://other.example/job/8", "question": "Previous salary", "answer": "Private"},
    }})
    data = core.manual_details("mine", candidate, key)
    assert data["values"]["Reviewed cover letter"] == "My reviewed letter."
    assert data["questions"] == [{"label": "Describe your Python experience", "answer": "Built ETL tooling."},
                                 {"label": "Expected salary", "answer": None},
                                 {"label": "Preferred hours", "answer": ["Full time"]}]
    with pytest.raises(service.Problem, match="not_found"):
        core.manual_details("other", candidate, key)

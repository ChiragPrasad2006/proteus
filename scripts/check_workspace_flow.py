"""Exercise the compiled UI against in-process FastAPI with synthetic local replies."""
import os
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import httpx
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "frontend" / "dist"


def run(tmp):
    os.environ["EMAIL_WRITER_LOCAL_DATA_DIR"] = str(tmp / "data")
    os.environ["HF_HUB_OFFLINE"] = "1"
    sys.path.insert(0, str(ROOT))
    sys.modules["sentence_transformers"] = Mock()
    from backend import main
    from backend.config import Settings
    from backend.schemas import CleanedSentEmail
    from backend.storage import ProfileStore

    def model(url, *, json, **kwargs):
        if json.get("think") is not False or "think" in json.get("options", {}):
            errors.append("Expected top-level think=false")
        fmt = json.get("format")
        if fmt == "json":
            content = '{"subject":"Hackathon","body":"See you on December 25."}'
        elif fmt == main._CHAT_INTENT_SCHEMA:
            content = '{"action":"send","to_names":["lee@example.org"],"intent_bullets":"Prepare for December 25.","subject_hint":"Hackathon"}'
        elif fmt:
            content = ""
        else:
            content = "Hi Lee, please prepare for the hackathon on December 25."
        return httpx.Response(200, request=httpx.Request("POST", url), json={"message": {"content": content}})

    with (
        patch.object(main.LocalEmbedder, "load", side_effect=RuntimeError("offline")),
        patch.object(main, "get_connector_for_account", side_effect=AssertionError("No mailbox calls")) as mailbox,
        patch.object(httpx, "post", model),
        patch.object(httpx, "get", side_effect=httpx.ConnectError("offline")),
        sync_playwright() as pw,
    ):
        settings = Settings(exported_model_dir=tmp / "no-model", profiler_mode="local")
        app = main.create_app(settings)
        client = TestClient(app)
        account = app.state.account_manager.create_account("sam@example.org", "Sam", mailbox_connected=True)
        store = ProfileStore(settings.for_account(account.account_id))
        sample = "Hi Pat, please review the notes before our next meeting."
        store.save_cleaned_emails([CleanedSentEmail(message_id="sample", raw_body=sample, clean_body=sample, word_count=10)])
        errors = []

        def offline(route):
            req = route.request
            url = urlsplit(req.url)
            if url.netloc != "proteus.invalid":
                return route.abort()
            if url.path.startswith("/api/"):
                if url.path == "/api/health":
                    return route.fulfill(json={"status": "ok"})
                if url.path.startswith("/api/inbox") or url.path.endswith("/sync/start"):
                    return route.fulfill(json={"threads": []})
                headers = {k: v for k, v in req.headers.items() if k in ("content-type", "x-account-id")}
                response = client.request(req.method, url.path + "?" + url.query, headers=headers, content=req.post_data_buffer)
                if req.method != "GET":
                    print(req.method, url.path, response.status_code)
                if response.status_code >= 400 and url.path != "/api/profile":
                    errors.append((url.path, response.status_code))
                return route.fulfill(status=response.status_code, body=response.content, content_type="application/json")
            file = DIST / ("index.html" if url.path == "/workspace" else url.path.lstrip("/"))
            if file.resolve().is_relative_to(DIST) and file.is_file():
                return route.fulfill(path=file)
            return route.abort()

        browser = pw.chromium.launch(headless=not os.getenv("PROTEUS_SHOW_SMOKE"))
        page = browser.new_page(service_workers="block", viewport={"width": 1480, "height": 900})
        page.set_default_timeout(6000)
        page.route("**/*", offline)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto("http://proteus.invalid/workspace")
        try:
            composer = page.get_by_placeholder("Ask Proteus", exact=False)
            composer.wait_for()
            skip = page.get_by_role("button", name="Skip tour")
            if skip.is_visible():
                skip.click()
            composer.fill("Email lee@example.org about the hackathon on December 25.")
            composer.press("Enter")
            body = page.get_by_label("Email body", exact=True)
            expect(body).to_have_value(re.compile("Hi Lee, please prepare for the hackathon on December 25"))
            page.get_by_role("button", name="Shorter", exact=True).click()
            expect(body).to_have_value(re.compile("See you on December 25"))
            with page.expect_response(lambda r: r.request.method == "PATCH") as saved:
                page.get_by_role("button", name="Save draft", exact=True).click()
            assert saved.value.ok
            page.reload()
            expect(body).to_have_value(re.compile("See you on December 25"))
            page.get_by_role("button", name="Style Profile", exact=False).first.click()
            page.get_by_role("button", name="Calibrate voice", exact=True).click()
            page.get_by_text("Calibrated from writing statistics", exact=True).wait_for()
            page.get_by_role("button", name="Recalibrate voice", exact=True).click()
            expect(page.get_by_role("button", name="Recalibrate voice", exact=True)).to_be_enabled()
            page.get_by_role("button", name="Close Style Profile").click()
            page.get_by_role("button", name="Discard", exact=True).click()
            expect(body).to_have_count(0)
            assert not errors, errors
            mailbox.assert_not_called()
            print("Workspace flow passed")
        except Exception:
            print(errors, page.locator("body").inner_text()[:1100].encode())
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    with TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        run(Path(directory))

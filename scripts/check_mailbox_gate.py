"""Run with the existing Playwright environment after building frontend/dist."""
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

DIST = Path(__file__).resolve().parents[1] / "frontend" / "dist"
ORIGIN = "http://127.0.0.1:8000"
owner = dict(account_id="owner", email="owner@example.org", display_name="Owner",
             provider="gmail", mailbox_connected=False)
starts = []


def respond(route):
    url = urlsplit(route.request.url)
    if url.netloc != "127.0.0.1:8000":
        return route.abort()
    if url.path == "/workspace":
        return route.fulfill(path=DIST / "index.html")
    if url.path.startswith("/api/"):
        if url.path == "/api/profile":
            return route.fulfill(status=404, json={"detail": "No profile yet"})
        if url.path == "/api/accounts":
            return route.fulfill(json=dict(accounts=[owner], active_account_id="owner"))
        if url.path == "/api/auth/google/start":
            starts.append(url.query)
            return route.fulfill(status=400, json={"detail": "Test consent failed"})
        return route.fulfill(json=dict(sessions=[], contacts=[], **owner))
    file = (DIST / url.path.lstrip("/")).resolve()
    if file.is_relative_to(DIST) and file.is_file():
        return route.fulfill(path=file)
    return route.abort()


with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page(service_workers="block")
    page.set_default_timeout(5000)
    page.route("**/*", respond)
    page.goto(ORIGIN + "/workspace?auth=error&reason=account_mismatch")
    page.get_by_text("Unlock owner@example.org", exact=True).wait_for()
    page.get_by_text("Choose the same email", exact=False).wait_for()
    page.get_by_role("button", name="Google OAuth").click()
    page.locator('input[type=file]').set_input_files(dict(name="client_secret.json", mimeType="application/json", buffer=b"{}"))
    page.get_by_role("button", name="Save & Sign In with Google").click()
    page.get_by_text("Test consent failed").wait_for()
    assert starts == ["account_id=owner"]
    owner["mailbox_connected"] = True
    page.goto(ORIGIN + "/workspace?auth=success&account_id=owner")
    page.locator('[data-tour="draft"]').first.wait_for()
    assert page.url == ORIGIN + "/workspace"
    assert not page.get_by_text("Mandatory mailbox unlock").count()
    browser.close()

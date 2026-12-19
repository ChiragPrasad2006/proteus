"""Run with the existing Playwright environment after building frontend/dist."""
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

DIST = Path(__file__).resolve().parents[1] / "frontend" / "dist"
ORIGIN = "http://127.0.0.1:8000"
owner = dict(account_id="owner", email="owner@example.org", display_name="Owner",
             provider="gmail", mailbox_connected=False)
starts = []
password_requests = []


def paste(field, text):
    field.evaluate("""(input, text) => {
        const clipboard = new DataTransfer();
        clipboard.setData('text/plain', text);
        input.dispatchEvent(new ClipboardEvent('paste', { clipboardData: clipboard, bubbles: true, cancelable: true }));
    }""", text)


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
        if url.path == "/api/onboarding/connect-app-password":
            password_requests.append((route.request.headers.get("x-account-id"), route.request.post_data_json))
            if len(password_requests) == 1:
                return route.fulfill(status=400, json={"detail": "Check the app password"})
            owner["mailbox_connected"] = True
            return route.fulfill(json={"account": owner})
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
    page.locator('button[aria-haspopup="menu"]').filter(has_text="Owner").click()
    page.get_by_role("menuitem", name="Add account").click()
    modal = page.get_by_role("dialog", name="Connect Gmail Account")
    modal.get_by_role("button", name="App Password", exact=True).click()
    modal.locator('input[type=email]').fill("other@example.org")
    other = modal.locator('input[type=password]')
    submit = modal.get_by_role("button", name="Connect & Sync Sent Mail")
    other.fill("abcdefghijklmno")
    assert submit.is_disabled()
    other.fill("abcd efgh ijkl mnop")
    assert submit.is_enabled() and other.input_value() == "abcdefghijklmnop"
    modal.get_by_role("button", name="Cancel").click()
    page.locator('button[aria-haspopup="menu"]').filter(has_text="Owner").click()
    page.get_by_role("menuitem", name="Add account").click()
    modal.get_by_role("button", name="App Password", exact=True).click()
    assert other.input_value() == ""
    modal.get_by_role("button", name="Cancel").click()
    field = page.locator('input[type=password]')
    verify = page.get_by_role("button", name="Verify & Unlock Workspace")
    code = "abcdefghijklmnop"
    field.fill(code[:-1])
    assert verify.is_disabled()
    field.press("Enter")
    assert not password_requests
    field.press("p")
    assert verify.is_enabled()
    field.press("q")
    assert field.input_value() == code and verify.is_enabled()
    field.fill("abcd efgh ijkl mnop")
    assert field.input_value() == code, f"Grouped input retained {len(field.input_value())} characters"
    assert verify.is_enabled()
    field.fill(code + "q")
    assert verify.is_disabled() and len(field.input_value()) <= 16
    page.get_by_text("Too many characters", exact=False).wait_for()
    field.fill(code[:-1])
    field.press("End")
    paste(field, "abcd\u00a0efgh\u200bijkl\u202fmn\u202eop")
    assert field.input_value() == code
    field.select_text()
    paste(field, code[:-1])
    assert field.input_value() == code[:-1] and verify.is_disabled()
    page.get_by_text("15 of 16 characters", exact=False).wait_for()
    field.select_text()
    paste(field, code[1:])
    assert field.input_value() == code[1:] and verify.is_disabled()
    field.fill(code[0])
    field.press("End")
    paste(field, code[1:])
    assert field.input_value() == code and verify.is_enabled()
    paste(field, code + "q")
    assert field.input_value() == "" and verify.is_disabled()
    assert not password_requests
    paste(field, code)
    assert field.input_value() == code and verify.is_enabled()
    verify.click()
    page.get_by_text("Check the app password").wait_for()
    assert password_requests == [("owner", {"app_password": code})]
    field.press("End")
    field.press("Backspace")
    assert verify.is_disabled()
    field.press("p")
    field.press("Enter")
    page.locator('[data-tour="draft"]').first.wait_for()
    assert password_requests == [("owner", {"app_password": code})] * 2
    owner["mailbox_connected"] = False
    page.goto(ORIGIN + "/workspace")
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

"""The interface in a real browser with a real mouse, against a stand-in for Ollama.

Needs the optional group and Microsoft Edge, which Windows has; otherwise the tests are skipped:
    uv run --group ui pytest tests/test_ui.py
"""
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pymupdf
import pytest

sync_api = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class FakeOllama(BaseHTTPRequestHandler):
    """Answers quickly and predictably: every English word becomes one numbered Russian word."""

    def log_message(self, *args):
        pass

    def _send(self, chunks):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write((json.dumps(chunk) + "\n").encode())

    def do_GET(self):
        self._send([{"models": [{"name": "fake:1"}]}])

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        system, user = body["messages"][0]["content"], body["messages"][1]["content"]
        self._send([{"message": {"content": self._answer(body, system, user)}, "done": True}])

    @staticmethod
    def _answer(body, system, user):
        if body.get("format"):
            props = body["format"]["properties"]
            return json.dumps({k: ([] if k == "glossary" else "текст") for k in props})
        if "align an English text" in system:
            english = re.search(r"English: (.*)\nRussian:", user, re.S).group(1)
            words = re.findall(r"[A-Za-z]+", english)
            return "\n".join(f"{w} => слово{i}" for i, w in enumerate(words))
        if "help a Russian-speaking reader" in system:
            return "Ответ на ваш вопрос (стр. 1)."
        text = user.split("Translate this paragraph:")[-1]
        words = re.findall(r"[A-Za-z]+", text)
        return " ".join(f"слово{i}" for i in range(len(words))) + "."


def make_pdf(path: Path, marker: str = "") -> None:
    doc = pymupdf.open()
    for n in range(12):
        page = doc.new_page()
        page.insert_text((72, 80), f"Chapter heading for page {n} {marker}", fontname="tibo", fontsize=14)
        y = 120
        for k in range(5):
            page.insert_text((72, y), f"Sentence number {k} on page {n} says something quite long and plain here.",
                             fontname="tiro", fontsize=11)
            y += 50
    doc.set_toc([[1, "First part", 1], [1, "Second part", 6], [2, "Inner section", 8]])
    doc.save(path)


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    folder = tmp_path_factory.mktemp("ui")
    pdf_path = folder / "book.pdf"
    make_pdf(pdf_path)
    # A different file, so that it is a different book: the mode is final per book.
    original_path = folder / "original.pdf"
    make_pdf(original_path, "second")
    stub_port, port = free_port(), free_port()
    stub = ThreadingHTTPServer(("127.0.0.1", stub_port), FakeOllama)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    env = {**os.environ, "PARALLEL_PORT": str(port), "PARALLEL_DATA": str(folder / "data"),
           "PARALLEL_BACKUPS": str(folder / "backups"), "PARALLEL_NO_BROWSER": "1",
           "OLLAMA_URL": f"http://127.0.0.1:{stub_port}"}
    server = subprocess.Popen([sys.executable, "-m", "app"], cwd=ROOT, env=env)
    url = f"http://127.0.0.1:{port}"
    import urllib.request
    for _ in range(100):
        try:
            urllib.request.urlopen(url + "/api/books", timeout=1)
            break
        except OSError:
            time.sleep(0.2)
    yield url, pdf_path, original_path
    server.terminate()
    stub.shutdown()


@pytest.fixture(scope="module")
def page(app):
    url, pdf_path, _ = app
    with sync_api.sync_playwright() as play:
        try:
            browser = play.chromium.launch(channel="msedge", headless=True)
        except sync_api.Error as exc:
            pytest.skip(f"Edge is not available: {exc}")
        tab = browser.new_page(viewport={"width": 1280, "height": 800})
        tab.errors = []
        tab.on("pageerror", lambda e: tab.errors.append(str(e)))
        tab.goto(url)
        tab.set_input_files("#file", str(pdf_path))
        # The mode is chosen once, before the file is sent.
        tab.click('.mode-option[data-mode="translate"]')
        tab.wait_for_selector(".row .w", timeout=30000)
        tab.wait_for_function("document.querySelector('.row[data-page=\"0\"] .t') !== null", timeout=60000)
        yield tab
        browser.close()


def word_box(tab, text, page_no=None):
    """Centre of a word on the original, in the window."""
    tab.wait_for_function("!state.pin || Date.now() > state.pin.until")  # a jump has settled
    return tab.evaluate("""([text, pageNo]) => {
        const rows = pageNo === null ? [...state.views.values()] : [state.views.get(pageNo)];
        for (const view of rows) for (const el of view.words.querySelectorAll('.w')) {
            if (el.textContent.trim() === text) {
                el.scrollIntoView({block: 'center'});
                const r = el.getBoundingClientRect();
                return [r.left + r.width / 2, r.top + r.height / 2];
            }
        }
        return null;
    }""", [text, page_no])


def test_reader_has_only_continuous_scroll(page):
    assert page.evaluate("state.rows.size") == 12
    page.click("#view-btn")
    assert page.locator("#view-mode").count() == 0
    page.click("#drawer-close")


def test_side_menu_hidden_then_opens_and_closes(page):
    assert not page.locator("#sidebar").is_visible()
    page.click("#menu-btn")
    page.wait_for_selector("#sidebar.open")
    assert "из 12" in page.locator("#sidebar-books .book-info").first.text_content()
    page.keyboard.press("Escape")
    page.wait_for_function("!document.querySelector('#sidebar').classList.contains('open')")


def test_wheel_scrolls_pages_and_far_ones_leave_the_document(page):
    page.mouse.move(640, 400)  # the middle of the window, which is on the divider
    for _ in range(60):
        page.mouse.wheel(0, 900)
        time.sleep(0.03)
    page.wait_for_function("state.page >= 5", timeout=10000)
    time.sleep(0.5)
    mounted = page.evaluate("[...state.views.keys()]")
    current = page.evaluate("state.page")
    assert current in mounted and max(abs(p - current) for p in mounted) <= 5
    assert page.input_value("#page-number") == str(current + 1)
    assert f"/{current + 1}" in page.url


def test_keys_and_address_move_between_pages(page):
    page.evaluate("goTo(3)")
    page.wait_for_function("state.page === 3")
    page.keyboard.press("ArrowRight")
    page.wait_for_function("state.page === 4")
    page.keyboard.press("ArrowLeft")
    page.wait_for_function("state.page === 3")


def test_hover_on_original_highlights_translation(page):
    page.evaluate("goTo(1)")
    page.wait_for_function("state.views.get(1)?.tokenEls.size > 0", timeout=30000)
    x, y = word_box(page, "Sentence", 1)
    page.mouse.move(x, y)
    # First visit to the paragraph: links are made, and the mouse does not have to move.
    page.wait_for_selector(".t.hl", timeout=15000)
    assert page.locator(".w.hl").count() >= 1
    assert page.locator("#tip").is_visible() and page.locator("#tip").text_content().startswith("слово")
    assert page.locator(".para.current").count() == 1


def test_hover_on_translation_highlights_original(page):
    page.evaluate("goTo(1)")
    page.wait_for_function("state.views.get(1)?.tokenEls.size > 0", timeout=30000)
    page.wait_for_function("!state.pin || Date.now() > state.pin.until")
    box = page.evaluate("""() => {
        const view = state.views.get(1);
        const link = [...view.tokenLink.keys()][0];
        const el = view.tokenEls.get(link);
        el.scrollIntoView({block: 'center'});
        const r = el.getBoundingClientRect();
        return [r.left + r.width / 2, r.top + r.height / 2];
    }""")
    page.mouse.move(*box)
    page.wait_for_selector(".w.hl", timeout=5000)
    assert page.locator(".t.hl").count() >= 1


def drag_select(page, start, end):
    page.mouse.move(*start)
    page.mouse.down()
    page.mouse.move((start[0] + end[0]) / 2, (start[1] + end[1]) / 2, steps=4)
    page.mouse.move(*end, steps=4)
    page.mouse.up()
    page.wait_for_selector("#selbar", state="visible", timeout=3000)


def test_selection_on_original_goes_to_a_question(page):
    page.evaluate("goTo(2)")
    page.wait_for_function("state.views.get(2)?.wordEls.size > 0", timeout=30000)
    first = word_box(page, "Sentence", 2)
    page.mouse.move(5, 5)
    drag_select(page, first, (first[0] + 220, first[1]))
    assert "number 0 on page 2" in page.evaluate("state.selection.text")
    page.click("#sel-ask")
    page.wait_for_selector("#drawer textarea")
    assert "number 0" in page.locator("#drawer .quote").first.text_content()
    page.fill("#drawer textarea", "Что это значит?")
    page.click("#drawer form button[type=submit]")
    page.wait_for_function("document.querySelector('.answer')?.textContent.includes('Ответ на ваш вопрос')", timeout=20000)
    page.click("#drawer-close")


def test_selection_on_translation_goes_to_a_note(page):
    page.evaluate("goTo(2)")
    page.wait_for_function("state.views.get(2)?.tokenEls.size > 3", timeout=30000)
    page.wait_for_function("!state.pin || Date.now() > state.pin.until")
    start = page.evaluate("""() => {
        const els = [...state.views.get(2).tokenEls.values()];
        els[1].scrollIntoView({block: 'center'});
        const a = els[1].getBoundingClientRect(), b = els[3].getBoundingClientRect();
        return [a.left + 2, a.top + a.height / 2, b.right - 2, b.top + b.height / 2];
    }""")
    drag_select(page, start[:2], start[2:])
    assert "слово" in page.evaluate("state.selection.text")
    page.click("#sel-note")
    page.wait_for_selector("#drawer textarea")
    page.fill("#drawer form textarea", "Моя мысль")
    page.click("#drawer form button[type=submit]")
    page.wait_for_selector(".note-item")
    note = page.evaluate("state.notes.find(n => n.kind === 'note')")
    assert note["text"] == "Моя мысль" and "слово" in note["quote"] and note["page"] == 2
    page.click("#drawer-close")


def test_bookmark_chapters_and_notes_panel(page):
    page.evaluate("goTo(4)")
    page.wait_for_function("state.page === 4")
    page.click("#bookmark-btn")
    page.wait_for_function("document.querySelector('#bookmark-btn').textContent === '★'")
    page.click("#toc-btn")
    page.wait_for_selector(".toc-item")
    assert page.locator(".toc-item").count() == 3
    page.locator(".toc-item", has_text="Second part").click()
    page.wait_for_function("state.page === 5")
    assert page.locator("#bookmark-btn").text_content() == "☆"
    page.click("#notes-btn")
    page.locator(".link-btn", has_text="Закладка").click()
    page.wait_for_function("state.page === 4")
    page.click("#drawer-close")


def test_view_settings_apply_and_survive_reload(page):
    page.click("#view-btn")
    page.wait_for_selector("#view-align")
    page.select_option("#view-align", "justify")
    page.select_option("#view-swap", "true")
    page.evaluate("""() => { const e = $('view-fontSize'); e.value = 21; e.dispatchEvent(new Event('input', {bubbles: true}));
                             const i = $('view-indent'); i.value = 2; i.dispatchEvent(new Event('input', {bubbles: true})); }""")
    page.click("#drawer-close")
    page.wait_for_function("state.views.get(state.page)?.translation.querySelector('.para.prose:not(.heading)')", timeout=30000)
    current = page.evaluate("state.page")
    page.reload()
    page.wait_for_function(f"state.page === {current} && state.views.get({current})?.translation.querySelector('.para.prose:not(.heading)')", timeout=30000)
    styles = page.evaluate("""() => {
        const v = state.views.get(state.page);
        const s = getComputedStyle(v.translation.querySelector('.para.prose:not(.heading)'));
        return {size: s.fontSize, align: s.textAlign, indent: parseFloat(s.textIndent),
                originalOnRight: v.leftCell.getBoundingClientRect().left > v.rightCell.getBoundingClientRect().left};
    }""")
    assert styles["size"] == "21px" and styles["align"] == "justify" and styles["indent"] > 30 and styles["originalOnRight"]
    page.evaluate("setView({...DEFAULT_VIEW})")


def test_divider_can_be_dragged(page):
    box = page.locator("#divider").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + 200
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x - 200, y, steps=5)
    page.mouse.up()
    assert 25 < page.evaluate("view.leftPercent") < 40
    page.evaluate("setView({...DEFAULT_VIEW})")


def test_every_page_renders_while_scrolling_through(page):
    for n in range(12):
        page.evaluate(f"goTo({n})")
        page.wait_for_function(f"state.views.get({n})?.data", timeout=30000)
        assert page.evaluate(f"state.views.get({n}).wordEls.size") > 10


def test_jump_stays_on_its_page_while_others_load_around_it(page):
    """Rows above the target grow once loaded; the jump must still land on the target."""
    page.evaluate("""() => { for (const [n, row] of state.rows) if (!state.views.has(n)) row.style.minHeight = '200px'; }""")
    for target in (10, 2, 7):
        page.evaluate(f"goTo({target})")
        time.sleep(2)
        state = page.evaluate(f"""() => ({{
            page: state.page,
            top: state.rows.get({target}).getBoundingClientRect().top - $('scroller').getBoundingClientRect().top,
        }})""")
        assert state["page"] == target and abs(state["top"]) < 3


def test_wheel_right_after_a_jump_is_not_pulled_back(page):
    page.evaluate("goTo(3)")
    page.mouse.move(300, 400)
    page.mouse.wheel(0, 700)
    time.sleep(0.6)
    top = page.evaluate("state.rows.get(3).getBoundingClientRect().top - $('scroller').getBoundingClientRect().top")
    assert top < -300


def test_backup_and_log_panel(page):
    page.click("#view-btn")
    page.locator("button", has_text="Сделать копию сейчас").click()
    page.wait_for_function("document.querySelector('#backup-list').textContent.includes('Последняя')", timeout=10000)
    page.locator("button", has_text="Показать журнал").click()
    page.wait_for_function("document.querySelector('.log-view').textContent.length > 0")
    page.click("#drawer-close")


def test_original_only_book_has_one_centred_column_and_a_working_chat(page, app):
    _, _, original_path = app
    page.click("#home")
    page.set_input_files("#file", str(original_path))
    page.wait_for_selector("#mode-modal:not([hidden])")
    page.click('.mode-option[data-mode="original"]')
    page.wait_for_selector(".row .w", timeout=30000)

    assert page.evaluate("document.body.classList.contains('original-only')")
    assert not page.locator("#divider").is_visible()
    assert page.locator(".right-cell:visible").count() == 0
    assert page.locator(".t").count() == 0  # nothing is translated
    box = page.locator(".sheet").first.bounding_box()
    assert abs(box["x"] + box["width"] / 2 - 640) < 40  # one column, in the middle
    assert page.evaluate("state.views.get(0).complete === true")  # nothing to wait for

    page.click("#context-btn")
    page.wait_for_function("document.querySelector('#drawer-body')?.textContent.includes('Книга')")
    text = page.locator("#drawer-body").text_content()
    assert "Перевод всей книги" not in text and "Глоссарий" not in text
    page.click("#drawer-close")

    page.click("#ask-btn")
    page.fill("#drawer textarea", "О чём эта книга?")
    page.click("#drawer form button[type=submit]")
    page.wait_for_function("document.querySelector('.answer')?.textContent.includes('Ответ на ваш вопрос')", timeout=20000)
    page.click("#drawer-close")


def test_no_script_errors_in_all_of_the_above(page):
    assert page.errors == []

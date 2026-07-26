"""
gemini_web_bot.py
------------------
Tự động hóa việc gửi câu hỏi / nhận trả lời trên GIAO DIỆN WEB của Gemini
(https://gemini.google.com) mà KHÔNG dùng API chính thức.

Đặc điểm:
  1. Dùng Persistent User Data Directory  -> đăng nhập Google 1 lần, các lần
     sau giữ nguyên session (bỏ qua 2FA).
  2. Headless = False  -> có giao diện để giám sát & đăng nhập tay lần đầu.
  3. Anti-detection cơ bản: fake User-Agent, ẩn navigator.webdriver,
     patch một số thuộc tính đặc trưng của automation + playwright-stealth.
  4. Gõ phím mô phỏng người thật: delay ngẫu nhiên 50-150ms mỗi ký tự.

Cài đặt:
    pip install -r requirements.txt
    playwright install chromium

Chạy:
    python gemini_web_bot.py
"""

import os
import sys
import time
import random
import argparse

from playwright.sync_api import (
    sync_playwright,
    TimeoutError as PlaywrightTimeoutError,
)

# playwright-stealth là tùy chọn; nếu chưa cài vẫn chạy được (chỉ mất lớp
# ẩn danh nâng cao). Ta import "mềm" để không crash.
try:
    from playwright_stealth import stealth_sync
    _HAS_STEALTH = True
except Exception:  # pragma: no cover
    _HAS_STEALTH = False


# ---------------------------------------------------------------------------
# CẤU HÌNH
# ---------------------------------------------------------------------------

GEMINI_URL = "https://gemini.google.com/app"

# Thư mục lưu profile (cookie, localStorage, phiên đăng nhập...).
# Đặt cạnh file script để dễ quản lý; đổi tùy ý.
USER_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gemini_profile")

# User-Agent "thật" của một máy Windows/Chrome phổ biến.
# Nên đặt số phiên bản Chrome sát với bản Chromium mà Playwright dùng.
FAKE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

# ---- Selector của giao diện Gemini ----------------------------------------
# LƯU Ý: Google thay đổi DOM/CSS thường xuyên. Nếu bot không tìm thấy phần tử,
# hãy F12 -> Inspect ô nhập / nút gửi / khối trả lời rồi cập nhật lại đây.
# Mỗi mục là danh sách các "ứng viên" selector, thử lần lượt cho bền.
INPUT_SELECTORS = [
    'div.ql-editor[contenteditable="true"]',
    'rich-textarea div[contenteditable="true"]',
    'div[contenteditable="true"][role="textbox"]',
    'textarea',
]

SEND_BUTTON_SELECTORS = [
    'button[aria-label*="Send"]',
    'button[aria-label*="Gửi"]',
    'button.send-button',
    'button[mattooltip*="Send"]',
]

# Khối chứa các câu trả lời của model.
RESPONSE_SELECTORS = [
    "message-content .markdown",
    "message-content",
    ".model-response-text",
    ".response-container .markdown",
]


# ---------------------------------------------------------------------------
# HÀM TIỆN ÍCH
# ---------------------------------------------------------------------------

def _first_visible(page, selectors, timeout=15000):
    """Trả về locator đầu tiên (visible) khớp trong danh sách selectors."""
    deadline = time.time() + timeout / 1000.0
    last_err = None
    while time.time() < deadline:
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    return loc
            except Exception as e:  # locator lỗi tạm thời -> thử selector kế
                last_err = e
        time.sleep(0.3)
    raise PlaywrightTimeoutError(
        f"Không tìm thấy phần tử nào khớp: {selectors} ({last_err})"
    )


def human_type(locator, text, min_delay=0.05, max_delay=0.15):
    """
    Gõ 'text' vào 'locator' mô phỏng người thật:
    - click vào ô trước để đảm bảo focus.
    - gõ từng ký tự với delay ngẫu nhiên min_delay..max_delay giây (50-150ms).
    - thỉnh thoảng dừng lâu hơn một chút sau dấu cách (giả nhịp suy nghĩ).
    """
    locator.click()
    for ch in text:
        locator.type(ch, delay=0)  # delay tự quản ở dưới cho ngẫu nhiên hơn
        pause = random.uniform(min_delay, max_delay)
        # Ngẫu nhiên thêm quãng nghỉ "suy nghĩ" sau khoảng trắng.
        if ch == " " and random.random() < 0.15:
            pause += random.uniform(0.2, 0.5)
        time.sleep(pause)


def apply_anti_detection(context):
    """
    Tiêm script chống phát hiện automation vào MỌI trang trước khi trang load.
    Xử lý: navigator.webdriver, navigator.plugins, languages, window.chrome,
    và permissions.query.
    """
    stealth_js = """
    // Ẩn cờ webdriver
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });

    // Giả lập danh sách plugin
    Object.defineProperty(navigator, 'plugins', {
        get: () => [1, 2, 3, 4, 5],
    });

    // Ngôn ngữ
    Object.defineProperty(navigator, 'languages', {
        get: () => ['vi-VN', 'vi', 'en-US', 'en'],
    });

    // window.chrome giả
    window.chrome = window.chrome || { runtime: {} };

    // Vá permissions.query (một số fingerprint kiểm tra Notification)
    const originalQuery = window.navigator.permissions &&
        window.navigator.permissions.query;
    if (originalQuery) {
        window.navigator.permissions.query = (parameters) => (
            parameters.name === 'notifications'
                ? Promise.resolve({ state: Notification.permission })
                : originalQuery(parameters)
        );
    }
    """
    context.add_init_script(stealth_js)


# ---------------------------------------------------------------------------
# LỚP BOT
# ---------------------------------------------------------------------------

class GeminiWebBot:
    def __init__(self, user_data_dir=USER_DATA_DIR, headless=False):
        self.user_data_dir = user_data_dir
        self.headless = headless
        self._pw = None
        self.context = None
        self.page = None

    def start(self):
        os.makedirs(self.user_data_dir, exist_ok=True)
        self._pw = sync_playwright().start()

        # launch_persistent_context = dùng profile cố định trên đĩa.
        self.context = self._pw.chromium.launch_persistent_context(
            user_data_dir=self.user_data_dir,
            headless=self.headless,
            user_agent=FAKE_USER_AGENT,
            viewport={"width": 1280, "height": 800},
            locale="vi-VN",
            timezone_id="Asia/Ho_Chi_Minh",
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
                "--start-maximized",
            ],
            # Bỏ các "dấu vết" mà Playwright thêm vào để lộ automation.
            ignore_default_args=["--enable-automation"],
        )

        apply_anti_detection(self.context)

        self.page = (
            self.context.pages[0]
            if self.context.pages
            else self.context.new_page()
        )

        if _HAS_STEALTH:
            try:
                stealth_sync(self.page)
            except Exception as e:
                print(f"[!] stealth_sync bỏ qua: {e}")

        self.page.goto(GEMINI_URL, wait_until="domcontentloaded")
        return self

    def ensure_logged_in(self, wait_seconds=180):
        """
        Kiểm tra đã đăng nhập chưa (bằng cách chờ ô nhập xuất hiện).
        Nếu chưa, dừng lại để bạn đăng nhập TAY trong cửa sổ trình duyệt.
        """
        try:
            _first_visible(self.page, INPUT_SELECTORS, timeout=8000)
            print("[+] Đã đăng nhập sẵn (tìm thấy ô nhập).")
            return True
        except PlaywrightTimeoutError:
            pass

        print("\n" + "=" * 60)
        print("  CHƯA ĐĂNG NHẬP.")
        print("  -> Hãy đăng nhập tài khoản Google TRONG CỬA SỔ trình duyệt.")
        print(f"  -> Bot sẽ chờ tối đa {wait_seconds}s cho tới khi thấy ô nhập.")
        print("=" * 60 + "\n")

        try:
            _first_visible(self.page, INPUT_SELECTORS, timeout=wait_seconds * 1000)
            print("[+] Đăng nhập thành công. Session đã được lưu vào profile.")
            return True
        except PlaywrightTimeoutError:
            print("[x] Hết thời gian chờ đăng nhập.")
            return False

    def ask(self, prompt, response_timeout=90):
        """Gửi 1 câu hỏi và trả về text câu trả lời mới nhất."""
        input_box = _first_visible(self.page, INPUT_SELECTORS, timeout=20000)

        # Đếm số câu trả lời hiện có để biết câu trả lời MỚI khi nó xuất hiện.
        prev_count = self.page.locator(RESPONSE_SELECTORS[0]).count() \
            if self.page.locator(RESPONSE_SELECTORS[0]).count() else 0

        human_type(input_box, prompt)
        time.sleep(random.uniform(0.3, 0.8))  # nghỉ nhẹ như người thật

        # Gửi: ưu tiên bấm nút, fallback là Enter.
        try:
            btn = _first_visible(self.page, SEND_BUTTON_SELECTORS, timeout=5000)
            btn.click()
        except PlaywrightTimeoutError:
            input_box.press("Enter")

        return self._wait_for_answer(prev_count, response_timeout)

    def _wait_for_answer(self, prev_count, timeout):
        """
        Chờ câu trả lời mới. Coi là "xong" khi text ngừng tăng độ dài
        trong vài chu kỳ liên tiếp (heuristic phát hiện streaming kết thúc).
        """
        deadline = time.time() + timeout
        resp_sel = None

        # Tìm selector khối trả lời đang dùng được.
        while time.time() < deadline and resp_sel is None:
            for sel in RESPONSE_SELECTORS:
                if self.page.locator(sel).count() > prev_count:
                    resp_sel = sel
                    break
            time.sleep(0.5)

        if resp_sel is None:
            raise PlaywrightTimeoutError("Không thấy khối trả lời mới xuất hiện.")

        last_text = ""
        stable = 0
        while time.time() < deadline:
            answer = self.page.locator(resp_sel).last
            try:
                text = answer.inner_text()
            except Exception:
                text = ""
            if text == last_text and len(text) > 0:
                stable += 1
                if stable >= 4:  # ~2s không đổi -> coi như đã trả lời xong
                    break
            else:
                stable = 0
                last_text = text
            time.sleep(0.5)

        return last_text.strip()

    def close(self):
        try:
            if self.context:
                self.context.close()
        finally:
            if self._pw:
                self._pw.stop()


# ---------------------------------------------------------------------------
# CHẠY DEMO
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Gemini Web Bot (không dùng API)")
    parser.add_argument("--headless", action="store_true",
                        help="Chạy ẩn (mặc định hiện giao diện).")
    parser.add_argument("-q", "--question", default=None,
                        help="Câu hỏi gửi 1 lần rồi thoát.")
    args = parser.parse_args()

    bot = GeminiWebBot(headless=args.headless).start()
    try:
        if not bot.ensure_logged_in():
            print("Không thể tiếp tục vì chưa đăng nhập.")
            return

        if args.question:
            print("\n>>> Hỏi:", args.question)
            print("<<< Trả lời:\n", bot.ask(args.question))
        else:
            # Chế độ hội thoại tương tác qua terminal.
            print("\nNhập câu hỏi (gõ 'exit' để thoát):")
            while True:
                try:
                    q = input("Bạn > ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                if q.lower() in {"exit", "quit", "thoat"}:
                    break
                if not q:
                    continue
                print("Gemini > ", bot.ask(q), "\n")
    finally:
        bot.close()


if __name__ == "__main__":
    main()

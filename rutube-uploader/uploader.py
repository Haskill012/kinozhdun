import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from playwright.sync_api import sync_playwright


DATA = Path("/data")
PROFILE = DATA / "profile"
STATE_FILE = DATA / "state.json"
SCREENSHOT = DATA / "login.png"
SHORTS = Path("/shorts")
STUDIO_URL = os.getenv("RUTUBE_STUDIO_URL", "https://studio.rutube.ru/uploader/")
SCAN_SECONDS = int(os.getenv("RUTUBE_SCAN_SECONDS", "180"))


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"initialized": False, "files": {}}


def save_state(state):
    temp = STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(STATE_FILE)


def final_videos():
    return sorted(
        (p for p in SHORTS.glob("*.mp4") if p.is_file() and p.stat().st_size > 100_000),
        key=lambda p: p.stat().st_mtime,
    )


def metadata(path):
    match = re.match(r"^(movie|tv)_(\d+)_\d+_", path.stem)
    info = {
        "media_type": match.group(1) if match else None,
        "tmdb_id": int(match.group(2)) if match else None,
        "title": "",
        "network": "",
    }
    database = Path("/kino-data/kinozhdun.db")
    if match and database.exists():
        try:
            connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
            row = connection.execute(
                "SELECT title, network FROM channel_posts WHERE media_type=? AND tmdb_id=? ORDER BY id DESC LIMIT 1",
                (match.group(1), int(match.group(2))),
            ).fetchone()
            connection.close()
            if row:
                info["title"], info["network"] = row[0] or "", row[1] or ""
        except sqlite3.Error:
            pass
    if not info["title"]:
        info["title"] = re.sub(r"^(movie|tv)_\d+_\d+_", "", path.stem) or "Новая премьера"
    return info


def video_text(path):
    info = metadata(path)
    title = info["title"].strip()
    kind = "сериал" if info["media_type"] == "tv" else "фильм"
    if info["media_type"] and info["tmdb_id"]:
        link = f"https://kinojdun.ru/title/{info['media_type']}/{info['tmdb_id']}?from=rutube-shorts"
    else:
        link = "https://kinojdun.ru/?from=rutube-shorts"
    tag = re.sub(r"[^0-9A-Za-zА-Яа-яЁё]", "", title)[:35]
    description = (
        f"🍿 {title} — дата выхода и трейлер.\n\n"
        f"Следить за выходом: {link}\n"
        f"Telegram: https://t.me/kinojdun_bot\n"
        f"ВКонтакте: https://vk.com/kinojdun\n\n"
        f"#shorts #кинождун #премьера #{'сериалы' if kind == 'сериал' else 'кино'}"
        + (f" #{tag}" if tag else "")
    )
    return f"{title} — дата выхода | КиноЖдун"[:100], description[:5000]


def browser_context(playwright):
    PROFILE.mkdir(parents=True, exist_ok=True)
    context = playwright.chromium.launch_persistent_context(
        str(PROFILE), headless=True, locale="ru-RU", timezone_id="Europe/Moscow",
        viewport={"width": 1440, "height": 1000},
        args=["--no-sandbox", "--disable-dev-shm-usage"],
    )
    cookies_file = DATA / "cookies.json"
    if cookies_file.exists():
        raw_cookies = json.loads(cookies_file.read_text(encoding="utf-8"))
        source_cookies = raw_cookies.get("value", raw_cookies) if isinstance(raw_cookies, dict) else raw_cookies
        cookies = []
        for cookie in source_cookies:
            if "rutube.ru" not in str(cookie.get("domain", "")):
                continue
            item = {
                "name": cookie["name"], "value": cookie["value"],
                "domain": cookie["domain"], "path": cookie.get("path", "/"),
                "httpOnly": bool(cookie.get("httpOnly", False)),
                "secure": bool(cookie.get("secure", False)),
                "sameSite": cookie.get("sameSite", "Lax") if cookie.get("sameSite") in {"Strict", "Lax", "None"} else "Lax",
            }
            expiry = cookie.get("expires", cookie.get("expiry", -1))
            item["expires"] = float(expiry) if expiry and float(expiry) > 0 else -1
            cookies.append(item)
        context.add_cookies(cookies)
    return context


def studio_page(context):
    page = context.pages[0] if context.pages else context.new_page()
    page.goto(STUDIO_URL, wait_until="domcontentloaded", timeout=60_000)
    page.wait_for_timeout(3_000)
    return page


def is_authorized(page):
    if any(part in page.url.lower() for part in ("/login", "passport", "id.rutube")):
        return False
    file_input = page.locator('input[type="file"]')
    return bool(file_input.count() or "studio.rutube.ru/uploader" in page.url and "Войти" not in page.locator("body").inner_text()[:1000])


def login(timeout, identifier=""):
    DATA.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        context = browser_context(playwright)
        page = studio_page(context)
        if is_authorized(page):
            print("AUTHORIZED", flush=True)
            context.close()
            return 0
        if identifier:
            login_field = first_visible([
                page.get_by_label(re.compile(r"телефон|почт", re.I)),
                page.get_by_placeholder(re.compile(r"телефон|почт", re.I)),
                page.locator('input[type="text"], input[type="tel"], input[type="email"]'),
            ])
            if not login_field:
                raise RuntimeError("login_field_not_found")
            login_field.fill(identifier)
            submit = first_visible([
                page.get_by_role("button", name=re.compile(r"продолжить|войти|получить код", re.I)),
                page.locator('button[type="submit"]'),
            ])
            if not submit:
                raise RuntimeError("login_submit_not_found")
            submit.click()
            page.wait_for_timeout(3_000)
        page.screenshot(path=str(SCREENSHOT), full_page=False)
        print(f"LOGIN_READY {SCREENSHOT}", flush=True)
        deadline = time.time() + timeout
        while time.time() < deadline:
            page.wait_for_timeout(2_000)
            captcha_file = DATA / "captcha-text.txt"
            if captcha_file.exists():
                captcha_text = captcha_file.read_text(encoding="utf-8").strip()
                captcha_field = None
                captcha_scope = None
                for frame in reversed(page.frames):
                    field = first_visible([
                        frame.get_by_placeholder(re.compile(r"строчные|прописные|текст с картинки", re.I)),
                        frame.locator('input[type="text"]'),
                    ])
                    if field:
                        captcha_field, captcha_scope = field, frame
                        break
                if captcha_text and captcha_field:
                    captcha_field.fill(captcha_text)
                    captcha_file.unlink(missing_ok=True)
                    send = first_visible([
                        captcha_scope.get_by_role("button", name=re.compile(r"отправить", re.I)),
                        page.get_by_role("button", name=re.compile(r"отправить", re.I)),
                    ])
                    if send:
                        send.click()
                        page.wait_for_timeout(3_000)
            code_file = DATA / "auth-code.txt"
            if code_file.exists():
                code = re.sub(r"\D", "", code_file.read_text(encoding="utf-8"))
                code_field = first_visible([
                    page.get_by_label(re.compile(r"код", re.I)),
                    page.get_by_placeholder(re.compile(r"код", re.I)),
                    page.locator('input[inputmode="numeric"], input[type="number"]'),
                ])
                if code and code_field:
                    code_field.fill(code)
                    code_file.unlink(missing_ok=True)
                    submit = first_visible([
                        page.get_by_role("button", name=re.compile(r"продолжить|войти|подтвердить", re.I)),
                        page.locator('button[type="submit"]'),
                    ])
                    if submit:
                        submit.click()
                        page.wait_for_timeout(3_000)
            page.screenshot(path=str(SCREENSHOT), full_page=False)
            if is_authorized(page):
                page.goto(STUDIO_URL, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(2_000)
                if is_authorized(page):
                    print("AUTHORIZED", flush=True)
                    context.close()
                    return 0
        context.close()
    print("AUTH_TIMEOUT", flush=True)
    return 2


def first_visible(locators):
    for locator in locators:
        try:
            if locator.count() and locator.first.is_visible():
                return locator.first
        except Exception:
            continue
    return None


def fill_field(page, names, value, fallback):
    deadline = time.time() + 180
    field = None
    while not field and time.time() < deadline:
        candidates = []
        for name in names:
            pattern = re.compile(name, re.I)
            candidates.extend([page.get_by_label(pattern), page.get_by_placeholder(pattern)])
        candidates.extend([
            page.locator(fallback),
            page.locator('[contenteditable="true"]').filter(has=page.locator('text=' + names[0])),
        ])
        field = first_visible(candidates)
        if not field:
            page.wait_for_timeout(2_000)
    if not field:
        page.screenshot(path=str(DATA / "field-error.png"), full_page=False)
        print("FIELD_ERROR_TEXT", re.sub(r"\s+", " ", page.locator("body").inner_text())[-3500:], flush=True)
        print("FIELD_ERROR_CONTROLS", page.locator('input,textarea,[contenteditable="true"]').evaluate_all(
            "els => els.map(e => ({tag:e.tagName,type:e.type,name:e.name,placeholder:e.placeholder,value:e.value,visible:!!e.offsetParent}))"
        ), flush=True)
        raise RuntimeError(f"field_not_found:{names[0]}")
    field.fill(value)


def set_dropdown_value(page, labels, current_values, target):
    candidates = []
    for label in labels:
        candidates.append(page.get_by_label(re.compile(label, re.I)))
    for current in current_values:
        candidates.append(page.get_by_text(re.compile(rf"^{current}$", re.I), exact=True))
    control = first_visible(candidates)
    if not control:
        raise RuntimeError(f"dropdown_not_found:{target}")
    try:
        control.click()
    except Exception:
        control.click(force=True)
    option = page.get_by_text(re.compile(rf"^{re.escape(target)}$", re.I), exact=True).last
    option.wait_for(state="visible", timeout=10_000)
    option.click()


def upload_video(path):
    with sync_playwright() as playwright:
        context = browser_context(playwright)
        page = studio_page(context)
        if not is_authorized(page):
            page.screenshot(path=str(SCREENSHOT), full_page=False)
            context.close()
            raise RuntimeError("authorization_required")

        file_input = page.locator('input[type="file"]')
        file_input.first.wait_for(state="attached", timeout=30_000)
        file_input.first.set_input_files(str(path))
        title, description = video_text(path)
        fill_field(page, [r"назван"], title, 'input[name*="title" i]')
        fill_field(page, [r"описан"], description, 'textarea[name*="description" i]')

        set_dropdown_value(
            page,
            labels=[r"^Доступ$"],
            current_values=[r"Только по ссылке", r"Для всех", r"Приватное"],
            target="Для всех",
        )

        publish = first_visible([
            page.get_by_role("button", name=re.compile(r"^(Опубликовать|Сохранить и опубликовать)$", re.I)),
            page.locator('button[type="submit"]'),
        ])
        if not publish:
            raise RuntimeError("publish_button_not_found")
        deadline = time.time() + 900
        while publish.is_disabled() and time.time() < deadline:
            page.wait_for_timeout(2_000)
        if publish.is_disabled():
            raise RuntimeError("upload_not_ready")
        publish.click()
        page.wait_for_timeout(5_000)

        success = first_visible([
            page.get_by_text(re.compile(r"(успешно|опубликован|отправлен на модерацию|видео загружено)", re.I)),
            page.get_by_role("link", name=re.compile(r"перейти к видео", re.I)),
        ])
        if not success and "/uploader" in page.url:
            page.screenshot(path=str(DATA / "publish-error.png"), full_page=False)
            raise RuntimeError("publication_not_confirmed")
        print(f"PUBLISHED_CONFIRMED {path.name}", flush=True)
        context.close()


def edit_test_video():
    filename_title = re.compile(r"tv_288672_1_Гордостьипредубеждение", re.I)
    video_path = SHORTS / "tv_288672_1_Гордостьипредубеждение.mp4"
    title, description = video_text(video_path)
    with sync_playwright() as playwright:
        context = browser_context(playwright)
        page = studio_page(context)
        page.goto("https://studio.rutube.ru/videos", wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(3_000)
        page.get_by_text(filename_title, exact=True).first.click()
        fill_field(page, [r"назван"], title, 'input[name*="title" i]')
        fill_field(page, [r"описан"], description, 'textarea[name*="description" i]')

        set_dropdown_value(
            page,
            labels=[r"^Доступ$"],
            current_values=[r"Только по ссылке", r"Для всех", r"Приватное"],
            target="Для всех",
        )
        save = page.get_by_role("button", name="Сохранить", exact=True)
        save.wait_for(state="visible", timeout=10_000)
        save.click()
        page.wait_for_timeout(3_000)
        print("UPDATED_TITLE", title, flush=True)
        print("UPDATED_ACCESS public", flush=True)
        context.close()


def verify_test_video():
    expected_title = "Гордость и предубеждение — дата выхода | КиноЖдун"
    with sync_playwright() as playwright:
        context = browser_context(playwright)
        page = studio_page(context)
        page.goto("https://studio.rutube.ru/videos", wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(3_000)
        page.get_by_text(expected_title, exact=True).first.click()
        page.wait_for_timeout(2_000)
        title_field = first_visible([
            page.get_by_label(re.compile(r"назван", re.I)),
            page.locator('input[name*="title" i]'),
        ])
        description_field = first_visible([
            page.get_by_label(re.compile(r"описан", re.I)),
            page.locator('textarea[name*="description" i]'),
        ])
        access_public = page.get_by_text("Для всех", exact=True)
        print("VERIFY_TITLE", title_field.input_value() if title_field else "missing", flush=True)
        print("VERIFY_DESCRIPTION", len(description_field.input_value()) if description_field else 0, flush=True)
        print("VERIFY_PUBLIC", bool(access_public.count() and access_public.first.is_visible()), flush=True)
        context.close()


def probe():
    DATA.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        context = browser_context(playwright)
        page = studio_page(context)
        page.screenshot(path=str(DATA / "probe.png"), full_page=False)
        print("AUTHORIZED", is_authorized(page), flush=True)
        print("URL", page.url, flush=True)
        print("TEXT", re.sub(r"\s+", " ", page.locator("body").inner_text())[:2500], flush=True)
        context.close()


def inspect_videos():
    with sync_playwright() as playwright:
        context = browser_context(playwright)
        page = studio_page(context)
        page.goto("https://studio.rutube.ru/videos", wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(3_000)
        links = page.locator('a[href]').evaluate_all(
            "els => els.map(e => ({text:(e.innerText||'').trim(),href:e.href})).filter(x => x.href.includes('/video'))"
        )
        print("VIDEO_LINKS", json.dumps(links, ensure_ascii=False), flush=True)
        rows = page.get_by_text(re.compile(r"tv_288672_1_Гордостьипредубеждение", re.I), exact=True).evaluate_all(
            "els => els.map(e => e.parentElement?.parentElement?.parentElement?.outerHTML.slice(0,3000))"
        )
        print("VIDEO_ROWS", json.dumps(rows, ensure_ascii=False), flush=True)
        title_links = page.get_by_text(re.compile(r"tv_288672_1_Гордостьипредубеждение", re.I), exact=True).evaluate_all(
            "els => els.map(e => e.closest('a')?.href || e.parentElement?.querySelector('a')?.href || '')"
        )
        print("TITLE_LINKS", json.dumps(title_links, ensure_ascii=False), flush=True)
        row_buttons = page.get_by_text(re.compile(r"tv_288672_1_Гордостьипредубеждение", re.I), exact=True).evaluate_all(
            "els => els.map(e => {let p=e; for(let i=0;i<7&&p;i++,p=p.parentElement){let b=[...p.querySelectorAll('button')]; if(b.length)return b.map(x=>({text:x.innerText,aria:x.getAttribute('aria-label'),html:x.outerHTML.slice(0,500)}));} return [];})"
        )
        print("ROW_BUTTONS", json.dumps(row_buttons, ensure_ascii=False), flush=True)
        titles = page.get_by_text(re.compile(r"tv_288672_1_Гордостьипредубеждение", re.I), exact=True)
        if titles.count() > 1:
            card = titles.last.locator("xpath=ancestor::*[.//button[@data-testid='desktop-dropdown']][1]")
            card.locator("button[data-testid='desktop-dropdown']").click()
            page.wait_for_timeout(500)
            print("MENU_TEXT", re.sub(r"\s+", " ", page.locator("body").inner_text())[-1200:], flush=True)
        context.close()


def dedupe_test_video():
    pattern = re.compile(r"tv_288672_1_Гордостьипредубеждение", re.I)
    with sync_playwright() as playwright:
        context = browser_context(playwright)
        page = studio_page(context)
        page.goto("https://studio.rutube.ru/videos", wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(3_000)
        while page.get_by_text(pattern, exact=True).count() > 1:
            titles = page.get_by_text(pattern, exact=True)
            card = titles.last.locator("xpath=ancestor::*[.//button[@data-testid='desktop-dropdown']][1]")
            card.locator("button[data-testid='desktop-dropdown']").click()
            page.get_by_text("Удалить", exact=True).last.click()
            confirm = page.get_by_role("button", name="Удалить", exact=True)
            confirm.last.wait_for(state="visible", timeout=10_000)
            confirm.last.click()
            page.wait_for_timeout(2_000)
        print("TEST_VIDEO_COUNT", page.get_by_text(pattern, exact=True).count(), flush=True)
        context.close()


def edit_video(filename):
    path = SHORTS / filename
    pattern = re.compile(re.escape(path.stem), re.I)
    title, description = video_text(path)
    with sync_playwright() as playwright:
        context = browser_context(playwright)
        page = studio_page(context)
        page.goto("https://studio.rutube.ru/videos", wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(3_000)
        cards = page.get_by_text(pattern, exact=True)
        if not cards.count():
            raise RuntimeError(f"video_card_not_found:{path.stem}")
        cards.first.click()
        fill_field(page, [r"назван"], title, 'input[name*="title" i]')
        fill_field(page, [r"описан"], description, 'textarea[name*="description" i]')
        set_dropdown_value(
            page,
            labels=[r"^Доступ$"],
            current_values=[r"Только по ссылке", r"Для всех", r"Приватное"],
            target="Для всех",
        )
        save = page.get_by_role("button", name="Сохранить", exact=True)
        save.wait_for(state="visible", timeout=10_000)
        save.click()
        page.wait_for_timeout(3_000)
        print("UPDATED_VIDEO", title, flush=True)
        context.close()


def delete_filename_duplicates(filename):
    pattern = re.compile(re.escape(Path(filename).stem), re.I)
    deleted = 0
    with sync_playwright() as playwright:
        context = browser_context(playwright)
        page = studio_page(context)
        page.goto("https://studio.rutube.ru/videos", wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(3_000)
        while page.get_by_text(pattern, exact=True).count():
            titles = page.get_by_text(pattern, exact=True)
            card = titles.last.locator("xpath=ancestor::*[.//button[@data-testid='desktop-dropdown']][1]")
            card.locator("button[data-testid='desktop-dropdown']").click()
            page.get_by_text("Удалить", exact=True).last.click()
            confirm = page.get_by_role("button", name="Удалить", exact=True)
            confirm.last.wait_for(state="visible", timeout=10_000)
            confirm.last.click()
            deleted += 1
            page.wait_for_timeout(2_000)
        print("DELETED_DUPLICATES", deleted, flush=True)
        context.close()


def verify_video(filename):
    path = SHORTS / filename
    expected_title, expected_description = video_text(path)
    with sync_playwright() as playwright:
        context = browser_context(playwright)
        page = studio_page(context)
        page.goto("https://studio.rutube.ru/videos", wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(3_000)
        correct = page.get_by_text(expected_title, exact=True)
        old = page.get_by_text(re.compile(re.escape(path.stem), re.I), exact=True)
        if correct.count() != 1:
            raise RuntimeError(f"correct_video_count:{correct.count()}")
        correct.first.click()
        page.wait_for_timeout(1_500)
        description_field = first_visible([
            page.get_by_label(re.compile(r"описан", re.I)),
            page.locator('textarea[name*="description" i]'),
        ])
        access_public = page.get_by_text("Для всех", exact=True)
        actual_description = description_field.input_value() if description_field else ""
        print("VERIFY_CORRECT_COUNT", correct.count(), flush=True)
        print("VERIFY_OLD_COUNT", old.count(), flush=True)
        print("VERIFY_DESCRIPTION", actual_description == expected_description, len(actual_description), flush=True)
        print("VERIFY_PUBLIC", bool(access_public.count() and access_public.first.is_visible()), flush=True)
        context.close()


def watch(once=False):
    DATA.mkdir(parents=True, exist_ok=True)
    while True:
        state = load_state()
        videos = final_videos()
        if not state["initialized"]:
            for path in videos:
                state["files"][path.name] = {"status": "baseline", "mtime": path.stat().st_mtime}
            state["initialized"] = True
            save_state(state)
            print(f"BASELINE {len(videos)}", flush=True)
        else:
            for path in videos:
                record = state["files"].get(path.name)
                if record:
                    continue
                try:
                    state["files"][path.name] = {
                        "status": "attempting", "mtime": path.stat().st_mtime,
                        "attempted_at": time.time(),
                    }
                    save_state(state)
                    upload_video(path)
                    state["files"][path.name] = {"status": "published", "mtime": path.stat().st_mtime}
                    print(f"PUBLISHED {path.name}", flush=True)
                except Exception as exc:
                    state["files"][path.name] = {
                        "status": "error", "mtime": path.stat().st_mtime,
                        "error": type(exc).__name__ + ":" + str(exc), "attempted_at": time.time(),
                    }
                    print(f"ERROR_NO_RETRY {path.name} {exc}", flush=True)
                save_state(state)
        if once:
            return
        time.sleep(SCAN_SECONDS)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    login_parser = commands.add_parser("login")
    login_parser.add_argument("--timeout", type=int, default=900)
    login_parser.add_argument("--identifier", default="")
    commands.add_parser("watch")
    commands.add_parser("once")
    commands.add_parser("probe")
    commands.add_parser("videos")
    commands.add_parser("dedupe-test")
    commands.add_parser("edit-test")
    commands.add_parser("verify-test")
    edit_parser = commands.add_parser("edit-video")
    edit_parser.add_argument("filename")
    dedupe_parser = commands.add_parser("delete-filename-duplicates")
    dedupe_parser.add_argument("filename")
    verify_parser = commands.add_parser("verify-video")
    verify_parser.add_argument("filename")
    publish_parser = commands.add_parser("publish")
    publish_parser.add_argument("filename")
    args = parser.parse_args()
    if args.command == "login":
        return login(args.timeout, args.identifier)
    if args.command == "probe":
        probe()
        return 0
    if args.command == "videos":
        inspect_videos()
        return 0
    if args.command == "dedupe-test":
        dedupe_test_video()
        return 0
    if args.command == "edit-test":
        edit_test_video()
        return 0
    if args.command == "verify-test":
        verify_test_video()
        return 0
    if args.command == "edit-video":
        edit_video(args.filename)
        return 0
    if args.command == "delete-filename-duplicates":
        delete_filename_duplicates(args.filename)
        return 0
    if args.command == "verify-video":
        verify_video(args.filename)
        return 0
    if args.command == "publish":
        path = SHORTS / args.filename
        if not path.exists():
            raise FileNotFoundError(path)
        upload_video(path)
        state = load_state()
        state["files"][path.name] = {"status": "published", "mtime": path.stat().st_mtime}
        save_state(state)
        return 0
    watch(once=args.command == "once")
    return 0


if __name__ == "__main__":
    sys.exit(main())

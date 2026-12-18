"""Offline local preview of the same bundled page as the queue worker."""
from pathlib import Path
from playwright.sync_api import sync_playwright
import math
import sys


def capture(path, title, series, seconds=7.65):
    path.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as api:
        browser = api.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width":394, "height":570}, device_scale_factor=2.4,
                                offline=True)
        page.goto((Path(__file__).resolve().parents[1]/"scenora/index.html").as_uri())
        page.evaluate("document.fonts.ready")
        for i in range(math.ceil(seconds*30)):
            page.evaluate("args => window.paint(...args)", [i*1000/30, title, series])
            page.screenshot(path=path/f"{i:03d}.png", omit_background=True)
        browser.close()


if __name__ == "__main__":
    capture(Path(sys.argv[1]), sys.argv[2], sys.argv[3] == "tv")

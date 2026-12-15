"""把本地工作台页面录成 GIF（小红书/公众号配图用）。

用法：
    python scripts/ui_gif.py --base http://127.0.0.1:8502 --out output/posts/gifs

依赖：playwright（msedge）+ Pillow。脚本只做截图与拼接，不改动应用。
"""

from __future__ import annotations

import argparse
import io
import sys
import time
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

PAGES = (
    ("01_首页.gif", None, None, 14),
    ("02_选股与回测.gif", "选股与回测", "高级设置", 18),
    ("03_混合组合.gif", "混合组合", None, 14),
    ("04_定期追踪.gif", "定期追踪", None, 12),
)

SCROLL_JS = """
(y) => {
  const nodes = [
    document.querySelector('[data-testid="stMain"]'),
    document.querySelector('section.main'),
    document.scrollingElement,
  ].filter(Boolean);
  let target = null;
  let best = 0;
  for (const node of nodes) {
    const span = node.scrollHeight - node.clientHeight;
    if (span > best) { best = span; target = node; }
  }
  if (target) { target.scrollTop = y; }
  return best;
}
"""


def capture(page, frames: int, width: int) -> list[Image.Image]:
    page.evaluate(SCROLL_JS, 0)
    time.sleep(1.5)
    max_scroll = int(page.evaluate(SCROLL_JS, 0) or 0)
    viewport = page.viewport_size or {"width": width, "height": 900}
    shots: list[Image.Image] = []
    for index in range(frames):
        y = int(max_scroll * index / max(1, frames - 1))
        page.evaluate(SCROLL_JS, y)
        time.sleep(0.4)
        raw = page.screenshot(type="png")
        image = Image.open(io.BytesIO(raw)).convert("RGB")
        if image.width > width:
            ratio = width / image.width
            image = image.resize((width, int(image.height * ratio)), Image.LANCZOS)
        shots.append(image)
    print(f"[scroll] 可滚动高度 {max_scroll}px，{len(shots)} 帧")
    return shots


def save_gif(shots: list[Image.Image], path: Path) -> None:
    if not shots:
        return
    palette = [frame.quantize(colors=96, method=Image.MEDIANCUT) for frame in shots]
    palette[0].save(
        path,
        save_all=True,
        append_images=palette[1:],
        duration=130,
        loop=0,
        optimize=True,
        disposal=2,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="录制工作台页面为 GIF")
    parser.add_argument("--base", default="http://127.0.0.1:8502")
    parser.add_argument("--out", default="output/posts/gifs")
    parser.add_argument("--width", type=int, default=960)
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as runtime:
        try:
            browser = runtime.chromium.launch(channel="msedge", headless=True)
        except Exception:
            browser = runtime.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            device_scale_factor=2,
            locale="zh-CN",
        )
        page = context.new_page()
        page.goto(args.base, wait_until="networkidle", timeout=90_000)
        time.sleep(7)
        sidebar = page.locator('[data-testid="stSidebar"]')
        for name, title, action, frames in PAGES:
            print(f"[capture] {name} · {frames} 帧")
            try:
                if title:
                    link = sidebar.get_by_role("link", name=title, exact=True)
                    if link.count() == 0:
                        link = sidebar.get_by_role("link", name=title)
                    link.first.click()
                    time.sleep(7)
                if action:
                    trigger = page.get_by_text(action, exact=False)
                    if trigger.count() > 0:
                        trigger.first.click()
                        time.sleep(3)
                shots = capture(page, frames, args.width)
            except Exception as exc:  # noqa: BLE001 - 单页失败不影响其余页面
                print(f"[skip] {name}: {exc}")
                continue
            target = out_dir / name
            save_gif(shots, target)
            size_mb = target.stat().st_size / 1024 / 1024
            print(f"[ok] {target} · {size_mb:.1f} MB")
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

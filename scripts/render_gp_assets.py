import argparse
import http.server
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8")

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/mnt/c/Program Files/Google/Chrome/Application/chrome.exe",  # WSL: Windows fonts
    "/mnt/c/Program Files (x86)/Google/Chrome/Application/chrome.exe",
    "/usr/bin/google-chrome",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


WSL_PROFILE = None


def find_chrome() -> str:
    for c in CHROME_CANDIDATES:
        if os.path.exists(c):
            return c
    return "chrome"


def wsl_path(flag: str, path: str) -> str:
    return subprocess.check_output(["wslpath", flag, path], text=True).strip()


def wsl_profile_dir() -> str:
    """Windows Chrome cannot keep its profile on the WSL disk."""
    temp = subprocess.check_output(["cmd.exe", "/c", "echo %TEMP%"], text=True, cwd="/mnt/c", stderr=subprocess.DEVNULL)
    return temp.strip() + f"\\marketing-tools-{os.getpid()}"


def is_landscape(png: Path) -> bool:
    if not png.exists():
        return False
    with png.open("rb") as f:
        width, height = struct.unpack(">II", f.read(24)[16:])
    return width > height


def capture(chrome_path: str, url: str, out_path: Path, width: int, height: int, project_root: Path):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.unlink(missing_ok=True)
    wsl = chrome_path.startswith("/mnt/")
    target = wsl_path("-w", str(out_path.parent)) + "\\" + out_path.name if wsl else str(out_path)
    cmd = [
        chrome_path,
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--force-device-scale-factor=1",
        f"--window-size={width},{height}",
        "--virtual-time-budget=5000",
        f"--screenshot={target}",
    ]
    if wsl:
        cmd.append(f"--user-data-dir={WSL_PROFILE}")
    # Chrome can exit without saving on its first start.
    for _ in range(3):
        subprocess.run(cmd + [url], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd="/mnt/c" if wsl else None)
        if out_path.exists():
            break
    else:
        raise RuntimeError(f"Chrome did not save {out_path}")
    print(f"Captured {out_path.relative_to(project_root)} ({width}x{height})")


def render_all(project_root_str: str, only_screens=None, only_langs=None, only_devices=None):
    global WSL_PROFILE
    project_root = Path(project_root_str).resolve()
    os.chdir(project_root)

    config_path = project_root / "tools" / "assets-config.json"
    if not config_path.exists():
        config_path = project_root / "assets-config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))

    extracted_root = project_root / "store-assets" / "extracted"
    chrome_path = find_chrome()
    if chrome_path.startswith("/mnt/"):
        WSL_PROFILE = wsl_profile_dir()
    only_set = set(only_screens) if only_screens else None

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"

    devices = [
        {"id": "phone", "w": 1242, "h": 2208, "mode": "phone"},
        {"id": "tablet7", "w": 1200, "h": 1920, "mode": "tablet"},
        {"id": "tablet10", "w": 2048, "h": 2732, "mode": "tablet"},
    ]

    suffixes = config["assets"]["suffixes"]
    first_num = sorted(suffixes.keys())[0]
    first_suffix = suffixes[first_num]
    icon_url = "/" + config["assets"]["iconPath"].lstrip("/")
    rel_config = "/" + config_path.relative_to(project_root).as_posix()

    for lang in config["languages"]:
        lang_code = lang["code"]
        if not lang.get("screens") or (only_langs and lang_code not in only_langs):
            continue
        lang_dir = extracted_root / lang_code
        # A store language the app doesn't have can reuse another language's shots.
        shot_lang = lang.get("screensFrom", lang_code)

        # 1. Feature Graphic (1024x500)
        if only_set is None:
            first_ss = f"/store-assets/screenshots/phone/phone_{shot_lang}_{first_num}_{first_suffix}.png"
            fg_params = urllib.parse.urlencode({
                "title": lang.get("featureTitle", lang["title"]),
                "subtitle": lang.get("featureSubtitle", lang.get("shortDescription", "")),
                "lang": lang_code,
                "icon": icon_url,
                "img": first_ss,
                "config": rel_config,
            })
            fg_url = f"{base_url}/tools/marketing-tools/dashboard/templates/google_play_feature_graphic.html?{fg_params}"
            capture(chrome_path, fg_url, lang_dir / f"feature_graphic_{lang_code}.png", 1024, 500, project_root)

        # 2. Device Screenshots
        for dev in devices:
            dev_id = dev["id"]
            if only_devices and dev_id not in only_devices:
                continue
            for idx, headline in enumerate(lang["screens"], start=1):
                num = f"{idx:02d}"
                if num not in suffixes:
                    continue
                if only_set is not None and num not in only_set:
                    continue
                suffix = suffixes[num]
                img_path = f"/store-assets/screenshots/{dev_id}/{dev_id}_{shot_lang}_{num}_{suffix}.png"
                ss_query = {
                    "title": headline,
                    "img": img_path,
                    "mode": dev["mode"],
                    "config": rel_config,
                    "num": num,
                    "lang": lang_code,
                }
                scenario_gradient = lang.get("screenGradients", {}).get(num) or config.get("scenarios", {}).get(num, {}).get("gradient")
                if scenario_gradient:
                    ss_query["bg"] = scenario_gradient
                ss_params = urllib.parse.urlencode(ss_query)
                ss_url = f"{base_url}/tools/marketing-tools/dashboard/templates/marketing_template.html?{ss_params}"
                out_file = lang_dir / dev_id / f"{dev_id}_{lang_code}_{num}.png"
                w, h = dev["w"], dev["h"]
                if is_landscape(project_root / img_path.lstrip("/")):
                    w, h = h, w
                capture(chrome_path, ss_url, out_file, w, h, project_root)

    server.shutdown()
    if WSL_PROFILE:
        shutil.rmtree(wsl_path("-u", WSL_PROFILE), ignore_errors=True)
    print("\nAll marketing assets rendered to store-assets/extracted/")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".", help="Project root directory")
    parser.add_argument("--screens", help="Comma-separated screen numbers to render (e.g. 02 or 01,02). Default renders all.")
    parser.add_argument("--devices", help="Comma-separated devices to render (phone,tablet7,tablet10). Default renders all.")
    parser.add_argument("--langs", help="Comma-separated language codes to render (e.g. ko-KR,ja-JP). Default renders all.")
    args = parser.parse_args()
    only_screens = [s.strip().zfill(2) for s in args.screens.split(",") if s.strip()] if args.screens else None
    only_langs = args.langs.split(",") if args.langs else None
    only_devices = args.devices.split(",") if args.devices else None
    render_all(args.root, only_screens=only_screens, only_langs=only_langs, only_devices=only_devices)

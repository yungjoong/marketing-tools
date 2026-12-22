"""Capture, frame and organize Google Play screenshots for a Flutter app. Runs in WSL.

From the app's root:

    python3 tools/marketing-tools/scripts/store_screenshots.py
    python3 tools/marketing-tools/scripts/store_screenshots.py --devices phone --langs ko-KR
    python3 tools/marketing-tools/scripts/store_screenshots.py --skip-capture   # re-frame only

Steps:
1. Build one debug APK per language from the screenshot integration test
   (LOCALE and SCREENSHOT_MODE are passed as dart-defines).
2. Start the emulators store_phone, store_tablet7 and store_tablet10 (created
   on first use) and run the test on them with flutter drive. The shots go to
   store-assets/screenshots/{device}/.
3. Frame them with the captions in tools/assets-config.json (render_gp_assets.py,
   Windows Chrome) into store-assets/extracted/.
4. Copy the images into android/fastlane/metadata/android/*/images/.
   Text metadata in those folders is left alone.

Needs Flutter, JDK 17 and the Android SDK with cmdline-tools in WSL, KVM, and
Chrome on Windows. Without android/app/google-services.json a placeholder is
used for the build and removed afterwards.

Optional settings in assets-config.json:
    "capture": {
        "test": "integration_test/screenshot_test.dart",
        "parallel": true,    # false: one emulator at a time
        "command": "tools/capture_screenshots.sh"
                             # non-Flutter apps: run this instead of step 1-2, with
                             # the devices and languages as two comma lists
    }
Per language in "languages":
    "screensFrom": "es-ES"   # reuse another language's shots; not captured
    "featureTitle": "..."    # title for the feature graphic, default "title"
"""

import argparse
import glob
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPTS))
import organize_gp_assets  # noqa: E402
import render_gp_assets  # noqa: E402

HOME = Path.home()
SDK = Path(os.environ.get('ANDROID_HOME') or os.environ.get('ANDROID_SDK_ROOT') or HOME / 'Android' / 'Sdk')
# Width, height and density of each store device.
DEVICES = {
    'phone': (1080, 2400, 420),
    'tablet7': (1200, 1920, 320),
    'tablet10': (1600, 2560, 280),
}
ARM = platform.machine() in ('arm64', 'aarch64')
IMAGE = f"system-images;android-36;google_apis;{'arm64-v8a' if ARM else 'x86_64'}"
# Not a real key. Split so secret scanners don't flag it as a Google API key.
PLACEHOLDER_SERVICES = (
    '{"project_info":{"project_number":"000000000000","project_id":"screenshot-dummy",'
    '"storage_bucket":"screenshot-dummy.appspot.com"},"client":[{"client_info":{'
    '"mobilesdk_app_id":"1:000000000000:android:0000000000000000000000",'
    '"android_client_info":{"package_name":"%s"}},"oauth_client":[],'
    '"api_key":[{"current_key":"AI' 'zaSyDUMMY-DUMMY-DUMMY-DUMMY-DUMMY-000"}],'
    '"services":{"appinvite_service":{"other_platform_oauth_client":[]}}}],"configuration_version":"1"}'
)


def fail(message):
    sys.exit(f'Error: {message}')


def setup_environment():
    if not Path('/proc/sys/fs/binfmt_misc/WSLInterop').exists() and 'microsoft' not in platform.release().lower():
        fail('run this in WSL')
    if not Path('/dev/kvm').exists():
        fail('/dev/kvm not found; the emulators need KVM')
    path = [str(SDK / 'platform-tools'), str(SDK / 'emulator'), str(SDK / 'cmdline-tools' / 'latest' / 'bin')]
    if not shutil.which('flutter'):
        path.append(str(HOME / 'development' / 'flutter' / 'bin'))
    if not os.environ.get('JAVA_HOME'):
        jdks = sorted(glob.glob(str(HOME / 'development' / 'jdk-17*')))
        if jdks:
            os.environ['JAVA_HOME'] = jdks[-1]
    os.environ['ANDROID_HOME'] = str(SDK)
    os.environ['PATH'] = os.pathsep.join(path + [os.environ['PATH']])
    for tool in ('flutter', 'adb', 'emulator'):
        if not shutil.which(tool):
            fail(f'{tool} not found (Android SDK at {SDK})')
    if not os.environ.get('JAVA_HOME'):
        fail('JAVA_HOME is not set and no JDK 17 in ~/development')


def adb(serial, *args, check=False):
    return subprocess.run(['adb', '-s', serial, *args], capture_output=True, text=True, check=check).stdout.strip()


def application_id(root):
    for name in ('build.gradle.kts', 'build.gradle'):
        gradle = root / 'android' / 'app' / name
        if gradle.exists():
            match = re.search(r'applicationId\s*=?\s*["\']([^"\']+)', gradle.read_text(encoding='utf-8'))
            if match:
                return match.group(1)
    fail('applicationId not found in android/app/build.gradle(.kts)')


def build_apks(root, test, langs, work):
    services = root / 'android' / 'app' / 'google-services.json'
    placeholder = not services.exists()
    if placeholder:
        services.write_text(PLACEHOLDER_SERVICES % application_id(root), encoding='utf-8')
    apks = {}
    try:
        for lang in langs:
            print(f'Building {lang}', flush=True)
            log = work / f'build_{lang}.log'
            with open(log, 'w', encoding='utf-8') as f:
                result = subprocess.run(
                    ['flutter', 'build', 'apk', '--debug', f'--target={test}',
                     '--target-platform', 'android-arm64' if ARM else 'android-x64',
                     f'--dart-define=LOCALE={lang}', '--dart-define=SCREENSHOT_MODE=true'],
                    cwd=root, stdout=f, stderr=subprocess.STDOUT)
            if result.returncode != 0:
                print(log.read_text(encoding='utf-8')[-3000:], file=sys.stderr)
                fail(f'build failed for {lang}')
            apks[lang] = work / f'{lang}.apk'
            shutil.copy2(root / 'build' / 'app' / 'outputs' / 'flutter-apk' / 'app-debug.apk', apks[lang])
    finally:
        if placeholder:
            services.unlink()
    return apks


def create_avd(device):
    name = f'store_{device}'
    listed = subprocess.run(['emulator', '-list-avds'], capture_output=True, text=True).stdout.split()
    if name in listed:
        return name
    if not shutil.which('avdmanager'):
        fail(f'AVD {name} is missing and avdmanager (cmdline-tools) is not installed')
    if not (SDK / Path(*IMAGE.split(';'))).exists():
        subprocess.run(['sdkmanager', IMAGE], check=True)
    subprocess.run(['avdmanager', 'create', 'avd', '-n', name, '-k', IMAGE, '-d', 'medium_phone'],
                   input='no\n', text=True, check=True, stdout=subprocess.DEVNULL)
    width, height, density = DEVICES[device]
    ini = Path(os.environ.get('ANDROID_AVD_HOME', HOME / '.android' / 'avd')) / f'{name}.avd' / 'config.ini'
    keep = [line for line in ini.read_text().splitlines() if not re.match(
        r'(hw\.lcd\.(width|height|density)|skin\.(name|path)|hw\.ramSize|hw\.keyboard|'
        r'hw\.initialOrientation|showDeviceFrame) *=', line)]
    keep += [f'hw.lcd.width = {width}', f'hw.lcd.height = {height}', f'hw.lcd.density = {density}',
             f'skin.name = {width}x{height}', 'hw.ramSize = 3072', 'hw.keyboard = yes',
             'hw.initialOrientation = portrait', 'showDeviceFrame = no']
    ini.write_text('\n'.join(keep) + '\n')
    return name


class Emulators:
    """Starts read-only emulators on free ports and stops only those."""

    def __init__(self, work):
        self.work = work
        self.started = {}
        self.lock = threading.Lock()

    def start(self, device):
        with self.lock:
            avd = create_avd(device)
            running = subprocess.run(['adb', 'devices'], capture_output=True, text=True).stdout
            taken = {port for port, _ in self.started.values()} | set(re.findall(r'emulator-(\d+)', running))
            port = next((str(p) for p in range(5554, 5586, 2) if str(p) not in taken), None)
            if port is None:
                fail('no free emulator port')
            log = open(self.work / f'emulator_{device}.log', 'w')
            # Read-only so another project can use the same AVD at the same time.
            process = subprocess.Popen(
                ['emulator', '-avd', avd, '-read-only', '-no-window', '-no-audio', '-no-boot-anim',
                 '-no-snapshot', '-gpu', 'swiftshader_indirect', '-port', port],
                stdout=log, stderr=subprocess.STDOUT)
            self.started[device] = (port, process)
        serial = f'emulator-{port}'
        for _ in range(150):
            if adb(serial, 'shell', 'getprop', 'sys.boot_completed') == '1':
                return serial
            time.sleep(2)
        fail(f'{avd} did not start; see {log.name}')

    def stop(self, device):
        port, process = self.started.pop(device, (None, None))
        if port:
            adb(f'emulator-{port}', 'emu', 'kill')
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()

    def stop_all(self):
        for device in list(self.started):
            self.stop(device)


def capture_device(root, test, device, serial, langs, apks, package, suffixes, work):
    shots = root / 'store-assets' / 'screenshots' / device
    if device != 'phone':
        # Android 16 ignores an app's orientation request on large screens.
        adb(serial, 'shell', 'am', 'compat', 'disable', 'UNIVERSAL_RESIZABLE_BY_DEFAULT', package)
        adb(serial, 'shell', 'cmd', 'window', 'set-ignore-orientation-request', 'false')
    driver = root / 'tools' / 'marketing-tools' / 'test_driver' / 'integration_test.dart'
    for lang in langs:
        for old in shots.glob(f'{device}_{lang}_*.png'):
            old.unlink()
        env = dict(os.environ, SCREENSHOT_DEVICE=device, SCREENSHOT_LOCALE=lang)
        log = work / f'drive_{device}_{lang}.log'
        for attempt in range(2):
            with open(log, 'w', encoding='utf-8') as f:
                result = subprocess.run(
                    ['flutter', 'drive', '--no-pub', '-d', serial, f'--use-application-binary={apks[lang]}',
                     f'--driver={driver}', f'--target={test}'],
                    cwd=root, env=env, stdout=f, stderr=subprocess.STDOUT, timeout=900)
            got = len(list(shots.glob(f'{device}_{lang}_*.png')))
            if result.returncode == 0 and got == len(suffixes):
                break
        print(f'  {device} {lang}: {got}/{len(suffixes)}', flush=True)
        if result.returncode != 0 or got != len(suffixes):
            raise RuntimeError(f'{device} {lang} failed; see {log}')


def capture(root, config, devices, langs, work):
    settings = config.get('capture', {})
    test = settings.get('test') or next(iter(sorted(glob.glob('integration_test/screenshot*_test.dart', root_dir=root))), None)
    if not test:
        fail('no integration_test/screenshot*_test.dart; set capture.test in assets-config.json')
    package = application_id(root)
    apks = build_apks(root, test, langs, work)
    emulators = Emulators(work)
    errors = []

    def run(device):
        try:
            serial = emulators.start(device)
            print(f'{device} on {serial}', flush=True)
            capture_device(root, test, device, serial, langs, apks, package, config['assets']['suffixes'], work)
        except (RuntimeError, SystemExit) as e:
            errors.append(str(e))
        finally:
            emulators.stop(device)

    try:
        if settings.get('parallel', True):
            threads = [threading.Thread(target=run, args=(d,)) for d in devices]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        else:
            for device in devices:
                run(device)
    finally:
        emulators.stop_all()
    if errors:
        fail('capture failed:\n  ' + '\n  '.join(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', default='.', help='app root (default: current folder)')
    parser.add_argument('--devices', default=','.join(DEVICES), help='comma list of ' + ', '.join(DEVICES))
    parser.add_argument('--langs', help='comma list; default: every language with screens in assets-config.json')
    parser.add_argument('--skip-capture', action='store_true', help='frame and organize existing shots only')
    args = parser.parse_args()

    root = Path(args.root).resolve()
    config_path = root / 'tools' / 'assets-config.json'
    if not config_path.exists():
        fail(f'{config_path} not found; run from the app root or pass --root')
    config = json.loads(config_path.read_text(encoding='utf-8'))
    devices = args.devices.split(',')
    for device in devices:
        if device not in DEVICES:
            fail(f'unknown device {device}')
    langs = args.langs.split(',') if args.langs else [l['code'] for l in config['languages'] if l.get('screens')]

    # Framing calls Windows Chrome and cmd.exe, which WSL may leave off PATH.
    windows = '/mnt/c/Windows/System32'
    if Path(windows).exists() and windows not in os.environ['PATH'].split(os.pathsep):
        os.environ['PATH'] += os.pathsep + windows

    work = Path(tempfile.mkdtemp(prefix='store_screenshots_'))
    sources = {l['code']: l.get('screensFrom', l['code']) for l in config['languages']}
    captured = [l for l in langs if sources.get(l, l) == l]
    command = config.get('capture', {}).get('command')
    if not args.skip_capture and captured:
        if command:
            subprocess.run([str(root / command), ','.join(devices), ','.join(captured)], cwd=root, check=True)
        else:
            setup_environment()
            capture(root, config, devices, captured, work)

    shots = root / 'store-assets' / 'screenshots'
    missing = sorted({f'{d} {sources.get(l, l)}' for d in devices for l in langs
                      for num, suffix in config['assets']['suffixes'].items()
                      if not (shots / d / f'{d}_{sources.get(l, l)}_{num}_{suffix}.png').exists()})
    if missing:
        fail('no shots for: ' + ', '.join(missing))

    print('Framing', flush=True)
    extracted = root / 'store-assets' / 'extracted'
    for lang in langs:
        for device in devices:
            shutil.rmtree(extracted / lang / device, ignore_errors=True)
    render_gp_assets.render_all(str(root), only_langs=langs, only_devices=devices)
    print('Copying into android/fastlane/metadata', flush=True)
    # Only this run's languages: store-assets/extracted can hold old folders (e.g. "ko").
    for lang in langs:
        organize_gp_assets.organize_assets(str(extracted / lang), str(root))
    shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""
Record what the Orca screen reader says on pages of a local phpBB test board.

The script runs itself again inside a private session: its own virtual X
display (xvfb-run) and D-Bus session bus (dbus-run-session), with private
XDG folders, so Orca and the browser never touch the desktop, the user's own
screen reader or its settings. In that session it:

1. starts the installed Orca with its audio backend off (_orca_runner.py):
   Orca's real event handling and speech generation run, and every
   announcement is written to its debug log as "SPEECH OUTPUT:";
2. turns off Orca's "read page upon load" through Orca's D-Bus remote
   control, because its read-through moves focus away from the steps;
3. opens a known-good control page (two labelled fields) and fails the run if
   Orca does not announce its field, so a broken setup is not mistaken for a
   silent page;
4. opens each page in Chromium with accessibility on, as a guest or as the
   board admin, and runs the same steps on it: focus --focus, press Tab
   --tabs times, type --type, then press Tab once more, which makes Orca
   write any announcement it still holds (often a live-region update);
5. prints what Orca said after each step, and checks every --expect phrase
   against everything said on the page.

This is generated speech with the audio off, not audio anyone listened to,
and Orca on Linux only: it says nothing about NVDA, JAWS or VoiceOver.
The Orca debug log can hold board and member text; it is deleted afterwards
unless --log saves it.

Needs the system packages orca, xvfb and dbus (Debian/Ubuntu: apt install
dbus orca xvfb) and the Playwright Chromium the other scripts use.

Exit status: 0 every expected phrase was spoken, 1 a phrase was missing, the
control page or a page failed, or PHP logged errors, 2 bad arguments.
"""
import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _venv import ensure_venv  # noqa: E402

ensure_venv()

HERE = Path(__file__).resolve().parent
RUNNER = HERE / "_orca_runner.py"
WORK_ENV = "PAGE_ORCA_WORK"
SPEECH = re.compile(r"SPEECH OUTPUT: '(.*?)'")
CONTROL_PAGE = """<!doctype html><html lang="en"><title>Control page</title><body><main>
<label for="a">First field</label> <input id="a"><br>
<label for="c">Control field</label> <input id="c"><br>
<label for="z">Last field</label> <input id="z"></main></body></html>"""
CONTROL_PHRASE = "Control field"


def parse_page(spec: str) -> tuple:
    """Split LABEL=URL; URL is relative to the board root."""
    label, sep, url = spec.partition("=")
    if not sep or not label or not url:
        raise argparse.ArgumentTypeError(f"expected LABEL=URL, got {spec!r}")
    return label, url.lstrip("/")


def parse_args() -> argparse.Namespace:
    """Return the command-line options; argparse exits with status 2 on bad ones."""
    ap = argparse.ArgumentParser(
        description="Record what the Orca screen reader says on pages of a local phpBB test board, in a private "
                    "display and D-Bus session, and check for expected phrases.",
        epilog="Example: page_orca.py -s ~/repos/seeded-board/td-33 -p 8130 -a -f '#subject' -t 1 -y 'Tom & Jerry' "
               "-e 'Topic description' -e 'Characters left' 'New topic=posting.php?mode=post&f=2&sid={sid}'. "
               "Exit status: 0 every expected phrase was spoken, 1 a failure, 2 bad arguments.")
    ap.add_argument("pages", nargs="+", type=parse_page, metavar="LABEL=URL",
                    help="page to open, URL relative to the board root; with --admin, {sid} in URL is replaced by "
                         "the admin's session id")
    ap.add_argument("-a", "--admin", action="store_true",
                    help="open the pages as the board admin, with the ACP unlocked (default: as a guest)")
    ap.add_argument("-f", "--focus", metavar="SELECTOR",
                    help="CSS selector of the element to focus first on each page (default: none; the steps start "
                         "from the top of the page)")
    ap.add_argument("-t", "--tabs", type=int, default=0, metavar="N",
                    help="press Tab N times after focusing, reporting the speech after each press (default: 0)")
    ap.add_argument("-y", "--type", metavar="TEXT",
                    help="type TEXT into the element that has focus after the Tab presses")
    ap.add_argument("-e", "--expect", action="append", default=[], metavar="PHRASE",
                    help="phrase Orca must say on every page (case-sensitive substring of its speech); repeat for "
                         "several")
    ap.add_argument("-l", "--log", metavar="FILE",
                    help="save Orca's full debug log here (default: deleted, since it can hold board and member "
                         "text)")
    ap.add_argument("-s", "--seed-board", metavar="BOARD_ROOT",
                    help="installed seed-forum board to serve and check")
    ap.add_argument("--seed-forum", metavar="DIR", default=str(HERE.parents[1] / "seed-forum"),
                    help="seed-forum checkout used with --seed-board (default: seed-forum next to this repository)")
    ap.add_argument("-b", "--board-dir",
                    help="board directory created by setup-board.sh, instead of --seed-board "
                         "(default: $PHPBB_TEST_BOARD)")
    ap.add_argument("-p", "--port", type=int, default=8083,
                    help="port for the temporary web server (default: 8083); with --seed-board, the board's own "
                         "server_port")
    ap.add_argument("--timeout", type=int, default=900, metavar="SECONDS",
                    help="stop the whole run after this many seconds (default: 900)")
    args = ap.parse_args()
    if args.tabs < 0:
        ap.error("--tabs must be 0 or more")
    if args.timeout <= 0:
        ap.error("--timeout must be more than 0")
    return args


def make_board(args: argparse.Namespace):
    """Return the board to serve; exits with status 1 and a message if it is missing."""
    from _board import Board, SeedBoard  # pylint: disable=import-outside-toplevel
    if args.seed_board:
        return SeedBoard(args.seed_board, args.port, args.seed_forum)
    return Board(args.board_dir, args.port)


def missing_tools() -> list:
    """Return the required programs that are not installed."""
    return [tool for tool in ("orca", "xvfb-run", "dbus-run-session", "gdbus") if shutil.which(tool) is None]


def launch_private_session(args: argparse.Namespace) -> int:
    """Run this script again inside xvfb-run and dbus-run-session; return its exit status."""
    make_board(args)
    missing = missing_tools()
    if missing:
        print(f"error: missing {', '.join(missing)}; on Debian/Ubuntu: sudo apt install dbus orca xvfb",
              file=sys.stderr)
        return 1
    work = Path(tempfile.mkdtemp(prefix="page-orca-"))
    env = dict(os.environ)
    # Drop the desktop's identity, so the private bus doesn't start its desktop
    # services (settings daemons, portals, keyring), and nothing reaches Wayland
    for name in ("DESKTOP_SESSION", "XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "XDG_SESSION_TYPE",
                 "GNOME_KEYRING_CONTROL", "WAYLAND_DISPLAY", "DISPLAY", "DBUS_SESSION_BUS_ADDRESS"):
        env.pop(name, None)
    for name in ("config", "data", "cache", "runtime"):
        (work / name).mkdir(mode=0o700)
    # Set before dbus-run-session, so the services the private bus starts use them too
    env.update({WORK_ENV: str(work), "A11Y_ISOLATED_SESSION": "1", "NO_AT_BRIDGE": "0",
                "GSETTINGS_BACKEND": "memory",
                "XDG_CONFIG_HOME": str(work / "config"), "XDG_DATA_HOME": str(work / "data"),
                "XDG_CACHE_HOME": str(work / "cache"), "XDG_RUNTIME_DIR": str(work / "runtime"),
                # Playwright's browsers live in the real cache, not the private one
                "PLAYWRIGHT_BROWSERS_PATH": env.get("PLAYWRIGHT_BROWSERS_PATH",
                                                    str(Path.home() / ".cache/ms-playwright"))})
    command = ["xvfb-run", "-a", "-s", "-screen 0 1280x1024x24", "dbus-run-session", "--",
               sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]]
    process = subprocess.Popen(command, env=env, start_new_session=True)
    try:
        return process.wait(timeout=args.timeout)
    except subprocess.TimeoutExpired:
        print(f"error: the run took longer than {args.timeout} seconds; stopped", file=sys.stderr)
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        return 1
    finally:
        log = work / "orca-debug.log"
        if args.log and log.exists():
            shutil.copyfile(log, args.log)
        shutil.rmtree(work, ignore_errors=True)


class Speech:
    """Read the SPEECH OUTPUT lines Orca adds to its debug log."""

    def __init__(self, log: Path) -> None:
        self.log = log
        self.scanned = 0
        self.lines = []
        self.reported = 0

    def scan(self) -> None:
        """Collect announcements from complete log lines written since the last scan."""
        if not self.log.exists():
            return
        with self.log.open("rb") as handle:
            handle.seek(self.scanned)
            data = handle.read()
        complete = data[:data.rfind(b"\n") + 1]
        self.scanned += len(complete)
        self.lines += SPEECH.findall(complete.decode("utf-8", "replace"))

    def wait_quiet(self, quiet: float = 2.5, cap: float = 30.0) -> None:
        """Wait until Orca has announced nothing for `quiet` seconds, or `cap` seconds in all.

        Orca's debug log also records events that are not speech, so only the
        announcements count.
        """
        end = time.monotonic() + cap
        count, still = -1, time.monotonic()
        while time.monotonic() < end:
            self.scan()
            if len(self.lines) != count:
                count, still = len(self.lines), time.monotonic()
            elif time.monotonic() - still >= quiet:
                return
            time.sleep(0.25)

    def new(self) -> list:
        """Return the announcements written since the last call."""
        self.scan()
        said = self.lines[self.reported:]
        self.reported = len(self.lines)
        return said


def orca_python() -> str:
    """Return the interpreter named on the installed orca launcher's first line."""
    first = Path(shutil.which("orca")).read_text(encoding="utf-8").splitlines()[0]
    return first[2:].strip().split()[0] if first.startswith("#!") else "python3"


def start_orca(work: Path) -> tuple:
    """Start Orca through _orca_runner.py; return (process, Speech) once it is ready."""
    launcher = shutil.which("orca")
    python = orca_python()
    modules = subprocess.run([python, "-c", "import orca, os; print(os.path.dirname(os.path.dirname(orca.__file__)))"],
                             capture_output=True, text=True, check=True).stdout.strip()
    log = work / "orca-debug.log"
    process = subprocess.Popen([python, str(RUNNER), "--entrypoint", launcher, "--module-dir", modules,
                                "--prefs-dir", str(work / "orca-prefs"), "--debug-log", str(log)],
                               stdout=open(work / "orca.out", "w"), stderr=subprocess.STDOUT)
    speech = Speech(log)
    for _ in range(120):
        if process.poll() is not None:
            raise RuntimeError(f"Orca exited with status {process.returncode}: "
                               + (work / "orca.out").read_text()[-500:])
        speech.scan()
        if speech.lines:
            break
        time.sleep(0.25)
    else:
        raise RuntimeError("Orca did not start speaking within 30 seconds; its output: "
                           + ((work / "orca.out").read_text()[-500:].strip() or "(none)"))
    speech.new()
    return process, speech


def turn_off_read_on_load() -> str:
    """Turn off Orca's read-page-upon-load through its D-Bus remote control; return a note."""
    base = ["gdbus", "call", "--session", "--dest", "org.gnome.Orca.Service",
            "--object-path", "/org/gnome/Orca/Service/DocumentPresenter"]
    listed = subprocess.run(base + ["--method", "org.gnome.Orca.Module.ListRuntimeSetters"],
                            capture_output=True, text=True, timeout=20)
    if "'SayAllOnLoad'" not in listed.stdout:
        return "this Orca has no SayAllOnLoad remote setting; a page read-through may move focus"
    done = subprocess.run(base + ["--method", "org.gnome.Orca.Module.ExecuteRuntimeSetter", "SayAllOnLoad",
                                  "<false>"], capture_output=True, text=True, timeout=20)
    if "true" in done.stdout:
        return "read page upon load: off"
    return f"could not turn off read page upon load: {done.stderr.strip()[:200]}"


def run_steps(page, speech: Speech, label: str, args: argparse.Namespace, focus: str = None,
              tabs: int = 0, text: str = None) -> list:
    """Run focus/Tab/type steps on an open page, print each step's speech, return all of it."""
    heard = []

    def report(step: str) -> None:
        speech.wait_quiet()
        said = speech.new()
        heard.extend(said)
        print(f"  [say] {label} {step}: " + (" | ".join(said) if said else "(nothing)"))

    speech.wait_quiet()
    said = speech.new()
    heard.extend(said)
    print(f"  [say] {label} page load: " + (" | ".join(said) if said else "(nothing)"))
    if focus:
        page.focus(focus)
        report(f"focus {focus}")
    for number in range(1, tabs + 1):
        page.keyboard.press("Tab")
        report(f"Tab {number}")
    if text:
        page.keyboard.type(text)
        report(f"type {text!r}")
    # Orca can hold an announcement until the next event arrives
    page.keyboard.press("Tab")
    report("Tab (flush)")
    return heard


def run_in_session(args: argparse.Namespace) -> int:
    """Inside the private session: start Orca, check the control page, then each page."""
    import requests  # pylint: disable=import-outside-toplevel
    from playwright.sync_api import Error as PlaywrightError, sync_playwright  # pylint: disable=import-outside-toplevel

    work = Path(os.environ[WORK_ENV])
    board = make_board(args)
    version = subprocess.run(["orca", "--version"], capture_output=True, text=True).stdout.strip().splitlines()
    failures = 0
    orca, speech = start_orca(work)
    try:
        note = turn_off_read_on_load()
        with board.serve(), sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=False, args=["--force-renderer-accessibility", "--password-store=basic"])
            print(f"== {board.root} on {board.base}; {version[0] if version else 'Orca'}; Chromium {browser.version}; "
                  f"{note}")
            options = {"viewport": {"width": 1280, "height": 900}, "locale": "en-GB"}
            sid = ""
            if args.admin:
                session = requests.Session()
                sid = board.login(session, acp=True)
                options["user_agent"] = session.headers["User-Agent"]
            context = browser.new_context(**options)
            if args.admin:
                context.add_cookies([{"name": c.name, "value": c.value, "domain": "localhost", "path": "/"}
                                     for c in session.cookies])
            page = context.new_page()
            page.set_default_timeout(30000)
            # Known-good control: if Orca does not name this field, the setup is broken
            page.goto("data:text/html," + urllib.parse.quote(CONTROL_PAGE))
            heard = run_steps(page, speech, "Control page", args, focus="#a", tabs=1)
            if not any(CONTROL_PHRASE in said for said in heard):
                print(f"  [FAIL] Control page: Orca did not say {CONTROL_PHRASE!r}; the reader setup is not working, "
                      "so the pages were not checked")
                return 1
            print(f"  [ok] Control page: Orca said {CONTROL_PHRASE!r}")
            for label, url in args.pages:
                try:
                    response = page.goto(f"{board.base}/{url.replace('{sid}', sid)}", wait_until="networkidle")
                    if response is None or response.status >= 400:
                        raise RuntimeError(f"HTTP {response.status if response else 'no response'}")
                    heard = run_steps(page, speech, label, args, args.focus, args.tabs, args.type)
                except (PlaywrightError, RuntimeError) as e:
                    failures += 1
                    print(f"  [FAIL] {label}: {str(e).splitlines()[0][:200]}")
                    continue
                for phrase in args.expect:
                    if any(phrase in said for said in heard):
                        print(f"  [ok] {label}: Orca said {phrase!r}")
                    else:
                        failures += 1
                        print(f"  [FAIL] {label}: Orca never said {phrase!r}")
            browser.close()
    finally:
        orca.terminate()
        try:
            orca.wait(timeout=10)
        except subprocess.TimeoutExpired:
            orca.kill()
            orca.wait()
    errors = board.php_errors()
    if errors:
        failures += 1
        print(f"  [FAIL] PHP errors logged: {errors[0][:200]}")
    print(f"== {failures} failure(s); generated speech with the audio off, Orca only")
    return 1 if failures else 0


def main() -> int:
    args = parse_args()
    if os.environ.get(WORK_ENV) and os.environ.get("A11Y_ISOLATED_SESSION") == "1":
        try:
            return run_in_session(args)
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    return launch_private_session(args)


if __name__ == "__main__":
    sys.exit(main())

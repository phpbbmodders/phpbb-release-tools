#!/usr/bin/env python3
"""
Open every page an extension can touch, save a picture of each, and look for
anything broken.

Runs on an installed seed-forum board (phpBB 3.3 or 4.0, any database) with
the extension enabled. It opens, in Chromium at a desktop and a phone width:

- phpBB's own pages that extensions often change, as a guest and as an
  ordinary member (a temporary account, deleted afterwards), and a topic, the
  posting form and the MCP as the board admin;
- the extension's routes that need no parameters, as a guest and a member;
- the extension's ACP, MCP and UCP modules in every mode, and the ACP pages
  that edit a user, a forum and a group, as the board admin;
- any page given as LABEL=URL.

On each page it reports server errors, phpBB debug notices, broken or
stretched images, JavaScript errors, files that fail to load, files loaded
from another site, language keys or template code shown as text, repeated
ids, and sideways scrolling on the phone. A phpBB page with a problem is
opened again with the extension disabled: a problem that is still there is
phpBB's own and is listed, but does not fail the run. A page with a file that
did not load is opened a second time, as a busy computer can cause that too.

It then finds the settings on the extension's ACP pages (yes/no, checkboxes
and lists) by saving the forms and reading what changed in phpBB's config
table, and reloads the board pages and routes with every choice. With
--odd-input it also sends bad values to the extension's routes, modules and
ACP text fields.

It never follows a page to another site. Such pages, routes that need
parameters, routes that refuse the visitor and modules that phpBB hides are
listed at the end: they need a look by hand, or an address given as LABEL=URL.

The pictures and an index.html showing them all go in the output folder. The
script cannot tell whether a page looks right: open index.html and look at
every picture. See docs/release-checklist.md for the whole release check.

Settings are put back afterwards, but saving forms can leave other data
behind, above all with --odd-input (an ACP form that adds something really
adds it), so use a disposable board.

Exit status: 0 nothing found, 1 a problem was found or a page could not be
opened, 2 bad arguments.
"""
import argparse
import base64
import html
import json
import re
import sys
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _venv import ensure_venv  # noqa: E402

ensure_venv()

import requests  # noqa: E402
import yaml  # noqa: E402
from playwright.sync_api import Error as PlaywrightError, sync_playwright  # noqa: E402

from _board import SeedBoard  # noqa: E402
from page_a11y import TIMEOUT_MS, VIEWPORTS, parse_page  # noqa: E402

MEMBER = "page_tour_member"
SCRIPTS = {"acp": "adm/index.php", "mcp": "mcp.php", "ucp": "ucp.php"}
ERROR_TEXT = re.compile(r"\[phpBB Debug\][^<\n]*|General Error|Fatal error[^<\n]*|SQL ERROR[^<\n]*")
# phpBB refuses forms sent back faster than its minimum form time
FORM_WAIT_MS = 1200
RAW_MARK = "page-tour-raw"
RAW_HTML = f'<b class="{RAW_MARK}">x</b>"\'&'
ODD_ROUTE_VALUES = ("0", "-1", "99999999999999999999", "abc", "%27", f"%3Cb%20class=%22{RAW_MARK}%22%3E",
                    "..%2F..%2Fconfig.php")
ODD_QUERIES = ("start=-5", "start=99999999999999999999", "action=page_tour", "id=abc", "id=99999999")
# What a route answers when it needs a parameter or doesn't let the visitor in
REFUSED = tuple(f"HTTP {status}" for status in (400, 401, 403, 404, 405))
# phpBB's answer for a module whose own conditions, such as a setting, hide it
MODULE_OFF = "Module not accessible"
NOT_LOADED = ("file does not load", "could not be opened")
MAX_REDIRECTS = 10
INDEX_MARK = '<meta name="generator" content="page_tour.py">'
ODD_FIELD_VALUES = ("", "0", "-1", "99999999999999999999", RAW_HTML, "é" * 300)

# An SVG keeps its shape inside whatever box it is given, so it can't look stretched
PAGE_STATE = """() => {
    const text = document.body ? document.body.innerText : '';
    const images = [...document.images];
    const ids = [...document.querySelectorAll('[id]')].map(e => e.id).filter(Boolean);
    const short = i => i.outerHTML.replace(/\\s+/g, ' ').slice(0, 140);
    return {
        'broken image': images.filter(i => (i.complete && !i.naturalWidth) || !i.getAttribute('src')).map(short),
        'stretched image': images.filter(i => i.naturalWidth && i.offsetParent && i.width > 1 && i.height > 1
            && getComputedStyle(i).objectFit === 'fill' && !/\\.svg(\\?|$)/.test(i.src)
            && Math.abs((i.width / i.height) / (i.naturalWidth / i.naturalHeight) - 1) > 0.15).map(short),
        'language key or template code shown': text.match(
            /\\b[A-Z][A-Z0-9]{2,}(?:_[A-Z0-9]+)+\\b|\\{[LSU]_[A-Z_]+\\}|\\{\\{|\\{%|%\\d\\$[sd]|&(?:amp|lt|gt|quot);/g
        ) || [],
        'repeated id': ids.filter((id, n) => ids.indexOf(id) !== n),
        'over': document.documentElement.scrollWidth - document.documentElement.clientWidth,
    };
}"""

# The forms of an ACP page's own content: the choices of every yes/no, checkbox
# and list field with the value it has now, the names of the text fields, and
# whether it has phpBB's usual submit button. Names ending in [] are lists of
# marked rows, not settings.
FORM_STATE = """() => [...document.querySelectorAll('#main form')].map(form => {
    const choices = {}, text = [];
    for (const el of form.elements) {
        if (el.disabled || !el.name) continue;
        const marked = el.name.endsWith('[]');
        if (el.type === 'radio' && !marked) {
            const field = choices[el.name] ??= {values: [], now: null};
            field.values.push(el.value);
            if (el.checked) field.now = el.value;
        }
        else if (el.type === 'checkbox' && !marked)
            choices[el.name] = {values: ['0', el.value], now: el.checked ? el.value : '0'};
        else if (el.type === 'select-one' && !marked)
            choices[el.name] = {values: [...el.options].map(o => o.value), now: el.value};
        else if (['textarea', 'text', 'number', 'search', 'url', 'email', 'tel'].includes(el.type))
            text.push(el.name);
    }
    return {choices, text, submit: [...form.elements].some(e => e.type === 'submit' && e.name === 'submit')};
})"""

# Saves one form, with one choice changed when a name is given
SAVE_FORM = """([number, name, value]) => {
    const form = document.querySelectorAll('#main form')[number];
    form.noValidate = true;
    for (const el of form.elements) {
        if (!name || el.name !== name) continue;
        if (el.type === 'radio' || el.type === 'checkbox') el.checked = el.value === value;
        else if (el.type === 'select-one') el.value = value;
    }
    form.requestSubmit([...form.elements].find(e => e.type === 'submit' && e.name === 'submit'));
}"""

SUBMIT_FIELD = """([name, value]) => {
    const field = [...document.querySelectorAll('#main form [name]')].find(el => el.name === name);
    const form = field.form;
    form.noValidate = true;
    if (field.type === 'number') field.type = 'text';
    field.removeAttribute('maxlength');
    field.value = value;
    const buttons = [...form.querySelectorAll('input[type=submit], button[type=submit], button:not([type])')];
    form.requestSubmit(buttons.find(b => b.name === 'submit') || buttons[0]);
}"""


class Page(NamedTuple):
    """One page to open: who opens it, and whether phpBB has it without the extension."""

    label: str
    url: str
    who: str
    core: bool = False
    click: str = ""
    route: bool = False


class Tour:
    """Opens pages in Chromium, saves their pictures and collects what is wrong."""

    def __init__(self, board: SeedBoard, browser, out: Path) -> None:
        self.board = board
        self.browser = browser
        self.out = out
        self.sessions = {"guest": (requests.Session(), ""), "member": (requests.Session(), ""),
                         "admin": (requests.Session(), "")}
        self.contexts: dict = {}
        self.shots: list = []
        self.problems: list = []
        self.by_hand: list = []
        self.away: dict = {}

    def problem(self, text: str) -> None:
        """Print and remember a problem that fails the run."""
        print(f"  [PROBLEM] {text}")
        self.problems.append(text)

    def check_by_hand(self, text: str) -> None:
        """Print and remember something the tour could not check itself."""
        if text not in self.by_hand:
            print(f"  [by hand] {text}")
            self.by_hand.append(text)

    def login(self, member_password: str) -> None:
        """Log the member and the admin (with the ACP unlocked) in."""
        for who, name, password in (("member", MEMBER, member_password), ("admin", None, None)):
            session = self.sessions[who][0]
            sid = self.board.login(session, name, password, acp=who == "admin")
            rows = self.board.sql("SELECT session_user_id FROM phpbb_sessions WHERE session_id = ?", (sid,))
            if not rows or str(rows[0][0]) == "1":
                raise RuntimeError(f"could not log in as the {who}")
            self.sessions[who] = (session, sid)

    def tab(self, who: str, width: str):
        """Return a browser tab for this visitor and width, made on first use."""
        if (who, width) not in self.contexts:
            session, _ = self.sessions[who]
            # phpBB checks the browser string against the one that logged in
            context = self.browser.new_context(
                viewport=VIEWPORTS[width], locale="en-GB", is_mobile=width == "phone", has_touch=width == "phone",
                user_agent=session.headers["User-Agent"])
            context.add_cookies([{"name": c.name, "value": c.value, "domain": "localhost", "path": "/"}
                                 for c in session.cookies])
            tab = context.new_page()
            tab.set_default_timeout(TIMEOUT_MS)
            self.contexts[(who, width)] = tab
        return self.contexts[(who, width)]

    def full_url(self, page: Page) -> str:
        """Return the page's address, with the visitor's session id filled in."""
        return f"{self.board.base}/{page.url.replace('{sid}', self.sessions[page.who][1])}"

    def get(self, who: str, url: str) -> requests.Response:
        """Load a page without a browser, following redirects within the board only.

        An address on another site is remembered in self.away and not opened.
        """
        session, sid = self.sessions[who]
        self.away.pop((who, url), None)
        resp = session.get(f"{self.board.base}/{url.replace('{sid}', sid)}", timeout=60, allow_redirects=False)
        for _ in range(MAX_REDIRECTS):
            target = session.get_redirect_target(resp)
            if not target:
                return resp
            target = urljoin(resp.url, target)
            address = urlsplit(target)
            if address.netloc != urlsplit(self.board.base).netloc:
                self.away[(who, url)] = f"{address.scheme}://{address.netloc}{address.path}"
                return resp
            resp = session.get(target, timeout=60, allow_redirects=False)
        raise requests.TooManyRedirects(f"more than {MAX_REDIRECTS} redirects")

    def leads_away(self, page: Page) -> str:
        """Return the address on another site this page redirects to, or ''."""
        try:
            self.get(page.who, page.url)
        except requests.RequestException:
            # The browser opens it next and reports what is wrong
            return ""
        return self.away.get((page.who, page.url), "")

    def look(self, page: Page, width: str, picture: str = "") -> list:
        """Open one page and return what is wrong with it; save a picture when given a name.

        A page with a file that did not load is opened once more, and only
        what is wrong the second time counts.
        """
        found = self.open_page(page, width, picture)
        if any(item.startswith(NOT_LOADED) for item in found):
            first, found = found, self.open_page(page, width, picture)
            for item in first:
                if item not in found:
                    print(f"  [gone the second time] {page.who} {page.label} ({width}): {item}")
        return found

    def open_page(self, page: Page, width: str, picture: str) -> list:
        """Open one page once; see look()."""
        tab = self.tab(page.who, width)
        found: list = []
        own = urlsplit(self.board.base).netloc

        def response(resp) -> None:
            if resp.status >= 400 and not (resp.request.is_navigation_request()
                                           and resp.request.frame == tab.main_frame):
                found.append(f"file does not load (HTTP {resp.status}): {resp.url}")

        def failed(req) -> None:
            # The browser itself aborts what a page no longer needs
            if req.failure and "ERR_ABORTED" not in req.failure and not req.is_navigation_request():
                found.append(f"file does not load ({req.failure}): {req.url}")

        def request(req) -> None:
            address = urlsplit(req.url)
            if address.scheme in ("http", "https") and address.netloc != own:
                found.append(f"loaded from another site: {address.scheme}://{address.netloc}{address.path}")

        def console(message) -> None:
            if message.type == "error" and "Failed to load resource" not in message.text:
                found.append(f"browser console error: {message.text[:160]}")

        handlers = {"response": response, "request": request, "requestfailed": failed, "console": console,
                    "pageerror": lambda error: found.append(f"JavaScript error: {str(error)[:160]}")}
        for event, handler in handlers.items():
            tab.on(event, handler)
        try:
            resp = tab.goto(self.full_url(page), wait_until="load")
            if resp is not None and resp.status >= 400:
                found.append(f"HTTP {resp.status}")
            if page.click:
                tab.wait_for_timeout(FORM_WAIT_MS * 2)
                with tab.expect_navigation():
                    tab.click(page.click)
            text = tab.inner_text("body")
            if not page.core and MODULE_OFF in text:
                return [MODULE_OFF]
            found += [f"error on the page: {m[:160]}" for m in ERROR_TEXT.findall(text)]
            state = tab.evaluate(PAGE_STATE)
            over = state.pop("over")
            if page.core and page.label == "acp index":
                # Its admin log holds the raw module names phpBB writes when any extension is enabled
                del state["language key or template code shown"]
            if width == "phone" and over > 1:
                found.append(f"scrolls sideways by {over}px")
            for kind, items in state.items():
                found += [f"{kind}: {item}" for item in items]
            if picture:
                name = re.sub(r"[^A-Za-z0-9._-]+", "-", picture) + ".png"
                tab.screenshot(path=str(self.out / name), full_page=True)
                if (name, picture) not in self.shots:
                    self.shots.append((name, picture))
        except PlaywrightError as e:
            found.append(f"could not be opened: {str(e).splitlines()[0][:160]}")
        finally:
            for event, handler in handlers.items():
                tab.remove_listener(event, handler)
        return sorted({re.sub(r"sid=[0-9a-f]{32}", "sid=...", item) for item in found})

    def fetch(self, who: str, url: str) -> str:
        """Load a page without a browser; return what is wrong with it, or ''."""
        try:
            resp = self.get(who, url)
        except requests.RequestException as e:
            return f"no answer: {type(e).__name__}"
        if (who, url) in self.away:
            self.check_by_hand(f"{who} {url.split('?')[0]} leads to another site: {self.away[(who, url)]}")
            return ""
        match = ERROR_TEXT.search(resp.text)
        if resp.status_code >= 500 or match:
            return f"HTTP {resp.status_code} {match.group(0)[:160] if match else ''}".strip()
        if f'<b class="{RAW_MARK}"' in resp.text:
            return "shows text that was typed in as HTML"
        if "$dbpasswd" in resp.text:
            return "shows the contents of config.php"
        return ""

    def write_index(self, title: str) -> None:
        """Write index.html, showing every picture with its name."""
        figures = "\n".join(f'<figure><a href="{name}"><img src="{name}" alt="" loading="lazy"></a>'
                            f"<figcaption>{html.escape(label)}</figcaption></figure>" for name, label in self.shots)
        (self.out / "index.html").write_text(
            f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">{INDEX_MARK}'
            f"<title>{html.escape(title)}</title>\n"
            "<style>body{font-family:sans-serif;display:flex;flex-wrap:wrap;gap:16px}h1{width:100%}"
            "figure{margin:0;width:420px}img{max-width:100%;border:1px solid #999}</style></head>\n"
            f"<body><h1>{html.escape(title)}</h1>\n{figures}\n</body></html>\n")


def core_pages(board: SeedBoard) -> list:
    """phpBB's own pages that extensions often change."""
    topic, forum = board.sql("SELECT topic_id, forum_id FROM phpbb_topics WHERE topic_visibility = 1 "
                             "ORDER BY topic_posts_approved DESC, topic_id")[0]
    both = [("index", "index.php"), ("forum", f"viewforum.php?f={forum}"), ("topic", f"viewtopic.php?t={topic}"),
            ("search", "search.php"), ("search results", "search.php?search_id=active_topics"),
            ("help", "app.php/help/faq" if not board.version.startswith("4.") else "index.php/help/faq")]
    member = [("members", "memberlist.php"), ("find a member", "memberlist.php?mode=searchuser&form=postform"
                                                               "&field=username_list"),
              ("group", "memberlist.php?mode=group&g=2"), ("team", "memberlist.php?mode=team"),
              ("profile", "memberlist.php?mode=viewprofile&u=2"),
              ("posts by a member", "search.php?author_id=2&sr=posts"),
              ("who is online", "viewonline.php"),
              ("ucp", "ucp.php"), ("ucp profile", "ucp.php?i=ucp_profile&mode=profile_info"),
              ("ucp settings", "ucp.php?i=ucp_prefs&mode=personal"), ("ucp message", "ucp.php?i=pm&mode=compose")]
    # The admin sees the moderator's tools, and may post where seeded members may not
    admin = [("topic", f"viewtopic.php?t={topic}"), ("new topic", f"posting.php?mode=post&f={forum}"),
             ("mcp", "mcp.php?sid={sid}"), ("acp index", "adm/index.php?sid={sid}"),
             ("acp user", "adm/index.php?i=users&mode=overview&u=2&sid={sid}"),
             ("acp user profile", "adm/index.php?i=users&mode=profile&u=2&sid={sid}"),
             ("acp user settings", "adm/index.php?i=users&mode=prefs&u=2&sid={sid}"),
             ("acp forum", f"adm/index.php?i=acp_forums&mode=manage&action=edit&f={forum}&sid={{sid}}"),
             ("acp group", "adm/index.php?i=acp_groups&mode=manage&action=edit&g=2&sid={sid}")]
    pages = [Page(label, url, who, True) for who in ("guest", "member") for label, url in both]
    pages += [Page("register", "ucp.php?mode=register", "guest", True),
              Page("register form", "ucp.php?mode=register", "guest", True, "#agreed")]
    pages += [Page(label, url, "member", True) for label, url in member]
    return pages + [Page(label, url, "admin", True) for label, url in admin]


def ext_routes(tour: Tour, target: Path) -> tuple:
    """Return the extension's GET routes as (label and URL pairs, templates of routes with parameters)."""
    board = tour.board
    routing = target / "config/routing.yml"
    plain, templates = [], []
    for name, route in ((yaml.safe_load(routing.read_text()) if routing.is_file() else None) or {}).items():
        route = route or {}
        methods = route.get("methods") or ["GET"]
        if "path" not in route or "GET" not in ([methods] if isinstance(methods, str) else methods):
            continue
        path = route["path"].lstrip("/")
        defaults = route.get("defaults") or {}
        params = re.findall(r"\{(\w+)\}", path)
        if params:
            templates.append((name, path))
        if all(p in defaults for p in params):
            plain.append((f"route {name}", board.route(re.sub(r"\{(\w+)\}", lambda m: str(defaults[m[1]]), path))))
        else:
            tour.check_by_hand(f"route {name} (/{path}) needs parameters: give it as LABEL=URL to have it opened")
    return plain, templates


def ext_modules(board: SeedBoard, namespace: str) -> list:
    """Return the extension's ACP, MCP and UCP module pages, every mode."""
    rows = board.sql("SELECT module_class, module_id, module_basename, module_mode FROM phpbb_modules "
                     "WHERE module_mode <> '' ORDER BY module_class, module_id")
    return [Page(f"{cls} {base.rsplit(chr(92), 1)[-1]} {mode}", f"{SCRIPTS[cls]}?i={mid}&mode={mode}&sid={{sid}}",
                 "admin")
            for cls, mid, base, mode in rows if base.lstrip("\\").startswith(namespace)]


def set_config(board: SeedBoard, values: dict) -> None:
    """Change phpBB settings through phpBB, so its cache follows."""
    data = base64.b64encode(json.dumps(values).encode()).decode()
    board.php("global $config; foreach (json_decode(base64_decode('" + data + "'), true) as $n => $v)"
              " { $config->set($n, $v); }", check=True)


class BoardConfig:
    """phpBB's config table: what it held at the start, and what changed since."""

    def __init__(self, board: SeedBoard) -> None:
        self.board = board
        rows = board.sql("SELECT config_name, config_value, is_dynamic FROM phpbb_config")
        self.start = {name: str(value) for name, value, _ in rows}
        # Counters and times phpBB changes by itself
        self.moving = {name for name, _, dynamic in rows if str(dynamic) == "1"}

    def changed(self, base: dict) -> dict:
        """Return the settings that differ from base, with their new values."""
        rows = self.board.sql("SELECT config_name, config_value FROM phpbb_config")
        return {name: str(value) for name, value in rows
                if name not in self.moving and base.get(name) != str(value)}

    def restore(self, base: dict) -> None:
        """Put every setting that differs from base back."""
        values = {name: base[name] for name in self.changed(base) if name in base}
        if values:
            set_config(self.board, values)

    def named_like(self, field: str) -> list:
        """Return the settings a form field may save: NAME, config[NAME] or PREFIX_NAME."""
        name = re.sub(r"^config\[(\w+)\]$", r"\1", field)
        return [key for key in self.start if key == name or key.endswith(f"_{name}")]


def save_form(tour: Tour, page: Page, number: int, name: str = "", value: str = "") -> None:
    """Save one form of an ACP page, with one choice changed when a name is given."""
    tab = tour.tab("admin", "desktop")
    tab.goto(tour.full_url(page), wait_until="load")
    tab.wait_for_timeout(FORM_WAIT_MS)
    with tab.expect_navigation(wait_until="load"):
        tab.evaluate(SAVE_FORM, [number, name, value])


def learn_settings(tour: Tour, config: BoardConfig, page: Page, number: int, choices: dict) -> tuple:
    """Save a form with each choice and read which settings change.

    Returns ({setting: [values]}, states, fields that changed no setting).
    states holds (label, {setting: value}) for a choice that changes several
    settings at once.
    """
    settings: dict = {}
    states: list = []
    unknown: list = []
    # Saving can fill in settings nobody changed, and some change with every save
    save_form(tour, page, number)
    base = {**config.start, **config.changed(config.start)}
    save_form(tour, page, number)
    noise = set(config.changed(base))
    for name, field in choices.items():
        others = [value for value in dict.fromkeys(field["values"]) if value != field["now"]]
        known = False
        for n, value in enumerate(others):
            save_form(tour, page, number, name, value)
            changes = {key: new for key, new in config.changed(base).items() if key not in noise}
            if not changes:
                # It may have been saved somewhere else than in phpBB's config table
                if field["now"] is not None:
                    save_form(tour, page, number, name, field["now"])
                continue
            known = True
            config.restore(base)
            if len(changes) > 1:
                states.append((f"{name}={value}", changes))
                continue
            (key, saved), = changes.items()
            values = settings.setdefault(key, [base.get(key, "")])
            values.append(saved)
            if saved == value:
                # Saved as it is in the list, so the other choices need no saving
                values += others[n + 1:]
                break
        if not known and others:
            unknown.append(name)
    return settings, states, unknown


def read_forms(tour: Tour, pages: list, config: BoardConfig) -> tuple:
    """Read the ACP forms on these pages.

    Returns the settings found, as {setting: [values]}, the states that change
    several settings at once, and the text fields, as (page, field name)
    pairs. A form is saved to learn its settings when it has phpBB's usual
    submit button and a field named like a setting; other forms may add or
    delete things, so they are left alone.
    """
    settings: dict = {}
    states: list = []
    fields: list = []
    for page in pages:
        if (page.who, page.url) in tour.away:
            continue
        tab = tour.tab("admin", "desktop")
        tab.goto(tour.full_url(page), wait_until="load")
        forms = tab.evaluate(FORM_STATE)
        fields += [(page, name) for name in dict.fromkeys(name for form in forms for name in form["text"])]
        for number, form in enumerate(forms):
            choices = form["choices"]
            if not choices:
                continue
            likely = {key for name in [*choices, *form["text"]] for key in config.named_like(name)}
            if not form["submit"] or not likely:
                print(f"  [note] {page.label}: no settings among {', '.join(choices)}")
                continue
            config.moving -= likely
            try:
                found, several, unknown = learn_settings(tour, config, page, number, choices)
            except PlaywrightError as e:
                tour.check_by_hand(f"{page.label}: its form could not be saved: {str(e).splitlines()[0][:160]}")
                continue
            finally:
                config.restore(config.start)
            for key, values in found.items():
                settings[key] = list(dict.fromkeys([*settings.get(key, []), *values]))
            states += several
            if found:
                print(f"  [settings] {page.label}: {', '.join(found)}")
            if unknown:
                tour.check_by_hand(f"{page.label}: changing {', '.join(unknown)} and saving changes no setting")
    return settings, states, fields


def setting_states(settings: dict, config: dict) -> list:
    """Return (label, {setting: value}) for each choice, then all on and all off."""
    states = [(f"{name}={value}", {name: value}) for name, values in settings.items() for value in values
              if value != config.get(name)]
    # A checkbox that is off may be saved as nothing
    switches = {name: "" if "" in values else "0" for name, values in settings.items()
                if set(values) in ({"0", "1"}, {"", "1"})}
    if len(switches) > 1:
        states += [("every yes-no setting on", dict.fromkeys(switches, "1")),
                   ("every yes-no setting off", dict(switches))]
        # A setting that only works while another one is off, or on its own
        states += [(f"only {name} on", {**switches, name: "1"}) for name in switches]
    return states


def tour_pages(tour: Tour, pages: list) -> dict:
    """Open every page at both widths; return the problems of phpBB's pages for a second look."""
    suspects: dict = {}
    for page in pages:
        away = tour.leads_away(page)
        if away and page.core:
            tour.problem(f"{page.who} {page.label} sends the visitor to another site: {away}")
        elif away:
            tour.check_by_hand(f"{page.who} {page.label} leads to another site: {away}")
        for width in VIEWPORTS if not away else ():
            found = tour.look(page, width, f"{page.who} {page.label} {width}")
            refused = [item for item in found if page.route and item in REFUSED]
            if refused:
                tour.check_by_hand(f"{page.who} {page.label} answers {refused[0]}: right if it needs a permission "
                                   "or an address; give one that works as LABEL=URL")
                found = [item for item in found if item not in refused]
            if refused and not found:
                continue
            if found == [MODULE_OFF]:
                tour.check_by_hand(f"{page.who} {page.label} is hidden by phpBB (\"{MODULE_OFF}\"): right if the "
                                   "extension only shows it sometimes; open it then")
            elif not found:
                print(f"  [ok] {page.who} {page.label} ({width})")
            elif page.core:
                suspects[(page, width)] = found
            else:
                for item in found:
                    tour.problem(f"{page.who} {page.label} ({width}): {item}")
    return suspects


def judge_suspects(tour: Tour, ext: str, suspects: dict) -> None:
    """Open phpBB's pages that had problems without the extension; what is left is the extension's."""
    if not suspects:
        return
    out = tour.board.cli("extension:disable", ext)
    try:
        if "Successfully" not in out:
            tour.problem(f"disabling failed: {out.strip()[-300:]}")
            return
        tour.board.purge_cache()
        for (page, width), found in suspects.items():
            without = tour.look(page, width)
            for item in found:
                if item in without:
                    print(f"  [phpBB's own] {page.who} {page.label} ({width}): {item}")
                else:
                    tour.problem(f"{page.who} {page.label} ({width}): {item}")
    finally:
        out = tour.board.cli("extension:enable", ext)
        tour.board.purge_cache()
        if "Successfully" not in out and "already enabled" not in out:
            tour.problem(f"enabling again failed: {out.strip()[-300:]}")


def working_pages(tour: Tour, pages: list) -> list:
    """Return the pages that work as the board is now, so a page that already fails is not reported again."""
    working = []
    for page in pages:
        if page.click:
            continue
        found = tour.fetch(page.who, page.url)
        if found:
            print(f"  [skip] {page.who} {page.label} does not work as the board is now: {found}")
        else:
            working.append(page)
    return working


def try_settings(tour: Tour, states: list, pages: list, shot_labels: list, config: BoardConfig) -> None:
    """Reload the board pages with each state of the settings; put the settings back afterwards."""
    before = {name: config.start[name] for _, values in states for name in values if name in config.start}
    pages = working_pages(tour, pages)
    try:
        for label, values in states:
            # Always start from the settings the board had
            set_config(tour.board, {**before, **values})
            bad = [f"{page.who} {page.label}: {found}" for page in pages
                   for found in [tour.fetch(page.who, page.url)] if found]
            for item in bad:
                tour.problem(f"with {label}, {item}")
            if not bad:
                print(f"  [ok] {label}")
            for page in pages:
                if page.label in shot_labels and (page.who, page.url) not in tour.away:
                    for item in tour.look(page, "desktop", f"{label} {page.who} {page.label}"):
                        print(f"  [look] with {label}, {page.who} {page.label}: {item}")
    finally:
        set_config(tour.board, before)
        config.restore(config.start)


def try_odd_input(tour: Tour, templates: list, modules: list, fields: list, pages: list,
                  config: BoardConfig) -> None:
    """Send bad values to the extension's routes, modules and ACP text fields."""
    pages = working_pages(tour, pages)
    modules = working_pages(tour, modules)
    for name, path in templates:
        bad = [f"{value}: {found}" for value in ODD_ROUTE_VALUES
               for found in [tour.fetch("guest", tour.board.route(re.sub(r"\{\w+\}", lambda _: value, path)))] if found]
        for item in bad:
            tour.problem(f"route {name} with {item}")
        if not bad:
            print(f"  [ok] route {name}: {len(ODD_ROUTE_VALUES)} bad addresses")
    for page in modules:
        bad = [f"{query}: {found}" for query in ODD_QUERIES
               for found in [tour.fetch("admin", f"{page.url}&{query}")] if found]
        for item in bad:
            tour.problem(f"{page.label} with {item}")
        if not bad:
            print(f"  [ok] {page.label}: {len(ODD_QUERIES)} bad addresses")
    tab = tour.tab("admin", "desktop")
    for page, field in fields:
        problems = len(tour.problems)
        for value in ODD_FIELD_VALUES:
            what = f"{page.label}, field {field} set to {value[:40]!r}"
            try:
                tab.goto(tour.full_url(page), wait_until="load")
                tab.wait_for_timeout(FORM_WAIT_MS)
                with tab.expect_navigation(wait_until="load") as answer:
                    tab.evaluate(SUBMIT_FIELD, [field, value])
                status = answer.value.status if answer.value else 0
                match = ERROR_TEXT.search(tab.inner_text("body"))
                if status >= 500 or match:
                    tour.problem(f"{what}: HTTP {status} {match.group(0)[:160] if match else ''}".rstrip())
                if tab.locator(f"b.{RAW_MARK}").count():
                    tour.problem(f"{what}: the answer shows it as HTML")
                if value == RAW_HTML:
                    for other in [page, *pages]:
                        found = tour.fetch(other.who, other.url)
                        if found:
                            tour.problem(f"{what}: {other.who} {other.label}: {found}")
            except PlaywrightError as e:
                tour.problem(f"{what}: no answer: {str(e).splitlines()[0][:160]}")
        # A bad value one field accepted must not spoil the next field's test
        config.restore(config.start)
        if len(tour.problems) == problems:
            print(f"  [ok] {page.label}, field {field}: {len(ODD_FIELD_VALUES)} odd values")


def parse_setting(spec: str) -> tuple:
    """Split NAME=VALUE[,VALUE...] into (name, [values])."""
    name, sep, values = spec.partition("=")
    if not sep or not re.fullmatch(r"\w+", name):
        raise argparse.ArgumentTypeError(f"expected NAME=VALUE[,VALUE...], got {spec!r}")
    return name, values.split(",")


def parse_ext(name: str) -> str:
    """Check an extension name is vendor/name."""
    if not re.fullmatch(r"[a-z0-9_]+/[a-z0-9_]+", name):
        raise argparse.ArgumentTypeError(f"expected vendor/name, got {name!r}")
    return name


def run(tour: Tour, ext: str, args: argparse.Namespace) -> None:
    """Run every part of the tour for one extension."""
    board = tour.board
    config = BoardConfig(board)
    for name, _ in args.setting:
        if name not in config.start:
            raise SystemExit(f"error: --setting {name}: the board has no such setting")
    routes, templates = ext_routes(tour, board.root / "ext" / ext)
    modules = ext_modules(board, ext.replace("/", "\\") + "\\")
    core = core_pages(board)
    extra = [Page(label, url, who) for label, url in args.pages
             for who in (("admin",) if "{sid}" in url else ("guest", "member"))]
    route_pages = [Page(label, url, who, route=True) for label, url in routes for who in ("guest", "member")]

    print("-- every page")
    suspects = tour_pages(tour, core + route_pages + modules + extra)
    errors = board.php_errors()
    judge_suspects(tour, ext, suspects)
    for error in errors[:10]:
        tour.problem(f"PHP error log: {error[:300]}")

    print("-- the settings on the extension's ACP pages")
    acp = [p for p in modules + extra if p.who == "admin" and p.url.startswith("adm/")]
    settings, several, fields = read_forms(tour, acp, config)
    settings.update(dict(args.setting))
    front = [p for p in core if p.who != "admin"] + route_pages + [p for p in extra if p.who != "admin"]
    states = setting_states(settings, config.start) + several
    if states:
        print(f"-- {len(states)} states of the settings")
        try_settings(tour, states, front, args.setting_shots, config)
    if args.odd_input:
        print("-- odd input")
        try:
            try_odd_input(tour, templates, modules, fields, front, config)
        finally:
            config.restore(config.start)
    for error in sorted(set(board.php_errors()) - set(errors))[:10]:
        tour.problem(f"PHP error log: {error[:300]}")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Open every page a phpBB extension can touch on a seed-forum board, save a picture of each, "
                    "and look for anything broken. Then try every choice of its settings.",
        epilog="Example: page_tour.py phpbbmodders/nationalflags -s ~/boards/33-sqlite -p 8130 -o ~/tour-33 -i "
               "'one flag=app.php/flags/US'. Exit status: 0 nothing found, 1 a problem was found, 2 bad arguments. "
               "Look at every picture in index.html as well: the script can't tell whether a page looks right.")
    ap.add_argument("extension", type=parse_ext, metavar="VENDOR/NAME",
                    help="the extension's composer name; it must be enabled on the board")
    ap.add_argument("pages", nargs="*", type=parse_page, metavar="LABEL=URL",
                    help="more pages to open, URL relative to the board root, such as a route with parameters or "
                         "an ACP add or edit form; a URL with {sid} is opened as the admin with the ACP unlocked, "
                         "any other as a guest and as a member")
    ap.add_argument("-s", "--seed-board", metavar="BOARD_ROOT", required=True,
                    help="installed seed-forum board to use, for example one kept by db-matrix.sh --keep")
    ap.add_argument("-o", "--out", metavar="DIR", required=True,
                    help="folder for the pictures and index.html; created if needed, must be empty or an earlier "
                         "tour's folder")
    ap.add_argument("-p", "--port", type=int, default=8083,
                    help="the board's own server_port, for the temporary web server (default: 8083)")
    ap.add_argument("-i", "--odd-input", action="store_true",
                    help="also send bad values to the extension's routes, modules and ACP text fields; this can "
                         "leave data on the board")
    ap.add_argument("-t", "--setting", action="append", type=parse_setting, default=[], metavar="NAME=VALUE[,VALUE]",
                    help="also try these values of a setting that has no list or yes/no choice in the ACP; "
                         "repeat for more settings")
    ap.add_argument("-l", "--setting-shots", action="append", default=[], metavar="LABEL",
                    help="also save a picture of this page (such as 'topic' or 'profile') with every choice of the "
                         "settings; repeat for more pages")
    ap.add_argument("--seed-forum", metavar="DIR", default=str(Path(__file__).resolve().parents[2] / "seed-forum"),
                    help="seed-forum checkout (default: seed-forum next to this repository)")
    args = ap.parse_args()
    # Show each line at once, also when the output goes to a file
    sys.stdout.reconfigure(line_buffering=True)

    out = Path(args.out).expanduser().resolve()
    index = out / "index.html"
    # Old pictures are deleted, so only reuse a folder this script made
    if out.is_dir() and any(out.iterdir()) and not (index.is_file() and INDEX_MARK in index.read_text()):
        ap.error(f"--out {out} is not empty and is not an earlier tour's folder")
    board = SeedBoard(args.seed_board, args.port, args.seed_forum)
    rows = board.sql("SELECT ext_active FROM phpbb_ext WHERE ext_name = ?", (args.extension,))
    if not rows or str(rows[0][0]) != "1":
        print(f"error: {args.extension} is not enabled on {board.root}", file=sys.stderr)
        return 1
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.png"):
        old.unlink()

    title = f"{args.extension} on phpBB {board.version}"
    print(f"== {title}, {board.root}")
    remove_member = ("$db->sql_query('SELECT user_id FROM ' . USERS_TABLE . \" WHERE username_clean = '"
                     + MEMBER + "'\"); $id = (int) $db->sql_fetchfield('user_id');"
                     " if ($id) { user_delete('remove', [$id]); }")
    # The board may still hold code and templates compiled from other files of the extension
    board.purge_cache()
    board.php(remove_member, check=True)
    board.add_user(MEMBER, board.admin_password)
    try:
        with board.serve(), sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except PlaywrightError:
                print("error: Playwright's Chromium is missing; run: python3 -m playwright install chromium",
                      file=sys.stderr)
                return 1
            tour = Tour(board, browser, out)
            try:
                tour.login(board.admin_password)
                run(tour, args.extension, args)
            finally:
                tour.write_index(title)
                browser.close()
    finally:
        board.php(remove_member, check=True)
    if tour.by_hand:
        print(f"== {len(tour.by_hand)} thing(s) to check by hand:")
        for item in tour.by_hand:
            print(f"  {item}")
    print(f"== {len(tour.problems)} problem(s), {len(tour.shots)} pictures to look at: {out / 'index.html'}")
    return 1 if tour.problems else 0


if __name__ == "__main__":
    sys.exit(main())

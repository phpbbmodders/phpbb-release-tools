#!/usr/bin/env python3
"""
Take documentation screenshots of a phpbbmodders extension or style on a local test board.

Installs the extension or style from git into a clean copy of the board
(created by setup-board.sh), renames the board to "Example board", serves
it, and saves PNG screenshots with Playwright (Chromium, English). An
extension is shown in prosilver, with its board and ACP pages; a style is
made every user's style and shown on board pages. The pages are listed in
SHOTS below, keyed by an extension's composer name or a style's name from
style.cfg; add an entry for a new project. Restores the board afterwards.

With --seed-board the screenshots are taken on an installed seed-forum board
instead, with the extension already enabled on it: a phpBB 4.0 board, or one
built from an open phpbb/phpbb pull request (db-matrix.sh -P N -k builds and
keeps one). That board is not reset; only its name is changed for the
screenshots and put back afterwards.

The first run installs Playwright's Chromium into the user's cache.

Exit status: 0 if every screenshot was saved, 1 if any failed, 2 for bad arguments.
"""
import argparse
import json
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _venv import ensure_venv  # noqa: E402

ensure_venv()

import requests  # noqa: E402
from playwright.sync_api import Browser, Error as PlaywrightError, sync_playwright  # noqa: E402

from _board import Board, SeedBoard, ext_name, is_style, parse_spec, required_packages, style_cfg  # noqa: E402

BOARD_NAME = "Example board"
BOARD_DESCRIPTION = "A phpBB board"
DESKTOP = {"width": 1280, "height": 900}
PHONE = {"width": 390, "height": 844}
TIMEOUT_MS = 30000
IMPORT_TIMEOUT_MS = 180000  # a whole Knowledge Base import


class Shooter:
    """Saves screenshots of board pages as a guest or as the admin."""

    def __init__(self, board: Board, browser: Browser, out_dir: Path) -> None:
        self.board = board
        self.browser = browser
        self.out_dir = out_dir
        self.saved: list = []
        self.failed: list = []
        self.cleanup: list = []  # files and folders to delete once the screenshots are taken
        self._admin_sid = ""
        self._admin_cookies: list = []
        self._admin_agent = ""

    def admin_sid(self) -> str:
        """Log the admin in, ACP included, once; return the session id."""
        if not self._admin_sid:
            session = requests.Session()
            self._admin_sid = self.board.login(session, acp=True)
            # phpBB checks the browser string against the one that logged in.
            self._admin_agent = session.headers["User-Agent"]
            self._admin_cookies = [{"name": c.name, "value": c.value, "domain": "localhost", "path": "/"}
                                   for c in session.cookies]
        return self._admin_sid

    def shot(self, name: str, url: str, admin: bool = False, phone: bool = False,
             selector: str = "", prepare: Callable = None, full_page: bool = False,
             session: requests.Session = None, until: str = "") -> None:
        """Save one screenshot as OUT_DIR/NAME.png.

        url is relative to the board root. With admin=True the admin's session
        is used and {sid} in url is replaced by its session id. session, a
        requests session logged in with Board.login(), shows the page as that
        member instead. selector crops
        the image to that element, or with until to the area from that element
        to the until element; prepare(page) runs before the capture, for
        example to open a tab or wait for results loaded by JavaScript.
        full_page captures the whole page instead of the visible window.
        """
        if admin:
            url = url.replace("{sid}", self.admin_sid())
        # UTC, so pages that guess the timezone in the browser don't show this machine's own
        options = {"viewport": PHONE if phone else DESKTOP, "locale": "en-GB", "timezone_id": "UTC",
                   "device_scale_factor": 1, "is_mobile": phone, "has_touch": phone}
        if admin:
            options["user_agent"] = self._admin_agent
        elif session is not None:
            # phpBB checks the browser string against the one that logged in.
            options["user_agent"] = session.headers["User-Agent"]
        context = self.browser.new_context(**options)
        if admin:
            context.add_cookies(self._admin_cookies)
        elif session is not None:
            context.add_cookies([{"name": c.name, "value": c.value, "domain": "localhost", "path": "/"}
                                 for c in session.cookies])
        page = context.new_page()
        page.set_default_timeout(TIMEOUT_MS)
        target = self.out_dir / f"{name}.png"
        try:
            response = page.goto(f"{self.board.base}/{url}", wait_until="networkidle")
            if response is None or response.status >= 400:
                raise RuntimeError(f"HTTP {response.status if response else 'no response'}")
            if prepare:
                prepare(page)
            if selector and until:
                boxes = [page.locator(s).first.bounding_box() for s in (selector, until)]
                if None in boxes:
                    raise RuntimeError(f"{selector} or {until} is not visible")
                left, top = min(b["x"] for b in boxes), min(b["y"] for b in boxes)
                page.screenshot(path=str(target), full_page=True, clip={
                    "x": left, "y": top, "width": max(b["x"] + b["width"] for b in boxes) - left,
                    "height": max(b["y"] + b["height"] for b in boxes) - top})
            elif selector:
                page.locator(selector).first.screenshot(path=str(target))
            else:
                page.screenshot(path=str(target), full_page=full_page)
            self.saved.append(target)
            print(f"  [ok] {target.name}")
        except (PlaywrightError, RuntimeError) as e:
            self.failed.append(name)
            print(f"  [FAIL] {name}: {str(e).splitlines()[0][:200]}")
        finally:
            context.close()


# -- screenshots, one function per project ----------------------------------

def busiest_forum_and_topic(board: Board) -> tuple:
    """The forum with the most topics and the topic with the most replies, so pages show real content."""
    forum = board.sql("SELECT forum_id FROM phpbb_forums WHERE forum_type = 1 "
                      "ORDER BY forum_topics_approved DESC, forum_id LIMIT 1")[0][0]
    topic = board.sql("SELECT topic_id FROM phpbb_topics "
                      "ORDER BY topic_posts_approved DESC, topic_id LIMIT 1")[0][0]
    return forum, topic


def shots_documentation(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/documentation: needs --build, a phpbbdocs-hugo build."""
    if not args.build:
        raise SystemExit("error: phpbbmodders/documentation needs --build DIR, a phpbbdocs-hugo build")
    path = board.sql("SELECT config_value FROM phpbb_config "
                     "WHERE config_name = 'phpbbmodders_documentation_docs_path'")[0][0]
    build = board.root / path
    shutil.rmtree(build, ignore_errors=True)
    shutil.copytree(args.build, build)
    shoot.cleanup.append(build)
    requests.get(f"{board.base}/index.php")  # runs the permission sync left pending by the install
    board.purge_cache()

    page = "app.php/documentation/en/userguide/user_permissions"
    shoot.shot("documentation-page", page)
    def show_article(p) -> None:
        # On a phone the sidebar comes first; show the article instead.
        p.locator(".documentation-main").scroll_into_view_if_needed()
    shoot.shot("documentation-page-phone", page, phone=True, prepare=show_article)
    shoot.shot("documentation-navbar", "index.php", selector="#page-header")

    def wait_for_results(p) -> None:
        p.wait_for_selector(".doc-search-results li")
    shoot.shot("documentation-search", "app.php/documentation-search/en?q=permissions&js=1",
               prepare=wait_for_results)

    shoot.shot("documentation-acp-settings",
               "adm/index.php?i=-phpbbmodders-documentation-acp-main_module&mode=settings&sid={sid}",
               admin=True)

    guests = board.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'GUESTS'")[0][0]

    def open_misc_tab(p) -> None:
        # Advanced permissions, Misc category, where the documentation permissions are listed.
        p.locator("a[onclick*='swap_options'], a:has-text('Advanced Permissions')").first.click()
        p.locator("li[id^='tab'] a:has-text('Misc'), a:has-text('Misc')").first.click()
    shoot.shot("documentation-acp-permissions",
               f"adm/index.php?i=acp_permissions&mode=setting_group_global&group_id[0]={guests}&type=u_&sid={{sid}}",
               admin=True, prepare=open_misc_tab, selector="fieldset:has(legend:has-text('Guests'))")


def shots_prominodeux(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """ProMinoDeux style: the main board pages, on desktop and phone. Use --seed for real content."""
    forum, topic = busiest_forum_and_topic(board)
    shoot.shot("prominodeux-index", "index.php")
    shoot.shot("prominodeux-viewforum", f"viewforum.php?f={forum}")
    shoot.shot("prominodeux-viewtopic", f"viewtopic.php?t={topic}")
    shoot.shot("prominodeux-posting", f"posting.php?mode=reply&t={topic}&sid={{sid}}", admin=True)
    shoot.shot("prominodeux-index-phone", "index.php", phone=True)
    shoot.shot("prominodeux-viewtopic-phone", f"viewtopic.php?t={topic}", phone=True)


def php_string(text: str) -> str:
    """A PHP single-quoted string literal holding text exactly: no $ expansion, Unicode kept as is."""
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def shots_wiki(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/wiki: overview, articles, editing, approval, links between articles, moving, the
    lists of templates and categories, an infobox and navbox, the ACP Starter templates page, the notice
    and the lock for two people editing one article, and per-article edit protection."""
    def add_article(title: str, text: str, description: str = "", views: int = 0, sticky: int = 0,
                    approved: int = 1, days_ago: float = 0, edit_reason: str = "") -> int:
        """Store one article version as the edit form does: the text escaped as phpBB's request
        escapes what is typed (so an entity such as &#32; arrives as written), then parsed with
        the wiki's markup on, so categories and templates are read; return its id."""
        out = board.php(
            "$t = " + php_string(text) + "; $uid = $bit = ''; $flags = 0; $typed = $t;"
            "(new \\phpbb\\request\\type_cast_helper())->set_var($t, $typed, 'string', true);"
            "\\phpbbmodders\\wiki\\wiki\\markup::set_active(true);"
            "generate_text_for_storage($t, $uid, $bit, $flags, true, true, true);"
            "\\phpbbmodders\\wiki\\wiki\\markup::set_active(false);"
            "$when = time() - " + str(int(days_ago * 86400)) + ";"
            "$db->sql_query('INSERT INTO ' . $table_prefix . 'wiki_article ' . "
            "$db->sql_build_array('INSERT', ['article_title' => " + php_string(title) + ", 'article_url' => "
            + php_string(title) + ", 'article_text' => $t, 'bbcode_uid' => $uid, 'bbcode_bitfield' => $bit, "
            "'article_approved' => " + str(approved) + ", 'article_user_id' => 2, 'article_last_edit' => $when, "
            "'article_time_created' => $when, 'article_sources' => '', 'article_description' => "
            + php_string(description) + ", 'article_views' => " + str(views) + ", 'article_sticky' => "
            + str(sticky) + ", 'article_edit_reason' => " + php_string(edit_reason) + "]));"
            "echo $db->sql_nextid();",
            check=True)
        return int(out.strip().splitlines()[-1])

    add_article("Getting Started",
                "Welcome to the community wiki. Anyone can read it, and members can help keep it up to date."
                "\n\n[b]Where to begin[/b]\n[list]\n[*]New to the board? Read the [[Frequently Asked Questions]]."
                "\n[*]Installing the software yourself? Start with [[Installation]].\n[*]Writing posts? The "
                "[[Formatting Guide]] covers bold text, lists, links and code.\n[/list]\n\nEvery edit is kept, "
                "so nothing is lost: open [i]Versions[/i] on any article to see who changed what.",
                "A quick tour of the board and the wiki.", views=148, sticky=1, days_ago=12)
    add_article("Installation",
                "Before you start, read the [[Requirements]]. Then follow [[Upgrading]] if you already run an "
                "older version, or see the [[Troubleshooting|troubleshooting tips]] if something goes wrong."
                "\n\nOnce installed, the [[Configuration]] page explains every setting.",
                "Installing the software step by step.", views=96, days_ago=9)
    add_article("Requirements", "You need phpBB 3.3 and PHP 7.4 or later. See [[Installation]] for the next steps."
                "\n\n[[Category:Setup]]", "What your server needs.", views=64, days_ago=8)
    # A template, used in an article, for the list of templates; and a category with a page
    add_article("Template:Out of date",
                "<noinclude>Shows a notice that an article needs updating. Write it at the top of the "
                "article:\n\n{{Out of date|reason=the 2.0 release changed this}}</noinclude>"
                "<table><tr><td>[b]This article is out of date.[/b]{{#if:{{{reason|}}}|&#32;Reason: {{{reason}}}.}}"
                "</td></tr></table>",
                "A notice for articles that need updating", days_ago=7)
    add_article("Template:Start Guide",
                "<noinclude>A starting point for a new guide.</noinclude>== Before you start ==\n\n"
                "== Steps ==\n\n== See also ==",
                "A starting point for a guide", days_ago=7)
    add_article("Configuration", "{{Out of date|reason=the 2.0 release added settings}}\n\nEvery setting is "
                "described here. Return to [[Installation]].\n\n[[Category:Setup]]",
                "Every setting explained.", views=51, days_ago=6)
    add_article("Category:Setup", "Installing the software and getting it ready.",
                "Installing and configuring the software", days_ago=6)
    add_article("Frequently Asked Questions",
                "[b]How do I change my avatar?[/b]\nOpen the User Control Panel and choose Profile."
                "\n\n[[Category:Guides]]",
                "Common questions from new members.", views=23, days_ago=4)
    guide = ("Use [b]bold[/b] for emphasis, [i]italic[/i] for titles and [code]code[/code] for code."
             "\n\nSee the [[Getting Started]] page for more help.\n\n[[Category:Guides]]")
    active = add_article("Formatting Guide", guide, "How to format posts with BBCode.", views=37, days_ago=3)
    pending = add_article("Formatting Guide",
                          guide + "\n\nTo quote another post, click [i]Quote[/i] below it.",
                          "How to format posts with BBCode.", views=37, approved=0, days_ago=0.1,
                          edit_reason="Added a note about quoting")
    # An infobox, a navbox and centred text, as the starter templates draw them
    infobox = ('<table class="infobox"><caption>{{{title|}}}</caption>'
               '{{#if:{{{above|}}}|<tr><th colspan="2">{{{above}}}</th></tr>}}'
               + "".join('{{#if:{{{data%d|}}}|<tr><th>{{{label%d}}}</th><td>{{{data%d}}}</td></tr>}}' % (i, i, i)
                         for i in range(1, 6))
               + '</table>')
    def starter_file(name: str, text: str) -> str:
        """A starter template file: the attribution header the Starter templates page asks for, then text."""
        slug = name.replace(" ", "_")
        return ("<noinclude>\nSource: https://en.wikipedia.org/wiki/Template:" + slug + "\n"
                "Adapted by phpBB Modders.\nChanges: rewritten for the wiki.\n"
                "Licence: CC BY-SA 4.0, https://creativecommons.org/licenses/by-sa/4.0/\n</noinclude>" + text)
    # As if installed from the starter templates, so its file below shows as already installed
    infobox_page = starter_file("Infobox", infobox)
    add_article("Template:Infobox", infobox_page, "A box of facts at the right of an article", days_ago=5)
    navbox = ('<details class="navbox" open><summary>{{{title|}}}</summary><table>'
              + "".join('{{#if:{{{list%d|}}}|<tr><th>{{{group%d}}}</th><td>{{{list%d}}}</td></tr>}}' % (i, i, i)
                        for i in range(1, 4))
              + '</table></details>')
    add_article("Template:Navbox", "<noinclude>Links to related articles, in a box the reader can close."
                "</noinclude>" + navbox, "Links to related articles", days_ago=5)
    add_article("Wiki extension",
                "{{Infobox|title=Wiki|above=phpBB extension|label1=Version|data1=1.1.0-a2-dev|label2=Requires"
                "|data2=phpBB 3.3.19 or later|label3=Licence|data3=GPL-2.0|label4=Developer|data4=phpBB Modders}}"
                "The [b]Wiki[/b] extension adds a wiki to a phpBB board. Members write and edit articles, every "
                "edit is kept as a version, and moderators approve changes before they go live. Articles link to "
                "each other with [[Getting Started|double square brackets]], and templates such as the box on "
                "the right keep repeated content in one place.\n\n<center>[i]Every article can be changed, "
                "compared and restored.[/i]</center>\n\n{{Navbox|title=Wiki help|group1=Start|list1=[[Getting "
                "Started]] · [[Installation]] · [[Requirements]]|group2=Writing|list2=[[Formatting Guide]] · "
                "[[Frequently Asked Questions]]|group3=Settings|list3=[[Configuration]]}}",
                "What the wiki extension does.", views=12, days_ago=2)

    # Template files for the Starter templates page: two new, one the board already has, and one
    # whose page was edited on the board, so the list shows each kind of row
    files = {
        "Main": starter_file("Main", "[i]Main article: [[{{{1}}}]][/i]"),
        "Stub": starter_file("Stub", "<table><tr><td>[i]This article is a stub.[/i]</td></tr></table>"),
        "Infobox": infobox_page,
        "Out of date": starter_file("Out of date", "<table><tr><td>[b]This article may be out of date.[/b]"
                                    "</td></tr></table>"),
    }
    board.php("$dir = $phpbb_root_path . 'store/phpbbmodders_wiki/templates/';"
              "if (!is_dir($dir)) { mkdir($dir, 0777, true); }"
              "foreach (json_decode(" + php_string(json.dumps(files)) + ", true) as $name => $text) {"
              " file_put_contents($dir . $name . '.wiki', $text); }",
              check=True)
    board.purge_cache()

    shoot.shot("wiki-overview", "app.php/wiki/?sid={sid}", admin=True, full_page=True)
    shoot.shot("wiki-article-view", "app.php/wiki/Getting%20Started?sid={sid}", admin=True)
    shoot.shot("wiki-edit", "app.php/wiki/Getting%20Started?action=edit&sid={sid}", admin=True, full_page=True)
    # The first list on the overview is the pending one, shown to moderators.
    shoot.shot("wiki-pending-articles", "app.php/wiki/?sid={sid}", admin=True, selector=".forumbg")
    # From the live version to the pending edit, so the readable view shows what the edit adds
    shoot.shot("wiki-compare", f"app.php/wiki/Formatting%20Guide?action=compare&from={active}&to={pending}"
               "&sid={sid}", admin=True)

    def open_moderator_controls(p) -> None:
        p.click("#quickmod .dropdown-trigger")
        p.wait_for_selector("#quickmod .dropdown:visible")
    shoot.shot("wiki-moderator-controls", "app.php/wiki/Formatting%20Guide?action=versions&sid={sid}",
               admin=True, prepare=open_moderator_controls)

    # Requirements is linked from Installation and links back, so its page
    # shows both a link and the What links here list.
    shoot.shot("wiki-article-links", "app.php/wiki/Installation?sid={sid}", admin=True,
               selector=".panel.bg1")
    shoot.shot("wiki-what-links-here", "app.php/wiki/Requirements?sid={sid}", admin=True)

    # The lists of templates and categories, with their help box and first row open
    def open_help_and_first_row(p) -> None:
        p.evaluate("document.querySelectorAll('details').forEach((d, i) => { d.open = i < 2; })")
    shoot.shot("wiki-templates", "app.php/wiki/templates?sid={sid}", admin=True, full_page=True,
               prepare=open_help_and_first_row)
    shoot.shot("wiki-categories", "app.php/wiki/categories?sid={sid}", admin=True, full_page=True,
               prepare=open_help_and_first_row)
    shoot.shot("wiki-move", "app.php/wiki/Requirements?action=move&sid={sid}", admin=True)

    shoot.shot("wiki-infobox-navbox", "app.php/wiki/Wiki%20extension?sid={sid}", admin=True, full_page=True)
    shoot.shot("wiki-acp-starter-templates",
               "adm/index.php?i=-phpbbmodders-wiki-acp-templates_module&mode=settings&sid={sid}", admin=True,
               full_page=True)

    # Two people editing one article: the notice on the edit form, and with the lock, the page a
    # second editor gets. Only when the extension has the edit lock.
    has_lock = board.php("echo class_exists('\\\\phpbbmodders\\\\wiki\\\\wiki\\\\edit_lock') ? 'yes' : 'no';").strip().endswith("yes")
    if has_lock:
        # Another member, who has the article open; the board is restored from a clean copy each run
        other = int(board.php(
            "$id = user_add(['username' => 'Jane Editor', 'user_password' => '', 'user_email' => 'jane@example.com', "
            "'group_id' => 2, 'user_type' => USER_NORMAL, 'user_lang' => 'en', 'user_regdate' => time()]);"
            "echo $id;", check=True).strip().splitlines()[-1])

        def edit_conflict(mode: str, article: str) -> None:
            """Set the board's mode and record the other member as editing the article since a while ago."""
            board.php("$config->set('wiki_edit_conflict', " + php_string(mode) + ");"
                      "$db->sql_query('DELETE FROM ' . $table_prefix . 'wiki_edit_lock');"
                      "$db->sql_query('INSERT INTO ' . $table_prefix . 'wiki_edit_lock ' . $db->sql_build_array('INSERT', "
                      "['article_url' => " + php_string(article) + ", 'user_id' => " + str(other) + ", "
                      "'lock_time' => time() - 720, 'lock_expires' => time() + 1080, 'blocked_notified' => 1]));",
                      check=True)
            board.purge_cache()

        edit_conflict("notice", "Getting Started")
        shoot.shot("wiki-edit-notice", "app.php/wiki/Getting%20Started?action=edit&sid={sid}", admin=True,
                   selector="#postingbox")
        edit_conflict("lock", "Installation")
        shoot.shot("wiki-edit-locked", "app.php/wiki/Installation?action=edit&sid={sid}", admin=True)
        shoot.shot("wiki-acp-settings", "adm/index.php?i=-phpbbmodders-wiki-acp-main_module&mode=settings&sid={sid}",
                   admin=True, full_page=True)
        # Back to the default, with nobody editing, for the shots that follow
        board.php("$config->set('wiki_edit_conflict', 'notice');"
                  "$db->sql_query('DELETE FROM ' . $table_prefix . 'wiki_edit_lock');", check=True)

    # Per-article edit protection: the Protect article page with a group ticked, and the note on a
    # protected article. Only when the extension has protection.
    has_protection = board.php("echo class_exists('\\\\phpbbmodders\\\\wiki\\\\wiki\\\\protection') ? 'yes' : 'no';").strip().endswith("yes")
    if has_protection:
        # Configuration, protected for the global moderators
        board.php("$result = $db->sql_query('SELECT group_id FROM ' . GROUPS_TABLE . \" WHERE group_name = 'GLOBAL_MODERATORS'\");"
                  "$group_id = (int) $db->sql_fetchfield('group_id');"
                  "$db->sql_freeresult($result);"
                  "$db->sql_query('INSERT INTO ' . $table_prefix . 'wiki_article_protect ' . $db->sql_build_array('INSERT', "
                  "['article_url' => 'Configuration', 'group_id' => $group_id]));",
                  check=True)
        board.purge_cache()
        shoot.shot("wiki-protect", "app.php/wiki/Configuration?action=protect&sid={sid}", admin=True)
        shoot.shot("wiki-protected-article", "app.php/wiki/Configuration?sid={sid}", admin=True)
        # The lock beside a protected article's title in a list
        shoot.shot("wiki-protected-list", "app.php/wiki/recent-changes?sid={sid}", admin=True, selector=".forumbg")

    # A Start template that asks for its values before it fills a new article
    add_article("Template:Start Release",
                "<noinclude>A release note: asks for the version, the date and who made it.</noinclude>"
                "== Release {{{version|1.0}}} ==\nReleased on {{{date}}} by {{{1}}}.",
                "A release note", days_ago=4)
    board.purge_cache()
    shoot.shot("wiki-start-values", "app.php/wiki/Release%202.0?action=edit&start_from=Start%20Release&sid={sid}",
               admin=True, selector="#page-body")

    # The admin's own BBCodes, one of them made wiki-only. Only when the extension has the setting.
    has_wiki_only = board.php("echo class_exists('\\\\phpbbmodders\\\\wiki\\\\wiki\\\\wiki_only_bbcodes') ? 'yes' : 'no';").strip().endswith("yes")
    if has_wiki_only:
        board.php("$ids = [];"
                  "foreach ([['note=', '[note={SIMPLETEXT}]{TEXT}[/note]', '<div class=\"note\"><b>{SIMPLETEXT}</b> {TEXT}</div>', 'Note box: [note=Title]text[/note]'],"
                  " ['youtube', '[youtube]{URL}[/youtube]', '<a href=\"{URL}\">{URL}</a>', 'YouTube video: [youtube]link[/youtube]']] as $i => $b) {"
                  "  $ids[] = NUM_CORE_BBCODES + $i + 1;"
                  "  $db->sql_query('INSERT INTO ' . BBCODES_TABLE . ' ' . $db->sql_build_array('INSERT', ["
                  "    'bbcode_id' => NUM_CORE_BBCODES + $i + 1, 'bbcode_tag' => $b[0], 'bbcode_match' => $b[1], 'bbcode_tpl' => $b[2],"
                  "    'bbcode_helpline' => $b[3], 'display_on_posting' => 1, 'first_pass_match' => '', 'first_pass_replace' => '',"
                  "    'second_pass_match' => '', 'second_pass_replace' => '']));"
                  "}"
                  "$config->set('wiki_only_bbcodes', (string) $ids[0]);", check=True)
        board.purge_cache()
        shoot.shot("wiki-acp-bbcodes", "adm/index.php?i=-phpbbmodders-wiki-acp-bbcodes_module&mode=settings&sid={sid}",
                   admin=True, full_page=True)

    def highlight_button(p) -> None:
        p.add_style_tag(content=".bbcode-wikilink { outline: 3px solid #d31141; outline-offset: 2px; }")
    shoot.shot("wiki-link-button", "app.php/wiki/Requirements?action=edit&sid={sid}", admin=True,
               selector="#format-buttons", prepare=highlight_button)


# The Knowledge Base's example content, as PHP run inside the board. It makes categories
# and articles with the extension's own text formatter, indexes the live ones for search,
# gives the board two forums for the article announcements and the moderators' changelog,
# and posts three forum questions that the articles answer, so a board search for
# "backup" shows the Knowledge Base block beside forum posts.
KB_SEED_PHP = r"""
$data = json_decode(<<<'JSON'
@DATA@
JSON, true);
$language = $phpbb_container->get('language');
$language->add_lang(['acp/common', 'acp/forums']);
require_once $phpbb_root_path . 'includes/functions_acp.php';
require_once $phpbb_root_path . 'includes/functions_admin.php';
require_once $phpbb_root_path . 'includes/acp/acp_forums.php';
require_once $phpbb_root_path . 'includes/functions_posting.php';
require_once $phpbb_root_path . 'includes/functions_display.php';

$admin = $db->sql_fetchrow($db->sql_query("SELECT * FROM " . USERS_TABLE . " WHERE username = 'admin'"));
$user->data = array_merge($user->data, $admin, ['user_ip' => '127.0.0.1', 'is_registered' => true, 'is_bot' => false]);
$user->ip = '127.0.0.1';
$auth->acl($user->data);

$members = [$admin];
$result = $db->sql_query('SELECT * FROM ' . USERS_TABLE . ' WHERE user_type = 0 ORDER BY user_id LIMIT 2');
while ($row = $db->sql_fetchrow($result)) { $members[] = $row; }
$db->sql_freeresult($result);

// -- forums: announcement, changelog and the one the questions go in
function seed_forum($name, $desc) {
    global $phpbb_root_path;
    $acp_forums = new acp_forums();
    $d = ['parent_id' => 0, 'forum_type' => FORUM_POST, 'type_action' => '', 'forum_status' => ITEM_UNLOCKED,
        'forum_parents' => '', 'forum_name' => $name, 'forum_link' => '', 'forum_link_track' => false,
        'forum_desc' => $desc, 'forum_desc_uid' => '', 'forum_desc_options' => 7, 'forum_desc_bitfield' => '',
        'forum_rules' => '', 'forum_rules_uid' => '', 'forum_rules_options' => 7, 'forum_rules_bitfield' => '',
        'forum_rules_link' => '', 'forum_image' => '', 'forum_style' => 0, 'display_subforum_list' => true,
        'display_subforum_limit' => false, 'display_on_index' => true, 'forum_topics_per_page' => 0,
        'enable_indexing' => true, 'enable_icons' => true, 'enable_prune' => false, 'enable_post_review' => true,
        'enable_quick_reply' => false, 'enable_shadow_prune' => false, 'prune_days' => 7, 'prune_viewed' => 7,
        'prune_freq' => 1, 'prune_old_polls' => false, 'prune_announce' => false, 'prune_sticky' => false,
        'prune_shadow_days' => 7, 'prune_shadow_freq' => 1, 'forum_password' => '', 'forum_password_confirm' => '',
        'forum_password_unset' => false, 'forum_options' => 0, 'show_active' => true];
    $errors = $acp_forums->update_forum_data($d);
    if ($errors) { throw new RuntimeException('forum ' . $name . ': ' . implode(', ', $errors)); }
    // the permissions of the board's first forum, as the ACP's copy option gives
    copy_forum_permissions(2, $d['forum_id'], false);
    return (int) $d['forum_id'];
}
$announce_forum = seed_forum('Knowledge Base Comments', 'Discussion of the Knowledge Base articles.');
$changelog_forum = seed_forum('Knowledge Base Changelog', 'Moderators only: what changed in each article.');
$help_forum = seed_forum('Help and Questions', 'Ask the community for help.');
$groups = [];
$result = $db->sql_query("SELECT group_id, group_name FROM " . GROUPS_TABLE . " WHERE group_name IN ('ADMINISTRATORS', 'GLOBAL_MODERATORS')");
while ($row = $db->sql_fetchrow($result)) { $groups[$row['group_name']] = (int) $row['group_id']; }
$db->sql_freeresult($result);
$phpbb_container->get('config_text')->set('kb_team_groups', json_encode(array_values($groups)));
$config->set('kb_contact_group', isset($groups['GLOBAL_MODERATORS']) ? $groups['GLOBAL_MODERATORS'] : 0);
$config->set('kb_forum_id', $announce_forum);
$config->set('kb_anounce', 1);
$config->set('kb_changelog_forum_id', $changelog_forum);

// -- categories (nested set: left and right numbers run through the tree)
$categories_table = $phpbb_container->getParameter('tables.categories_table');
$articles_table = $phpbb_container->getParameter('tables.articles_table');
$ids = [];
$next = 1;
$walk = function (array $nodes, $parent) use (&$walk, &$next, &$ids, $db, $categories_table) {
    foreach ($nodes as $node) {
        $left = $next++;
        $db->sql_query('INSERT INTO ' . $categories_table . ' ' . $db->sql_build_array('INSERT', [
            'parent_id' => $parent, 'left_id' => $left, 'right_id' => 0, 'category_parents' => '',
            'category_name' => $node['name'], 'category_details' => $node['details']]));
        $id = (int) $db->sql_nextid();
        $ids[$node['key']] = $id;
        $walk(isset($node['children']) ? $node['children'] : [], $id);
        $db->sql_query('UPDATE ' . $categories_table . ' SET right_id = ' . $next++ . ' WHERE category_id = ' . $id);
    }
};
$walk($data['categories'], 0);

// -- articles
$kb = $phpbb_container->get('phpbbmodders.knowledgebase.inc');
$text = $phpbb_container->get('phpbbmodders.knowledgebase.article_text');
$search = $phpbb_container->get('phpbbmodders.knowledgebase.search.backend_factory')->get_active();
$now = time();
$article_ids = [];
foreach ($data['articles'] as $a) {
    $body = $a['text'];
    $uid = $bitfield = $options = '';
    $text->store($body, !empty($a['markdown']), $uid, $bitfield, $options);
    $author = $members[min($a['author'], count($members) - 1)];
    $written = $now - (int) ($a['days'] * 86400);
    $edited = empty($a['edited_days']) ? $written : $now - (int) ($a['edited_days'] * 86400);
    $db->sql_query('INSERT INTO ' . $articles_table . ' ' . $db->sql_build_array('INSERT', [
        'article_category_id' => $ids[$a['category']], 'approved' => $a['approved'], 'status' => $a['status'],
        'article_title' => $a['title'], 'article_description' => $a['description'], 'article_body' => $body,
        'bbcode_uid' => $uid, 'article_markdown' => empty($a['markdown']) ? 0 : 1,
        'author_id' => (int) $author['user_id'], 'author' => $author['username'], 'author_type' => 0,
        'article_date' => $written, 'edit_date' => $edited, 'views' => $a['views']]));
    $id = (int) $db->sql_nextid();
    $article_ids[$a['key']] = $id;
    if ($a['approved'] && $a['status'] == 2) {
        $plain = $a['text'];
        $title = $a['title'];
        $description = $a['description'];
        $search->index('add', $id, $plain, $title, $description, (int) $author['user_id']);
    }
    if (!empty($a['revision'])) {
        $kb->save_article_revision($id, ['article_title' => $a['title'], 'article_description' => $a['description'],
            'article_body' => $a['revision'], 'bbcode_uid' => '', 'bbcode_bitfield' => ''], (int) $author['user_id']);
    }
}
foreach ($ids as $key => $category_id) {
    $db->sql_query('UPDATE ' . $categories_table . ' SET number_articles = (SELECT COUNT(*) FROM ' . $articles_table
        . ' WHERE article_category_id = ' . $category_id . ' AND approved = 1 AND status = 2) WHERE category_id = ' . $category_id);
}

// -- forum questions the articles answer
function seed_post($poster, $forum, $subject, $message, $topic = 0) {
    global $db, $user, $auth;
    $keep = $user->data;
    $user->data = array_merge($keep, $poster, ['user_ip' => '127.0.0.1', 'is_registered' => true, 'is_bot' => false]);
    $auth->acl($user->data);
    $uid = $bitfield = '';
    $options = 0;
    generate_text_for_storage($message, $uid, $bitfield, $options, true, true, true);
    $d = ['forum_id' => $forum, 'topic_id' => $topic, 'topic_title' => $subject, 'icon_id' => 0,
        'poster_id' => (int) $poster['user_id'], 'enable_bbcode' => true, 'enable_smilies' => true, 'enable_urls' => true,
        'enable_sig' => false, 'message' => $message, 'message_md5' => md5($message), 'bbcode_uid' => $uid,
        'bbcode_bitfield' => $bitfield, 'enable_indexing' => true, 'notify' => false, 'notify_set' => false,
        'post_edit_locked' => false, 'topic_time_limit' => 0, 'topic_status' => ITEM_UNLOCKED, 'forum_name' => '',
        'force_approved_state' => ITEM_APPROVED];
    $poll = [];
    submit_post($topic ? 'reply' : 'post', $subject, '', POST_NORMAL, $poll, $d);
    $user->data = $keep;
    $auth->acl($user->data);
    return (int) $d['topic_id'];
}
foreach ($data['questions'] as $i => $q) {
    $asker = $members[1 + ($i % max(1, count($members) - 1))] ?? $admin;
    $topic = seed_post($asker, $help_forum, $q['title'], $q['question']);
    seed_post($admin, $help_forum, 'Re: ' . $q['title'], $q['answer'], $topic);
}
$config->set('kb_articles_per_page', 10);
echo "\nKB-CATEGORIES:" . json_encode($ids) . "\n";
"""

KB_CATEGORIES = [
    {"key": "start", "name": "Getting Started", "details": "First steps with the board.", "children": [
        {"key": "install", "name": "Installation", "details": "Install the board on your own server."},
        {"key": "first", "name": "First Steps", "details": "Accounts, forums and your first post."}]},
    {"key": "ops", "name": "Board Operations", "details": "Run, protect and recover a live community.", "children": [
        {"key": "backups", "name": "Backups and Recovery", "details": "Backup plans and restoration drills."},
        {"key": "security", "name": "Security", "details": "Permissions, updates and access control."}]},
    {"key": "ref", "name": "Reference", "details": "Commands, settings and terms."},
]

LIVE, PENDING, DRAFT = (2, 1), (0, 0), (4, 1)
# status values: 0 new, 2 active, 4 draft (see inc/functions_kb.php); each article is (status, approved)


def kb_article(key: str, category: str, title: str, description: str, text: str, days: float, views: int = 0,
               author: int = 0, markdown: bool = False, state: tuple = LIVE, edited_days: float = 0,
               revision: str = "") -> dict:
    """One example article for KB_SEED_PHP."""
    return {"key": key, "category": category, "title": title, "description": description, "text": text,
            "days": days, "views": views, "author": author, "markdown": markdown, "status": state[0],
            "approved": state[1], "edited_days": edited_days, "revision": revision}


KB_ARTICLES = [
    kb_article("backup", "backups", "Backing Up Your Board",
               "What to copy before an upgrade, and how to restore it.",
               "# Backing up your board\n\nA backup has two parts: the database and the files.\n\n## What to copy\n\n"
               "1. Export the **database** with your host's tools or `mysqldump`.\n"
               "2. Copy the `files/`, `store/` and `images/` folders and `config.php`.\n"
               "3. Keep the copy somewhere other than the server.\n\n## Restoring\n\nImport the database, put the "
               "folders back and purge the cache.\n\n```\nphp bin/phpbbcli.php cache:purge\n```\n\n"
               "See [Restore drills](#restoring) before you need it.", 9, 412, markdown=True, edited_days=1),
    kb_article("restore", "backups", "Restore Drills",
               "Practise a restore before an incident.",
               "[b]Restore drills[/b]\n\nA backup you have never restored is a guess.\n[list][*]Restore into a spare "
               "database.[*]Check that you can log in.[*]Note how long it took.[/list]", 14, 188, author=1),
    kb_article("opsoverview", "ops", "Running a Board Day to Day",
               "The routine jobs that keep a community healthy.",
               "Check the reports queue, read the error log and make sure last night's backup finished.",
               4, 76, author=1),
    kb_article("backupplan", "backups", "Choosing a Backup Schedule",
               "How often to take a backup, and how many to keep.",
               "Take a database backup every day and a file backup every week. Keep the last seven daily "
               "backups and the last four weekly ones.", 20, 97, author=2),
    kb_article("install", "install", "Installing the Board",
               "Step-by-step installation notes.",
               "# Installing the board\n\nUpload the files, open `install/` in your browser and follow the steps.\n\n"
               "Before you start, make a backup of anything already on the server.", 25, 640, markdown=True),
    kb_article("requirements", "install", "Server Requirements",
               "What your server needs.", "You need PHP 8.2 or later, a database and write access to a few folders.",
               27, 233, author=1),
    kb_article("welcome", "start", "Welcome to the Knowledge Base",
               "Start here.", "[b]Welcome![/b] These articles answer the questions members ask most.",
               30, 891),
    kb_article("accounts", "first", "Creating Your Account",
               "Register, confirm and set up your profile.",
               "Register from the link at the top of the board, confirm your e-mail address and fill in your profile.",
               28, 120, author=2),
    kb_article("permissions", "security", "Understanding Permissions",
               "Who can do what, and how to change it.",
               "# Permissions\n\nPermissions belong to groups. Give a group a right, and every member of it has "
               "that right.\n\nAlways **test** a change as an ordinary member.", 16, 301, markdown=True, author=1,
               edited_days=2),
    kb_article("updates", "security", "Keeping the Board Up to Date",
               "Why and how to upgrade.", "Install every security release as soon as it is out, and back up first.",
               11, 150),
    kb_article("commands", "ref", "Command Reference",
               "Commands for maintaining a board.",
               "[code]php bin/phpbbcli.php cache:purge\nphp bin/phpbbcli.php extension:enable vendor/name[/code]",
               33, 175, author=2),
    # waiting for review
    kb_article("pending1", "security", "Hardening Your Server",
               "Settings that make an attack harder.", "Draft text about server hardening, waiting for review.",
               0.5, 0, author=1, state=PENDING),
    kb_article("pending2", "security", "Glossary",
               "Short definitions of common terms.", "Short definitions of terms used on the board.", 0.2, 0,
               author=2, state=PENDING),
    # a live article with a revision waiting for review
    kb_article("withrevision", "first", "Writing Your First Post",
               "Start a topic and reply to one.", "Open a forum, choose New Topic, write your post and submit it.",
               6, 210, author=1,
               revision="Open a forum, choose New Topic, write your post and submit it. Use Preview first."),
    # the admin's own draft
    kb_article("draft", "install", "Moving to a New Server",
               "Notes for a later article.", "Notes about moving a board: copy the files, then the database.",
               0.1, 0, state=DRAFT),
]

KB_QUESTIONS = [
    {"title": "How do I back up my board before an upgrade?",
     "question": "I am about to upgrade and want a backup first. Is there a guide to backing up the database and "
                 "the files, and to restoring it afterwards?",
     "answer": "Yes, the Knowledge Base has an article on backing up your board and one on restore drills."},
    {"title": "Where is the installation guide?",
     "question": "I just downloaded the board and want to install it on my own server. Is there a guide for the "
                 "installation?",
     "answer": "See Installing the Board in the Knowledge Base."},
    {"title": "How often should I take a backup?",
     "question": "Is a weekly backup enough for a small board, or should I back up every day?",
     "answer": "Daily for the database is safer. The Knowledge Base explains a backup schedule."},
]


def shots_knowledgebase_import(board: Board, shoot: Shooter) -> None:
    """The ACP's Import page before, during and after importing the data of Kailey's Knowledge Base.

    Imports the data for real. Some thousands of articles are needed for the page to stop part way.
    """
    page = "adm/index.php?i=-phpbbmodders-knowledgebase-acp-import_module&mode=import&sid={sid}"

    def start(p) -> None:
        # The answer comes after a few seconds of importing
        p.click("input[name=start]")
        p.wait_for_selector("#kb_import_progress", timeout=IMPORT_TIMEOUT_MS)

    def finish(p) -> None:
        """Continue the import that start() left, and wait for the page to reload itself to the end."""
        if p.locator("input[name=continue]").count():
            p.click("input[name=continue]")
        p.wait_for_selector(".successbox", timeout=IMPORT_TIMEOUT_MS)

    shoot.shot("21-acp-import-waiting", page, admin=True, selector="#wrap")
    shoot.shot("22-acp-import-progress", page, admin=True, selector="#wrap", prepare=start)
    shoot.shot("23-acp-import-finished", page, admin=True, selector="#wrap", prepare=finish)


def shots_knowledgebase(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/knowledgebase: articles, the approval queue, search, the ACP, the recent changes page and the
    index introduction.

    Makes its own categories, articles and forum questions, so --seed is only needed for
    more forum content. The ACP pages are taken in full, so a new setting is not cut off.
    On a board where data of Kailey's Knowledge Base waits to be imported (--seed-board), only the ACP's Import
    page is taken.
    """
    if board.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'kb_kinerity_import'") == [("1",)]:
        shots_knowledgebase_import(board, shoot)
        return
    data = json.dumps({"categories": KB_CATEGORIES, "articles": KB_ARTICLES, "questions": KB_QUESTIONS})
    out = board.php(KB_SEED_PHP.replace("@DATA@", data), check=True)
    marker = [line for line in out.splitlines() if line.startswith("KB-CATEGORIES:")]
    if not marker:
        shown = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", out)).strip()
        raise RuntimeError(f"the Knowledge Base seed gave no category ids: {shown[:600]}")
    category = json.loads(marker[-1].split(":", 1)[1])
    # The extension's own table name: kb_articles in older builds, pmkb_articles now
    articles = board.php("echo $phpbb_container->getParameter('tables.articles_table');", check=True).strip()
    article = board.sql(f"SELECT article_id FROM {articles} WHERE article_title = 'Backing Up Your Board'")[0][0]
    board.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'kb_hierarchical_index'")
    board.purge_cache()

    kb = "app.php/knowledgebase"
    acp = "adm/index.php?i=-phpbbmodders-knowledgebase-acp-{}_module&mode={}&sid={{sid}}"
    shoot.shot("01-flat-index", f"{kb}?sid={{sid}}", admin=True)
    shoot.shot("02-article", f"{kb}/article?k={article}&sid={{sid}}", admin=True)
    shoot.shot("03-manage-your-articles", f"{kb}/my_articles?sid={{sid}}", admin=True)
    shoot.shot("04-add-article", f"{kb}/posting?id={category['install']}&sid={{sid}}", admin=True)
    # One new article has a team and one has not, so the queue shows both sets of buttons.
    team = board.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'ADMINISTRATORS'")[0][0]
    assigned = board.sql(f"SELECT MIN(article_id) FROM {articles} WHERE status = 0")[0][0]
    if assigned is not None:
        board.sql(f"UPDATE {articles} SET assigned_team_id = ? WHERE article_id = ?", (team, assigned))
    shoot.shot("05-approval-queue", f"{kb}/queue?sid={{sid}}", admin=True)
    if assigned is not None:
        board.sql(f"UPDATE {articles} SET assigned_team_id = 0 WHERE article_id = ?", (assigned,))
    # The list of all articles, with one live article switched off for this picture.
    board.sql(f"UPDATE {articles} SET status = 3 WHERE article_id = ?", (article,))
    shoot.shot("24-queue-all-articles", f"{kb}/queue?filter=all&sid={{sid}}", admin=True, selector=".kb-listing")
    board.sql(f"UPDATE {articles} SET status = 2 WHERE article_id = ?", (article,))
    waiting = board.sql(f"SELECT MIN(article_id) FROM {articles} WHERE status = 0")[0][0]
    if waiting is not None:
        shoot.shot("19-approve-page", f"{kb}/approve?id={waiting}&sid={{sid}}", admin=True)
    shoot.shot("06-search-results", f"{kb}/search?keywords=backup&sid={{sid}}", admin=True)
    shoot.shot("07-acp-configuration", acp.format("config", "settings"), admin=True, full_page=True)
    shoot.shot("20-acp-review-setting", acp.format("config", "settings"), admin=True,
               selector="fieldset:has(#require_review)")
    shoot.shot("09-board-search-kb-block", "search.php?keywords=backup&sid={sid}", admin=True)
    shoot.shot("10-advanced-search-option", "search.php?sid={sid}", admin=True, selector=".panel:has(#kb_also)")
    shoot.shot("11-acp-search-settings", acp.format("search", "index"), admin=True, full_page=True)
    shoot.shot("12-recent-changes", f"{kb}/recent_changes?sid={{sid}}", admin=True)

    # The introduction above the index is off until switched on; its text is the default one stored on install.
    board.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'kb_intro_enabled'")
    board.purge_cache()
    shoot.shot("17-index-introduction", f"{kb}?sid={{sid}}", admin=True)
    shoot.shot("18-acp-introduction", acp.format("config", "settings"), admin=True,
               selector="fieldset:has(#intro_enabled)")
    board.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'kb_intro_enabled'")
    board.purge_cache()

    # The category tree is the one page that needs hierarchical browsing switched on.
    board.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'kb_hierarchical_index'")
    board.purge_cache()
    shoot.shot("08-category-tree", f"{kb}?sid={{sid}}", admin=True)


# Made-up values for the StopForumSpam screenshots. Nothing is ever sent to
# stopforumspam.com: the pages shown only read the board's own data and logs.
SFS_EXAMPLE_API_KEY = "0123456789abcdef"
SFS_EXAMPLE_POSTER_IP = "93.184.216.34"  # a public address, so posts can be reported


def enable_stopforumspam(board: Board) -> None:
    """Turn StopForumSpam on with an example API key, and give posts a public poster IP."""
    for name, value in (("allow_sfs", "1"), ("sfs_api_key", SFS_EXAMPLE_API_KEY)):
        board.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, name))
    board.sql("UPDATE phpbb_posts SET poster_ip = ?", (SFS_EXAMPLE_POSTER_IP,))
    board.purge_cache()
    # The admins-and-moderators list the ACP asks for when an API key is set;
    # built locally from the board's own groups, so staff can't be reported.
    board.php("$phpbb_container->get('phpbbmodders.stopforumspam.core.sfsgroups')->build_adminsmods_cache();", check=True)


def shots_stopforumspam_disapprove(board: Board, shoot: Shooter) -> None:
    """The 'Report the poster to Stop Forum Spam' option on the MCP disapprove form.

    Puts one reply into the moderation queue, opens its details in the MCP,
    presses Disapprove and captures the reason form with the new checkbox.
    The checkbox needs the mcp_approve_reason_after template event, added in
    phpBB 3.3.20-RC1; on an older board the shot is skipped with a note.
    """
    template = board.root / "styles/prosilver/template/mcp_approve.html"
    if "mcp_approve_reason_after" not in template.read_text(encoding="utf-8"):
        print("  [skip] stopforumspam-disapprove-report: this phpBB has no mcp_approve_reason_after event "
              "(added in 3.3.20-RC1)")
        return
    _, topic = busiest_forum_and_topic(board)
    rows = board.sql("SELECT post_id FROM phpbb_posts WHERE topic_id = ? AND post_id <> "
                     "(SELECT topic_first_post_id FROM phpbb_topics WHERE topic_id = ?) "
                     "ORDER BY post_id DESC LIMIT 1", (topic, topic))
    post = rows[0][0]
    board.sql("UPDATE phpbb_posts SET post_visibility = 0 WHERE post_id = ?", (post,))
    board.sql("UPDATE phpbb_topics SET topic_posts_approved = topic_posts_approved - 1, "
              "topic_posts_unapproved = topic_posts_unapproved + 1 WHERE topic_id = ?", (topic,))
    board.purge_cache()

    def open_disapprove_form(p) -> None:
        p.locator("input[name='action[disapprove]']").first.click()
        p.wait_for_selector("#sfs_report_disapproved")
        p.add_style_tag(content="#sfs_report_disapproved { outline: 3px solid #d31141; outline-offset: 2px; }")
    shoot.shot("stopforumspam-disapprove-report", f"mcp.php?i=queue&mode=approve_details&p={post}&sid={{sid}}",
               admin=True, selector="form#confirm", prepare=open_disapprove_form)


def shots_stopforumspam(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/stopforumspam: its ACP settings, the report button on posts, and reporting a poster
    when disapproving their post. Use --seed."""
    enable_stopforumspam(board)
    shoot.shot("stopforumspam-acp-settings",
               "adm/index.php?i=-phpbbmodders-stopforumspam-acp-stopforumspam_module&mode=settings&sid={sid}",
               admin=True, full_page=True)
    _, topic = busiest_forum_and_topic(board)
    def highlight_button(p) -> None:
        p.add_style_tag(content="li[id^='sfs'] .button { outline: 3px solid #d31141; outline-offset: 2px; }")
    shoot.shot("stopforumspam-report-button", f"viewtopic.php?t={topic}&sid={{sid}}", admin=True,
               selector=".post:has(li[id^='sfs'])", prepare=highlight_button)
    shots_stopforumspam_disapprove(board, shoot)
    shots_stopforumspam_queue(board, shoot)


def shots_stopforumspam_queue(board: Board, shoot: Shooter) -> None:
    """The MCP's Stop Forum Spam tab, listing posts held for approval (1.7.0+).

    Holds two example replies with made-up scores, one held on its score and
    one because Stop Forum Spam was down, so nothing is looked up.
    """
    if not board.sql("SELECT 1 FROM phpbb_config WHERE config_name = 'sfs_queue'"):
        print("  [skip] stopforumspam-mcp-queue: this version has no approval queue")
        return
    board.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'sfs_queue'")
    _, topic = busiest_forum_and_topic(board)
    posts = [r[0] for r in board.sql("SELECT post_id FROM phpbb_posts WHERE topic_id = ? AND post_visibility = 1 "
                                     "AND post_id <> (SELECT topic_first_post_id FROM phpbb_topics WHERE topic_id = ?) "
                                     "ORDER BY post_id ASC LIMIT 2", (topic, topic))]
    now = int(time.time())
    held = (
        # reason, checked, user name, email and IP frequency/confidence
        ("score", 7, (0, 0), (18, 80.0), (3, 41.7)),
        ("down", 0, (0, 0), (0, 0), (0, 0)),
    )
    for offset, (post, (reason, checked, name, email, ip)) in enumerate(zip(posts, held)):
        board.sql("UPDATE phpbb_posts SET post_visibility = 0 WHERE post_id = ?", (post,))
        board.sql("UPDATE phpbb_topics SET topic_posts_approved = topic_posts_approved - 1, "
                  "topic_posts_unapproved = topic_posts_unapproved + 1 WHERE topic_id = ?", (topic,))
        board.sql("INSERT INTO phpbb_sfs_queue (post_id, queue_time, queue_reason, queue_checked, username_freq, "
                  "username_conf, email_freq, email_conf, ip_freq, ip_conf) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (post, now - 600 * (offset + 1), reason, checked, *name, *email, *ip))
    board.purge_cache()
    shoot.shot("stopforumspam-mcp-queue", "mcp.php?i=-phpbbmodders-stopforumspam-mcp-queue_module&mode=queue&sid={sid}",
               admin=True, selector="#page-body")


def shots_banhammer(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/banhammer: its ACP settings with the ban list switch, and the ban list page.

    Turns the ban list on and bans two seeded members by username with
    phpBB's own user_ban(), so the page has rows. Use --seed.
    """
    board.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'bh_banlist_enable'")
    # Ordinary members only: not in any group that holds a moderator role (the seeded Staff group).
    members = [r[0] for r in board.sql("SELECT u.username FROM phpbb_users u WHERE u.user_type = 0 "
                                       "AND u.user_id NOT IN (SELECT ug.user_id FROM phpbb_user_group ug "
                                       "JOIN phpbb_acl_groups ag ON ag.group_id = ug.group_id "
                                       "JOIN phpbb_acl_roles r ON r.role_id = ag.auth_role_id "
                                       "WHERE r.role_type = 'm_') "
                                       "ORDER BY u.user_id DESC LIMIT 2")]
    for name, length, reason in zip(members, (0, 60 * 24 * 30), ("Spam links in signatures", "Repeated flaming")):
        board.php("user_ban('user', [" + php_string(name) + "], " + str(length) + ", '', false, "
                  "'Staff-only note', " + php_string(reason) + ");", check=True)
    board.purge_cache()
    shoot.shot("banhammer-acp-settings",
               "adm/index.php?i=-phpbbmodders-banhammer-acp-banhammer_module&mode=settings&sid={sid}",
               admin=True, full_page=True)
    shoot.shot("banhammer-banlist", "app.php/banlist?sid={sid}", admin=True)
    shots_banhammer_profile_and_queue(board, shoot, members)
    shots_banhammer_autoban(board, shoot, members)


def shots_banhammer_profile_and_queue(board: Board, shoot: Shooter, banned: list) -> None:
    """Ban Hammer's form on a member's profile, and its buttons on the MCP post-approval page.

    Uses a seeded ordinary member who isn't banned: opens their profile, clicks
    "Ban Hammer this user" to show the form, and captures it; then puts one of
    their posts into the moderation queue and captures the approval page's
    Ban Hammer buttons in its Moderator options panel.
    """
    placeholders = ", ".join("?" for _ in banned) or "''"
    rows = board.sql("SELECT u.user_id FROM phpbb_users u JOIN phpbb_posts p ON p.poster_id = u.user_id "
                     f"WHERE u.user_type = 0 AND u.username NOT IN ({placeholders}) "
                     "AND p.post_id NOT IN (SELECT topic_first_post_id FROM phpbb_topics) "
                     "AND u.user_id NOT IN (SELECT ug.user_id FROM phpbb_user_group ug "
                     "JOIN phpbb_acl_groups ag ON ag.group_id = ug.group_id "
                     "JOIN phpbb_acl_roles r ON r.role_id = ag.auth_role_id "
                     "WHERE r.role_type = 'm_') "
                     "GROUP BY u.user_id ORDER BY u.user_id DESC LIMIT 1", tuple(banned))
    if not rows:
        print("  [skip] banhammer-profile-form, banhammer-mcp-queue: no unbanned member with a reply; use --seed")
        return
    member = rows[0][0]

    def open_form(p) -> None:
        p.locator(".bh-click").first.click()
        p.wait_for_selector("#bh-options", state="visible")
    shoot.shot("banhammer-profile-form", f"memberlist.php?mode=viewprofile&u={member}&sid={{sid}}",
               admin=True, selector="div.panel:has(#bh-options)", prepare=open_form)

    post, topic = board.sql("SELECT post_id, topic_id FROM phpbb_posts WHERE poster_id = ? "
                            "AND post_id NOT IN (SELECT topic_first_post_id FROM phpbb_topics) "
                            "ORDER BY post_id DESC LIMIT 1", (member,))[0]
    board.sql("UPDATE phpbb_posts SET post_visibility = 0 WHERE post_id = ?", (post,))
    board.sql("UPDATE phpbb_topics SET topic_posts_approved = topic_posts_approved - 1, "
              "topic_posts_unapproved = topic_posts_unapproved + 1 WHERE topic_id = ?", (topic,))
    board.purge_cache()
    mod_options_panel = "xpath=//h3[normalize-space()='Moderator options']/ancestor::div[contains(@class, 'panel')][1]"
    shoot.shot("banhammer-mcp-queue", f"mcp.php?i=queue&mode=approve_details&p={post}&sid={{sid}}",
               admin=True, selector=mod_options_panel)


def shots_banhammer_autoban(board: Board, shoot: Shooter, banned: list) -> None:
    """Ban Hammer's automatic ban: its ACP settings, and the MCP message after the warning that bans.

    Sets the limit to 2 warnings with a 1-month ban and a reason for the user,
    gives a seeded member one active warning, then warns them again through
    the MCP form and captures the confirmation that says they were banned.
    Skipped on a Ban Hammer without the automatic ban (before 1.2.0-dev #52).
    """
    if not board.sql("SELECT 1 FROM phpbb_config WHERE config_name = 'bh_autoban_warnings'"):
        print("  [skip] banhammer-autoban-*: this Ban Hammer has no automatic ban")
        return
    set_config(board, {"bh_autoban_warnings": "2", "bh_autoban_time": "40320",
                       "bh_autoban_reason": "Too many warnings."})
    placeholders = ", ".join("?" for _ in banned) or "''"
    member = board.sql("SELECT u.user_id FROM phpbb_users u WHERE u.user_type = 0 "
                       f"AND u.username NOT IN ({placeholders}) "
                       "AND u.user_id NOT IN (SELECT ug.user_id FROM phpbb_user_group ug "
                       "JOIN phpbb_acl_groups ag ON ag.group_id = ug.group_id "
                       "JOIN phpbb_acl_roles r ON r.role_id = ag.auth_role_id "
                       "WHERE r.role_type = 'm_') "
                       "ORDER BY u.user_id DESC LIMIT 1", tuple(banned))[0][0]
    # One active warning from yesterday, so the MCP warning below is the second.
    board.sql("INSERT INTO phpbb_warnings (user_id, post_id, log_id, warning_time) VALUES (?, 0, 0, ?)",
              (member, int(time.time()) - 86400))
    board.sql("UPDATE phpbb_users SET user_warnings = 1 WHERE user_id = ?", (member,))
    board.purge_cache()

    def only_autoban_rows(p) -> None:
        # The automatic ban settings are the last four rows of the settings fieldset: hide the rest.
        p.evaluate("""() => {
            const rows = [...document.querySelector('fieldset:has(#autoban_warnings)').querySelectorAll(':scope > dl')];
            const first = rows.findIndex(dl => dl.querySelector('#autoban_warnings'));
            rows.slice(0, first).forEach(dl => { dl.style.display = 'none'; });
        }""")
    shoot.shot("banhammer-autoban-settings",
               "adm/index.php?i=-phpbbmodders-banhammer-acp-banhammer_module&mode=settings&sid={sid}",
               admin=True, selector="fieldset:has(#autoban_warnings)", prepare=only_autoban_rows)

    def warn_again(p) -> None:
        p.fill("textarea[name='warning']", "Third flame war this week.")
        p.wait_for_timeout(1500)  # phpBB rejects forms submitted within about a second of loading
        p.locator("input[name='action[add_warning]']").click()
        p.wait_for_selector("text=was banned automatically")
    shoot.shot("banhammer-autoban-confirm", f"mcp.php?i=warn&mode=warn_user&u={member}&sid={{sid}}",
               admin=True, selector="#message", prepare=warn_again)


def shots_groupwarn(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/groupwarn: the Group warn setting on the Registered users group's ACP page."""
    group_id = board.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'REGISTERED'")[0][0]
    board.sql("UPDATE phpbb_groups SET group_warn = 1 WHERE group_id = ?", (group_id,))
    board.purge_cache()

    def highlight(p) -> None:
        p.add_style_tag(content="#group_warn { outline: 3px solid #d31141; outline-offset: 2px; }")
        p.locator("#group_warn").scroll_into_view_if_needed()
    shoot.shot("groupwarn-acp-group-setting",
               f"adm/index.php?i=acp_groups&mode=manage&action=edit&g={group_id}&sid={{sid}}", admin=True,
               selector="fieldset:has(#group_warn)", prepare=highlight)


def shots_sfscompanion(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/sfscompanion: its ACP logs and settings, and the profile link.

    Needs --with phpbbmodders/stopforumspam; use --seed. The scan page is
    left out because it sends the board's users to stopforumspam.com; the IP
    lookup pages (1.2.0+) are shot for 8.8.8.8, Google's public DNS address.
    """
    enable_stopforumspam(board)
    # Example log entries in the shape phpbbmodders/stopforumspam writes them:
    # logged by the guest (user 1) who was registering or posting.
    entries = (
        ("user", "203.0.113.9", "LOG_SFS_MESSAGE", "['reportee_id' => 1, 'casino_deals', '203.0.113.9', 'deals@example.com']"),
        ("user", "203.0.113.24", "LOG_SFS_MESSAGE", "['reportee_id' => 1, 'cheap_pills_now', '203.0.113.24', 'pills@example.net']"),
        ("user", "198.51.100.41", "LOG_SFS_MESSAGE", "['reportee_id' => 1, 'seo_expert_99', '198.51.100.41', 'seo@example.org']"),
        ("user", "192.0.2.77", "LOG_SFS_MESSAGE", "['reportee_id' => 1, 'free_followers', '192.0.2.77', 'followers@example.com']"),
        ("admin", "198.51.100.7", "LOG_SFS_DOWN", "[]"),
        ("admin", "198.51.100.8", "LOG_SFS_DOWN", "[]"),
    )
    board.php("".join(f"$phpbb_log->add('{mode}', 1, '{ip}', '{op}', false, {data});"
                      for mode, ip, op, data in entries), check=True)
    board.sql("UPDATE phpbb_config SET config_value = '30' WHERE config_name = 'sfsc_expire_days'")
    board.purge_cache()
    # Example honeypot trips (sfscompanion 1.1+), newest first.
    now = int(time.time())
    trips = (
        (now - 300, "register", "field", 4, 1, "casino_deals", "deals@example.com", "203.0.113.9", "", "", 1, 1),
        (now - 1800, "register", "time", 1, 1, "seo_expert_99", "seo@example.org", "198.51.100.41", "", "", 0, 0),
        (now - 5400, "posting", "field", 12, 3, "free_followers", "followers@example.com", "192.0.2.77",
         "Buy followers today", "Get 10,000 followers in one day. Visit our site for cheap deals...", 0, 0),
        (now - 9000, "pm", "time", 2, 3, "free_followers", "followers@example.com", "192.0.2.77",
         "Hello friend", "I have a great business offer for you...", 0, 0),
    )
    login_check = bool(board.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'sfsc_hp_check_login'"))
    if login_check:
        # A bot that filled in the login form's hidden fields (1.2.0+): no account is recorded or restricted
        trips = ((now - 120, "login", "field", 0, 1, "jane_example", "", "203.0.113.51", "", "", 0, 0),) + trips
    if board.sql("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'phpbb_sfsc_honeypot_trips'"):
        for trip in trips:
            board.sql("INSERT INTO phpbb_sfsc_honeypot_trips (trip_time, trip_form, trip_reason, submit_seconds, "
                      "user_id, username, user_email, user_ip, user_agent, subject, excerpt, sfs_reported, ip_banned) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Mozilla/5.0 (X11; Linux x86_64)', ?, ?, ?, ?)",
                      trip)
    page = "adm/index.php?i=-phpbbmodders-sfscompanion-acp-main_module&sid={sid}&mode="
    shoot.shot("sfscompanion-acp-blocks", page + "blocks", admin=True)
    shoot.shot("sfscompanion-acp-errors", page + "errors", admin=True)
    shoot.shot("sfscompanion-acp-settings", page + "settings", admin=True)
    if board.sql("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'phpbb_sfsc_honeypot_trips'"):
        shoot.shot("sfscompanion-acp-honeypot", page + "honeypot", admin=True, full_page=True)
        shoot.shot("sfscompanion-acp-honeypot-trips", page + "honeypot_trips", admin=True)
    if login_check:
        shots_sfscompanion_login_pm(board, shoot, page)
    if board.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'sfsc_lookup_cache_ttl'"):
        shoot.shot("sfscompanion-acp-lookups", page + "lookups", admin=True, full_page=True)
        shoot.shot("sfscompanion-acp-lookup", page + "blocks&whois=true&ip=8.8.8.8", admin=True)
    if board.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'sfsc_lookup_overlay'"):
        # An online member at 8.8.8.8, whose Whois link on Who is online opens the overlay
        member_pw = secrets.token_urlsafe(12)
        board.add_user("example_visitor", member_pw)
        visitor_sid = board.login(requests.Session(), "example_visitor", member_pw)
        board.sql("UPDATE phpbb_sessions SET session_ip = '8.8.8.8' WHERE session_id = ?", (visitor_sid,))

        def open_overlay(p) -> None:
            p.click(f"a[href*='sfs-companion/lookup/{visitor_sid}']")
            p.frame_locator(".sfsc-lookup-overlay-frame").locator("text=Whois record").wait_for()
        shoot.shot("sfscompanion-viewonline-lookup", "viewonline.php?sid={sid}", admin=True, prepare=open_overlay)
    if board.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'sfsc_lookup_sfs_email'"):
        # A member's post at 8.8.8.8 in the MCP, with the lookup panel loaded under the post text
        post = board.sql("SELECT p.post_id FROM phpbb_posts p JOIN phpbb_users u ON u.user_id = p.poster_id "
                         "WHERE u.user_type = 0 AND u.user_id <> 2 ORDER BY p.post_id LIMIT 1")
        post_id = post[0][0] if post else 1
        board.sql("UPDATE phpbb_posts SET poster_ip = '8.8.8.8' WHERE post_id = ?", (post_id,))

        def load_panel(p) -> None:
            p.locator(".sfsc-lookup-panel table.sfsc-lookup").wait_for()
        shoot.shot("sfscompanion-mcp-lookup", f"mcp.php?i=main&mode=post_details&p={post_id}&sid={{sid}}", admin=True,
                   selector="div.postbody:has(.sfsc-lookup-panel)", prepare=load_panel)
    member = board.sql("SELECT user_id FROM phpbb_users WHERE user_type = 0 AND user_id <> 2 "
                       "ORDER BY user_posts DESC, user_id LIMIT 1")
    member_id = member[0][0] if member else 2
    def highlight_link(p) -> None:
        p.add_style_tag(content="a[href*='sfs-companion/finder'] { background: #ffd54f; border-radius: 3px; padding: 2px 3px; }")
    shoot.shot("sfscompanion-profile-link", f"memberlist.php?mode=viewprofile&u={member_id}&sid={{sid}}",
               admin=True, selector=".panel:has(a[href*='sfs-companion/finder'])", prepare=highlight_link)


def shots_sfscompanion_login_pm(board: Board, shoot: Shooter, page: str) -> None:
    """sfscompanion 1.2.0+: the login form setting, and a restricted member's PM to a regular member refused."""
    def highlight_login_setting(p) -> None:
        p.add_style_tag(content="dl:has(input[name='sfsc_hp_check_login']) { outline: 3px solid #d31141; "
                                "outline-offset: 2px; }")
    shoot.shot("sfscompanion-acp-honeypot-login", page + "honeypot", admin=True,
               selector="fieldset:has(input[name='sfsc_hp_check_login'])", prepare=highlight_login_setting)

    # A member the honeypot restricted writes to a regular member: the message is refused with the reason
    restricted_pw = secrets.token_urlsafe(12)
    restricted_id = board.add_user("restricted_example", restricted_pw)
    board.add_user("regular_member", secrets.token_urlsafe(12))
    group_id = board.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'SFSC_HONEYPOT_RESTRICTED'")[0][0]
    board.sql("INSERT INTO phpbb_user_group (group_id, user_id, group_leader, user_pending) VALUES (?, ?, 0, 0)",
              (group_id, restricted_id))
    board.purge_cache()
    session = requests.Session()
    board.login(session, "restricted_example", restricted_pw)

    def send_to_member(p) -> None:
        p.fill("#username_list", "regular_member")
        p.click("input[name='add_to']")
        p.wait_for_selector("a:has-text('regular_member')")
        p.fill("#subject", "Hello")
        p.fill("#message", "Hi, can you help me with my account?")
        p.wait_for_timeout(1500)  # phpBB rejects forms submitted within about a second of loading
        p.click("input[name='post']")
        p.wait_for_selector("text=can only send private messages")
    shoot.shot("sfscompanion-pm-staff-only", "ucp.php?i=pm&mode=compose", session=session,
               selector="#postform", prepare=send_to_member)


CONTACTADMIN_CONFIG = {
    # Private-message delivery to the founder, no captcha: matches the earlier screenshots
    "contactadmin_method": "2",
    "contactadmin_who": "2",
    "contactadmin_confirm": "0",
    "contactadmin_gdpr": "0",
    "contactadmin_username_chk": "0",
    "contactadmin_bot_poster": "1",
    "contactadmin_forum": "2",
    # Example addresses have no mail server
    "email_check_mx": "0",
}
CONTACTADMIN_REASONS = "A question about the board\nA problem with my account\nSomething else"


def set_config(board: Board, settings: dict) -> None:
    """Set phpBB config values and purge the cache so the board reads them."""
    for name, value in settings.items():
        board.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, name))
    board.purge_cache()


# Years of membership given to the busiest topic's first posters, one per colour tier
ANNUALSTAR_EXAMPLE_YEARS = (23, 12, 7, 2)


def shots_annualstar(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/annualstar: the star in posts and on a profile, in both display styles, and the ACP page.

    Use --seed with seed-forum's bin/seed-standard-fixtures.php for a topic
    with replies. The busiest topic's first posters get the registration dates
    in ANNUALSTAR_EXAMPLE_YEARS, so the posts show every colour tier. Shots:
    the single numbered star (the default), one star per year with no limit,
    the same with a limit of 10 ("+13" on the 23-year member), a profile, and
    the ACP settings.
    """
    _, topic = busiest_forum_and_topic(board)
    posters = [row[0] for row in board.sql(
        "SELECT poster_id FROM phpbb_posts WHERE topic_id = ? ORDER BY post_time, post_id", (topic,))]
    posters = list(dict.fromkeys(posters))[:len(ANNUALSTAR_EXAMPLE_YEARS)]
    now = int(time.time())
    for user_id, years in zip(posters, ANNUALSTAR_EXAMPLE_YEARS):
        board.sql("UPDATE phpbb_users SET user_regdate = ? WHERE user_id = ?",
                  (now - years * 31536000 - 30 * 86400, user_id))
    first_posts = []
    for user_id in posters:
        first_posts += [row[0] for row in board.sql(
            "SELECT post_id FROM phpbb_posts WHERE topic_id = ? AND poster_id = ? ORDER BY post_time, post_id LIMIT 1",
            (topic, user_id))]
    module = board.sql("SELECT module_basename FROM phpbb_modules WHERE module_basename LIKE '%annualstar%' "
                       "AND module_mode = 'settings'")[0][0]
    acp = "adm/index.php?i=" + module.replace("\\", "-") + "&mode=settings&sid={sid}"

    def profiles_only(p) -> None:
        # Side by side: just each poster's profile column from their first post
        keep = ", ".join(f"#p{post}" for post in first_posts)
        p.add_style_tag(content=f"#page-body > .post:not({keep}) {{ display: none; }}"
                                "#page-body > .post .postbody { display: none; }"
                                "#page-body > .post { display: inline-block; width: 22%; vertical-align: top; }"
                                "#page-body > .post .postprofile { width: 100%; border: 0; }")

    set_config(board, {"annualstar_display_mode": "0", "annualstar_max_stars": "0"})
    shoot.shot("annualstar-single", f"viewtopic.php?t={topic}", selector="#page-body", prepare=profiles_only)
    shoot.shot("annualstar-profile", f"memberlist.php?mode=viewprofile&u={posters[0]}&sid={{sid}}", admin=True,
               selector="#viewprofile")
    set_config(board, {"annualstar_display_mode": "1"})
    shoot.shot("annualstar-per-year", f"viewtopic.php?t={topic}", selector="#page-body", prepare=profiles_only)
    set_config(board, {"annualstar_max_stars": "10"})
    shoot.shot("annualstar-per-year-limit", f"viewtopic.php?t={topic}", selector="#page-body",
               prepare=profiles_only)
    shoot.shot("annualstar-acp-settings", acp, admin=True, selector="#main")
    set_config(board, {"annualstar_display_mode": "0", "annualstar_max_stars": "0"})


def shots_contactadmin_sortables(board: Board, shoot: Shooter) -> None:
    """The guest contact form with Sortables CAPTCHA, when derky/sortablescaptcha is enabled.

    Adds a Sortables question for the board's default language, turns the
    contact form CAPTCHA on, takes the shots, then removes the question and
    turns the CAPTCHA off again. Skipped on SQLite, where Sortables CAPTCHA
    fails on its own RAND().
    """
    active = board.sql("SELECT ext_active FROM phpbb_ext WHERE ext_name = 'derky/sortablescaptcha'")
    if not active or str(active[0][0]) != "1":
        return
    if board.php("echo $db->get_sql_layer();").strip().endswith("sqlite3"):
        print("  [skip] contactadmin-guest-sortables: Sortables CAPTCHA does not run on SQLite")
        return
    lang = board.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'default_lang'")[0][0]
    previous_plugin = board.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'captcha_plugin'")[0][0]
    board.sql("INSERT INTO phpbb_sortables_questions (sort, lang_id, lang_iso, question_text, name_left, name_right) "
              "VALUES (0, 0, ?, 'Sort these into fruit and vegetables.', 'Fruit', 'Vegetables')", (lang,))
    qid = board.sql("SELECT MAX(question_id) FROM phpbb_sortables_questions")[0][0]
    for answer_sort, text in ((0, "Apple"), (0, "Banana"), (1, "Carrot"), (1, "Potato")):
        board.sql("INSERT INTO phpbb_sortables_answers (question_id, answer_sort, answer_text) VALUES (?, ?, ?)",
                  (qid, answer_sort, text))
    set_config(board, {"captcha_plugin": "derky.sortablescaptcha.captcha.sortables", "contactadmin_confirm": "1"})
    try:
        shoot.shot("contactadmin-guest-sortables", "app.php/contactadmin", full_page=True)
        shoot.shot("contactadmin-guest-sortables-captcha", "app.php/contactadmin", selector=".captcha-panel")
    finally:
        board.sql("DELETE FROM phpbb_sortables_answers WHERE question_id = ?", (qid,))
        board.sql("DELETE FROM phpbb_sortables_questions WHERE question_id = ?", (qid,))
        set_config(board, {"captcha_plugin": previous_plugin, "contactadmin_confirm": "0"})


def shots_contactadmin(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/contactadmin: the contact form and its ACP settings.

    contactadmin-acp-settings, -guest-form and -member-basic are the
    documentation gallery (docs/images/screenshots/). contactadmin-acp-delivery,
    -guest-checks and -guest-topic show the 10/18/2026 fixes for the dated
    update gallery: the delivery settings with the board's email turned off,
    the guest form with the username rules and privacy policy box, and a
    guest's message posted by the contact bot, labelled "Guest User".
    contactadmin-acp-nav-links, -header-link-off and -footer-link-on show the
    11/01/2026 navigation link settings: the two settings, and the header and
    footer of a board with the header link turned off. They need 1.6.2-dev
    or later. contactadmin-guest-sortables and -sortables-captcha show the
    12/20/2026 fix: the guest form, and its CAPTCHA panel, with Sortables
    CAPTCHA. They are only taken when derky/sortablescaptcha is enabled on a
    board that isn't SQLite, where Sortables CAPTCHA can't run.
    """
    set_config(board, CONTACTADMIN_CONFIG)
    acp = "adm/index.php?i=-phpbbmodders-contactadmin-acp-contactadmin_module&mode=configuration&sid={sid}"
    shoot.shot("contactadmin-acp-settings", acp, admin=True, full_page=True)
    shoot.shot("contactadmin-guest-form", "app.php/contactadmin")
    shoot.shot("contactadmin-member-basic", "app.php/contactadmin?sid={sid}", admin=True)

    shoot.shot("contactadmin-acp-delivery", acp, admin=True,
               selector="fieldset:has(input[name='contact_method'])")
    board.sql("UPDATE phpbb_config_text SET config_value = ? WHERE config_name = 'contactadmin_reasons'",
              (CONTACTADMIN_REASONS,))
    set_config(board, {"contactadmin_gdpr": "1", "contactadmin_username_chk": "1"})
    shoot.shot("contactadmin-guest-checks", "app.php/contactadmin")

    # The header and footer link settings, shown alone, then a board with the header link off
    if board.sql("SELECT 1 FROM phpbb_config WHERE config_name = 'contactadmin_header_link'"):
        def only_link_settings(p) -> None:
            p.add_style_tag(content="fieldset:has(input[name='header_link']) > dl"
                                    ":not(:has(input[name='header_link'], input[name='footer_link'])) { display: none; }")
        shoot.shot("contactadmin-acp-nav-links", acp, admin=True,
                   selector="fieldset:has(input[name='header_link'])", prepare=only_link_settings)
        set_config(board, {"contactadmin_header_link": "0"})

        def highlight_contact_link(p) -> None:
            p.add_style_tag(content="a[href*='contactadmin'] { background: #ffd54f; border-radius: 3px; padding: 2px 3px; }")
        shoot.shot("contactadmin-header-link-off", "index.php", selector="#page-header")
        shoot.shot("contactadmin-footer-link-on", "index.php", selector="#page-footer .navbar",
                   prepare=highlight_contact_link)
        set_config(board, {"contactadmin_header_link": "1"})

    shots_contactadmin_sortables(board, shoot)

    # Send a guest message by forum post, then show the topic the contact bot posted
    set_config(board, {"contactadmin_method": "1", "contactadmin_gdpr": "0", "contactadmin_username_chk": "0"})
    context = shoot.browser.new_context(viewport=DESKTOP, locale="en-GB")
    page = context.new_page()
    page.set_default_timeout(TIMEOUT_MS)
    try:
        page.goto(f"{board.base}/app.php/contactadmin", wait_until="networkidle")
        page.fill("input[name=username]", "Jane Example")
        page.fill("input[name=email]", "jane@example.com")
        page.fill("input[name=email_confirm]", "jane@example.com")
        page.select_option("select[name=contact_reason]", "A question about the board")
        page.fill("textarea[name=message]", "Hello, how do I change the email address on my account?")
        page.wait_for_timeout(1500)  # phpBB rejects forms submitted too quickly
        page.click("input[name=submit]")
        sent = "sent successfully" in page.inner_text("body")
    finally:
        context.close()
    if not sent:
        shoot.failed.append("contactadmin-guest-topic")
        print("  [FAIL] contactadmin-guest-topic: the contact form did not send")
        return
    topic = board.sql("SELECT MAX(topic_id) FROM phpbb_topics")[0][0]

    def hide_who_is_online(p) -> None:
        p.add_style_tag(content=".stat-block { display: none; }")
    shoot.shot("contactadmin-guest-topic", f"viewtopic.php?t={topic}&sid={{sid}}", admin=True,
               selector="#page-body", prepare=hide_who_is_online)


NEWSPAGE_NEWS = [
    ("Board upgraded to the latest phpBB release",
     "We have moved the board to the latest phpBB release. Pages load faster, and the editor now "
     "remembers your draft if you lose your connection.\n\n[b]What you need to do:[/b] nothing. "
     "If something looks wrong, clear your browser cache and let us know in the Support forum."),
    ("New members' area is open",
     "The members' area now has its own forum for introductions and project showcases. "
     "Say hello, tell us what you are working on, and share screenshots of your setup."),
    ("Scheduled maintenance this weekend",
     "The board will be read-only for about an hour on Saturday morning while we move to a new server. "
     "Posts made just before the move are kept."),
    ("Photos from the spring walk",
     "[img]{IMAGE}[/img]\n\nThanks to everyone who came along on the spring walk. We had clear skies all day, "
     "and twelve members made it to the top of the hill.\n\nPost your own photos in the members' area, and "
     "let us know where we should go next time."),
]

NEWSPAGE_SEED = r"""
require_once $phpbb_root_path . 'includes/functions_posting.php';
require_once $phpbb_root_path . 'includes/functions_admin.php';
// the install's welcome topic is in the same forum; the news page shows only the example news
delete_topics('forum_id', [2]);
// a picture for the last news item, drawn here so no image file has to ship with the tool
$w = 1200; $h = 500;
$img = imagecreatetruecolor($w, $h);
for ($y = 0; $y < $h; $y++) {
    imageline($img, 0, $y, $w, $y, imagecolorallocate($img, 40 + (int) (60 * $y / $h), 110 + (int) (60 * $y / $h), 170 + (int) (40 * $y / $h)));
}
imagefilledellipse($img, 910, 150, 180, 180, imagecolorallocate($img, 250, 210, 120));
imagefilledpolygon($img, [0, 500, 300, 250, 560, 500], imagecolorallocate($img, 40, 90, 70));
imagefilledpolygon($img, [380, 500, 760, 200, 1200, 500], imagecolorallocate($img, 60, 120, 90));
imagepng($img, $phpbb_root_path . 'images/newspage-example.png');
$news = json_decode(%s, true);
$keep = $user->data;
$user->data = array_merge($keep, ['user_id' => 2, 'username' => 'admin', 'user_ip' => '127.0.0.1',
    'is_registered' => true, 'is_bot' => false]);
$auth->acl($user->data);
$ids = [];
foreach ($news as $i => $item) {
    list($subject, $message) = $item;
    $uid = $bitfield = '';
    $options = 0;
    generate_text_for_storage($message, $uid, $bitfield, $options, true, true, true);
    $d = ['forum_id' => 2, 'topic_id' => 0, 'topic_title' => $subject, 'icon_id' => 0, 'poster_id' => 2,
        'enable_bbcode' => true, 'enable_smilies' => true, 'enable_urls' => true, 'enable_sig' => false,
        'message' => $message, 'message_md5' => md5($message), 'bbcode_uid' => $uid, 'bbcode_bitfield' => $bitfield,
        'enable_indexing' => true, 'notify' => false, 'notify_set' => false, 'post_edit_locked' => false,
        'topic_time_limit' => 0, 'topic_status' => ITEM_UNLOCKED, 'forum_name' => '',
        'force_approved_state' => ITEM_APPROVED, 'post_time' => time() - (count($news) - $i) * 86400];
    $poll = [];
    submit_post('post', $subject, '', POST_NORMAL, $poll, $d);
    $ids[] = (int) $d['topic_id'];
}
$user->data = $keep;
echo "\nNEWS-TOPICS:" . json_encode($ids) . "\n";
"""


def shots_newspage(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/newspage: the news page, one news item and the ACP settings.

    Replaces the install's welcome topic in the board's first forum with four
    news topics, the last one opening with a picture, and makes it the news
    forum. The main shots show the news with the first image above the text and
    without poster information or post buttons. More shots of the news page
    show it with poster information and post buttons on (as the admin, who
    sees every button), shortened to 120 characters without the lead image,
    filtered by forum, and without the filters.
    """
    # The picture is served by the screenshot server, so the BBCode needs its address
    news = [(subject, text.replace("{IMAGE}", f"{board.base}/images/newspage-example.png")) for subject, text in NEWSPAGE_NEWS]
    out = board.php(NEWSPAGE_SEED % php_string(json.dumps(news)), check=True)
    shoot.cleanup.append(board.root / "images" / "newspage-example.png")
    topics = json.loads(out.split("NEWS-TOPICS:")[1].split()[0])
    set_config(board, {"news_forums": "2", "news_user_info": "0", "news_post_buttons": "0", "news_lead_image": "1"})

    shoot.shot("newspage-news", "app.php/news")
    shoot.shot("newspage-single", f"app.php/news/{topics[-1]}?sid={{sid}}", admin=True)
    shoot.shot("newspage-acp-settings", "adm/index.php?i=-phpbbmodders-newspage-acp-main_module&mode=settings&sid={sid}",
               admin=True, full_page=True)
    shoot.shot("newspage-news-phone", "app.php/news", phone=True)
    shoot.shot("newspage-news-filtered", "app.php/news/category/2")

    # The same page with other settings, one change at a time
    set_config(board, {"news_user_info": "1", "news_post_buttons": "1"})
    shoot.shot("newspage-news-full", "app.php/news?sid={sid}", admin=True)
    set_config(board, {"news_user_info": "0", "news_post_buttons": "0", "news_char_limit": "120", "news_lead_image": "0"})
    shoot.shot("newspage-news-shortened", "app.php/news")
    set_config(board, {"news_char_limit": "500", "news_lead_image": "1", "news_cat_show": "0", "news_archive_show": "0"})
    shoot.shot("newspage-news-no-filters", "app.php/news")


def show_copied(selector: str) -> Callable:
    """A prepare() step for phpbbmodders/copylinks: click SELECTOR and wait for its tick.

    Headless Chromium has no clipboard permission, so the copy is stubbed to
    succeed. The heading's icon turns into a tick for two seconds; the shot is
    taken inside that.
    """
    def prepare(p) -> None:
        p.evaluate("Object.defineProperty(navigator, 'clipboard', "
                   "{value: {writeText: () => Promise.resolve()}, configurable: true})")
        p.locator(selector).first.click()
        # No hover or focus underline on the heading
        p.mouse.move(0, 0)
        p.evaluate("document.activeElement.blur()")
        p.wait_for_selector(".copylinks-copied")
        p.wait_for_timeout(400)  # without the icon, the text tick fades in over 0.2s
    return prepare


def shots_copylinks(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/copylinks: the tick after copying a topic title, a post subject and an FAQ question,
    and the ACP settings.

    The headings show the extension's default icon, which turns into a tick
    after a copy. Use --seed with seed-forum's bin/seed-standard-fixtures.php for a topic
    with replies. The post shot is the topic's second post, so its subject
    differs from the title.
    """
    forum, topic = busiest_forum_and_topic(board)
    post = board.sql("SELECT post_id FROM phpbb_posts WHERE topic_id = ? "
                     "ORDER BY post_time, post_id LIMIT 1 OFFSET 1", (topic,))[0][0]
    shoot.shot("copylinks-topic", f"viewtopic.php?t={topic}", prepare=show_copied("h2.topic-title > a"))
    shoot.shot("copylinks-post", f"viewtopic.php?t={topic}", selector=f"#p{post}",
               prepare=show_copied(f"#p{post} h3 > a"))
    copy_question = show_copied("dl.faq > dt > a")

    def first_question_only(p) -> None:
        # Crop to the question's section, keeping only that first question
        copy_question(p)
        p.add_style_tag(content=".panel:has(.copylinks-copied) dl.faq ~ * { display: none; }")
    shoot.shot("copylinks-faq", "app.php/help/faq", selector=".panel:has(.copylinks-copied)",
               prepare=first_question_only)
    shoot.shot("copylinks-acp-settings", "adm/index.php?i=-phpbbmodders-copylinks-acp-main_module&mode=settings&sid={sid}",
               admin=True)


FEEDLINKS_FORUMS = {
    # Forum name from seed-forum's standard fixtures: 1 Atom, 2 RSS, 3 both
    "General Discussion": 3,
    "Introductions": 1,
    "Reference Library": 2,
}


def shots_feedlinks(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/feedlinks: feed links on the board index and a forum page, and both ACP settings.

    Needs a board with forums: run with --seed and seed-forum's
    bin/seed-standard-fixtures.php. Three of its forums get Atom, RSS and
    both links. The ACP shots are cropped to the forum's general settings
    and to the extension's own section of the feed settings.
    """
    for name, links in FEEDLINKS_FORUMS.items():
        board.sql("UPDATE phpbb_forums SET forum_feedlinks = ? WHERE forum_name = ?", (links, name))
    set_config(board, {"feedlinks_rss_head": "1"})
    forum = board.sql("SELECT forum_id FROM phpbb_forums WHERE forum_name = ?", ("General Discussion",))[0][0]

    shoot.shot("feedlinks-index", "index.php", selector="#page-body")
    shoot.shot("feedlinks-viewforum", f"viewforum.php?f={forum}", selector="#page-body")
    shoot.shot("feedlinks-index-phone", "index.php", phone=True)
    shoot.shot("feedlinks-acp-forum", f"adm/index.php?i=acp_forums&mode=manage&action=edit&f={forum}&sid={{sid}}",
               admin=True, selector="#forum_post_options fieldset")
    shoot.shot("feedlinks-acp-feed", "adm/index.php?i=acp_board&mode=feed&sid={sid}",
               admin=True, selector='fieldset:has(input[name="config[feedlinks_rss_head]"])')


def shots_topicclaim(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/topicclaim: claim marks in a topic list, the topic page notice, the claim page,
    MCP → Claimed topics and the ACP settings.

    Needs a board with forums and moderators: run with --seed and seed-forum's
    bin/seed-standard-fixtures.php. forum_moderator claims the busiest topic
    with a note, and the admin claims another topic in the same forum, so the
    lists show both "claimed by" and "claimed by you". Claims are only shown to
    moderators, so every shot is taken as the admin, who can also take over,
    transfer or release forum_moderator's claim.
    """
    _, topic = busiest_forum_and_topic(board)
    other = board.sql("SELECT topic_id FROM phpbb_topics WHERE forum_id = (SELECT forum_id FROM phpbb_topics "
                      "WHERE topic_id = ?) AND topic_id <> ? AND topic_status = 0 ORDER BY topic_last_post_time DESC LIMIT 1",
                      (topic, topic))[0][0]
    forum = board.sql("SELECT forum_id FROM phpbb_topics WHERE topic_id = ?", (topic,))[0][0]
    moderator = board.sql("SELECT user_id FROM phpbb_users WHERE username = 'forum_moderator'")[0][0]
    now = int(time.time())
    board.sql("DELETE FROM phpbb_topicclaim_claims")
    board.sql("INSERT INTO phpbb_topicclaim_claims (topic_id, user_id, claim_time, claim_note) VALUES (?, ?, ?, ?)",
              (topic, moderator, now - 3 * 3600, "Members arguing, keep an eye on it"))
    board.sql("INSERT INTO phpbb_topicclaim_claims (topic_id, user_id, claim_time, claim_note) VALUES (?, ?, ?, ?)",
              (other, 2, now - 26 * 3600, ""))
    board.purge_cache()

    def first_post_only(p) -> None:
        # Crop to the title, the claim notice and the first post
        p.add_style_tag(content="#page-body > .post ~ *:not(.action-bar.bar-top) { display: none; }")
    shoot.shot("topicclaim-viewforum", f"viewforum.php?f={forum}&sid={{sid}}", admin=True,
               selector=".forumbg:not(.announcement)")
    shoot.shot("topicclaim-viewtopic", f"viewtopic.php?t={topic}&sid={{sid}}", admin=True,
               selector="#page-body", prepare=first_post_only)
    shoot.shot("topicclaim-manage", f"app.php/topicclaim/{topic}?sid={{sid}}", admin=True, selector="#page-body")
    shoot.shot("topicclaim-mcp", "mcp.php?i=-phpbbmodders-topicclaim-mcp-main_module&mode=claims&sid={sid}",
               admin=True, selector="#page-body")
    shoot.shot("topicclaim-acp-settings", "adm/index.php?i=-phpbbmodders-topicclaim-acp-main_module&mode=settings&sid={sid}",
               admin=True)


def shots_ageverification(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/ageverification: the age confirmation page as a guest (on a computer and a phone),
    the same page when login is required, the "too young" page, the page a member sees when their "no"
    deactivates their account, that member's answers in the ACP user notes, the ACP settings, and the
    per-forum setting in Manage forums.

    Run with --seed and seed-forum's bin/seed-standard-fixtures.php so Manage forums has a forum to
    edit. Asking on the whole board is turned on for the board shots; the ACP is never asked, so the
    admin shots are unaffected.
    """
    forum, _ = busiest_forum_and_topic(board)
    gate = board.route("ageverification")
    cookie_name = board.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'cookie_name'")[0][0]
    set_config(board, {"ageverification_enabled": "1", "ageverification_require_login": "0"})

    def said_too_young(p) -> None:
        # The "too young" page as a visitor who pressed "I am under 18" sees it: the answer is
        # remembered in a cookie, so there is no link back to the buttons
        p.context.add_cookies([{"name": f"{cookie_name}_ageverification_no", "value": "1", "url": p.url}])
        p.reload()

    shoot.shot("ageverification-page", gate, selector="#wrap")
    shoot.shot("ageverification-page-phone", gate, phone=True)
    shoot.shot("ageverification-too-young", board.route("ageverification/leave"), selector="#wrap",
               prepare=said_too_young)
    set_config(board, {"ageverification_require_login": "1"})
    shoot.shot("ageverification-login-required", gate, selector="#wrap")
    set_config(board, {"ageverification_require_login": "0"})

    # A member who pressed "I am under 18" with deactivation on
    member_password = secrets.token_urlsafe(12)
    member_id = board.add_user("Jordan", member_password)

    def answer(p, button: str) -> None:
        p.goto(f"{board.base}/ucp.php?mode=login", wait_until="networkidle")
        p.fill("#username", "Jordan")
        p.fill("#password", member_password)
        p.wait_for_timeout(1100)  # phpBB's minimum time before a form may be submitted
        p.click("input[name=login]")
        p.goto(f"{board.base}/{gate}", wait_until="networkidle")
        p.wait_for_timeout(1100)
        p.click(f"button[name={button}], input[name={button}]")
        p.wait_for_load_state("networkidle")

    def said_no_as_member(p) -> None:
        answer(p, "ageverification_leave")

    set_config(board, {"ageverification_deactivate": "1"})
    shoot.shot("ageverification-deactivated", gate, selector="#wrap", prepare=said_no_as_member)
    set_config(board, {"ageverification_deactivate": "0"})
    shoot.shot("ageverification-user-notes", f"adm/index.php?i=users&mode=feedback&u={member_id}&sid={{sid}}",
               admin=True, selector="#main")
    shoot.shot("ageverification-acp-settings",
               "adm/index.php?i=-phpbbmodders-ageverification-acp-main_module&mode=settings&sid={sid}",
               admin=True, full_page=True)
    # Only some forums asking, with this one switched on
    set_config(board, {"ageverification_enabled": "0"})
    board.sql("UPDATE phpbb_forums SET forum_ageverification = 1 WHERE forum_id = ?", (forum,))
    board.purge_cache()
    shoot.shot("ageverification-acp-forum", f"adm/index.php?i=acp_forums&mode=manage&action=edit&f={forum}&sid={{sid}}",
               admin=True, selector="fieldset:has(#forum_ageverification)")
    board.sql("UPDATE phpbb_forums SET forum_ageverification = 0 WHERE forum_id = ?", (forum,))
    board.purge_cache()


def shots_authorcolumn(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/authorcolumn: the Author column in a forum's topic list and in topic search results,
    and the same forum on a phone, where the column is hidden.

    Needs a board with forums and topics: run with --seed and seed-forum's
    bin/seed-standard-fixtures.php. The search shot is Active topics: the
    fixtures are posted during the run, so every topic is in it.
    """
    forum, _ = busiest_forum_and_topic(board)

    shoot.shot("authorcolumn-viewforum", f"viewforum.php?f={forum}", selector="#page-body")
    shoot.shot("authorcolumn-search", "search.php?search_id=active_topics", selector="#page-body")
    shoot.shot("authorcolumn-viewforum-phone", f"viewforum.php?f={forum}", phone=True)


def shots_printallposts(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/printallposts: the Print all link in the Topic tools menu and the page it opens.

    Use --seed with seed-forum's bin/seed-standard-fixtures.php for a topic
    with replies. Shown as a guest, who has the Can print topic permission in
    the seeded forums, so no moderator tools appear. Two posts per page split
    the topic over pages, so the print page shows it gathering every post.
    """
    _, topic = busiest_forum_and_topic(board)
    set_config(board, {"posts_per_page": "2"})

    def open_topic_tools(p) -> None:
        # Crop to the title, the menu and the first post
        p.add_style_tag(content="#page-body > .post ~ *:not(.action-bar.bar-top) { display: none; }")
        p.click(".action-bar.bar-top .topic-tools .dropdown-trigger")
        p.wait_for_selector(".action-bar.bar-top .topic-tools .dropdown:visible")
    shoot.shot("printallposts-topic-tools", f"viewtopic.php?t={topic}", selector="#page-body",
               prepare=open_topic_tools)
    shoot.shot("printallposts-print", f"viewtopic.php?t={topic}&view=printall", selector="#wrap")


def shots_lastpostmobile(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/lastpostmobile: the last post line under each forum on a phone and a small tablet.

    Use --seed with seed-forum's bin/seed-standard-fixtures.php for forums
    with posts and a subforum. Saves the board index's first seeded category (the
    one after a fresh board's own) on a phone and at 650px, a small tablet's
    width, a forum's subforum list on a phone, and the same index category
    on a desktop, where the line stays hidden and the Last post column shows.
    Each shot fails if the line is not shown (phone, tablet) or not hidden
    (desktop).
    """
    def expect(shown: bool):
        def prepare(p) -> None:
            visible = p.locator(".lastpostmobile").first.is_visible()
            column = p.locator("ul.topiclist.forums dd.lastpost").first.is_visible()
            if visible != shown or column == shown:
                raise RuntimeError(f"last post line visible={visible}, Last post column visible={column}")
        return prepare
    parent = board.sql("SELECT parent_id FROM phpbb_forums WHERE parent_id <> 0 AND forum_last_post_id <> 0 "
                       "AND parent_id IN (SELECT forum_id FROM phpbb_forums WHERE forum_type = 1) "
                       "ORDER BY parent_id LIMIT 1")
    seeded_category = ".forabg >> nth=1"
    shoot.shot("lastpostmobile-index-phone", "index.php", phone=True, selector=seeded_category, prepare=expect(True))

    def tablet(p) -> None:
        p.set_viewport_size({"width": 650, "height": 900})
        expect(True)(p)
    shoot.shot("lastpostmobile-index-tablet", "index.php", selector=seeded_category, prepare=tablet)
    if parent:
        shoot.shot("lastpostmobile-subforums-phone", f"viewforum.php?f={parent[0][0]}", phone=True,
                   selector=".forabg", prepare=expect(True))
    shoot.shot("lastpostmobile-index-desktop", "index.php", selector=seeded_category, prepare=expect(False))


def shots_quickmodtop(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/quickmodtop: the Quick-mod tools dropdown in the topic page's top action bar.

    Use --seed with seed-forum's bin/seed-standard-fixtures.php for a topic
    with replies. Quick-mod tools only show to moderators, so the shots are
    taken as the admin: the closed bar next to Topic tools, and the dropdown
    open on a desktop and a phone, cropped to the title, the bar and the
    first post.
    """
    _, topic = busiest_forum_and_topic(board)
    url = f"viewtopic.php?t={topic}&sid={{sid}}"
    # Crop to the title, the top bar and the first post
    crop = "#page-body > .post ~ *:not(.action-bar.bar-top) { display: none; }"

    def top_bar(p) -> None:
        p.add_style_tag(content=crop)

    def open_quickmod(p) -> None:
        # Room below the first post, so the open menu isn't cut off
        p.add_style_tag(content=crop + " #page-body { min-height: 380px; }")
        p.click("#quickmod-top .dropdown-trigger")
        p.wait_for_selector("#quickmod-top .dropdown:visible")
    shoot.shot("quickmodtop-action-bar", url, admin=True, selector=".action-bar.bar-top", prepare=top_bar)
    shoot.shot("quickmodtop-open", url, admin=True, selector="#page-body", prepare=open_quickmod)
    shoot.shot("quickmodtop-phone", url, admin=True, phone=True, selector="#page-body", prepare=open_quickmod)


def shots_addbottop(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/addbottop: the Add bot button above the list on the ACP's Manage bots page.

    The whole page with both buttons, its top on a desktop, and the page on a
    phone. A new board's own list of bots is enough, so it needs no --seed.
    """
    url = "adm/index.php?i=acp_bots&mode=bots&sid={sid}"

    def wait(p) -> None:
        p.wait_for_selector("#addbottop input[name=add]")
    shoot.shot("addbottop-top", url, admin=True, prepare=wait)
    shoot.shot("addbottop-full", url, admin=True, full_page=True, prepare=wait)
    shoot.shot("addbottop-phone", url, admin=True, phone=True, prepare=lambda p: (
        wait(p), p.locator("#main h1").first.evaluate("e => e.scrollIntoView()")))


def shots_viewcountexempt(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/viewcountexempt: the ACP settings and the user permission.

    Both settings are off after an install; they are turned on here so the
    settings page shows them in use. The permission is shown in the Registered
    users group's Misc tab, where it starts as No.
    """
    set_config(board, {"viewcountexempt_authors": "1", "viewcountexempt_admins": "1"})
    shoot.shot("viewcountexempt-acp-settings",
               "adm/index.php?i=-phpbbmodders-viewcountexempt-acp-main_module&mode=settings&sid={sid}", admin=True,
               selector="#main")
    group = board.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'REGISTERED'")[0][0]

    def open_misc(p) -> None:
        p.click("text=Advanced Permissions")
        p.locator("a:visible", has_text="Misc").first.click()
        p.locator("text=Views do not count in topic and attachment counts").first.wait_for(state="visible")
    shoot.shot("viewcountexempt-permission",
               f"adm/index.php?i=acp_permissions&mode=setting_group_global&group_id[0]={group}&type=u_&sid={{sid}}",
               admin=True, selector="#main", prepare=open_misc)


# Seeded posts come from 127.0.0.1, which the extension hides; this public DNS
# server's address is shown instead.
POSTERIP_EXAMPLE_IP = "8.8.8.8"


def shots_posteripinviewtopic(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/posteripinviewtopic: the IP address in a post's profile column and its lookup popup.

    Use --seed with seed-forum's bin/seed-standard-fixtures.php for a topic
    with replies. The busiest topic's posts get POSTER_IP_EXAMPLE_IP. The IP
    is shown only to moderators, so both shots are taken as the admin. The
    popup is a real lookup: the board asks ip-api.com, so the run needs
    internet access.
    """
    _, topic = busiest_forum_and_topic(board)
    board.sql("UPDATE phpbb_posts SET poster_ip = ? WHERE topic_id = ?", (POSTERIP_EXAMPLE_IP, topic))
    post = board.sql("SELECT post_id FROM phpbb_posts WHERE topic_id = ? ORDER BY post_time, post_id LIMIT 1",
                     (topic,))[0][0]

    def look_up(p) -> None:
        p.click(f"#p{post} a.posterip")
        p.wait_for_selector("#phpbb_alert:visible")
        p.wait_for_timeout(400)  # the popup fades in
    shoot.shot("posteripinviewtopic-viewtopic", f"viewtopic.php?t={topic}&sid={{sid}}", admin=True,
               selector=f"#p{post}")
    shoot.shot("posteripinviewtopic-lookup", f"viewtopic.php?t={topic}&sid={{sid}}", admin=True, prepare=look_up)


def shots_elonw(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/elonw: a post with an external link, marked with the new-window icon, next to a link
    to the board itself, and the setting in the UCP.

    Needs a board with posts: run with --seed and seed-forum's
    bin/seed-standard-fixtures.php. The first post of the busiest topic is
    rewritten to hold both links.
    """
    _, topic = busiest_forum_and_topic(board)
    post = board.sql("SELECT topic_first_post_id FROM phpbb_topics WHERE topic_id = ?", (topic,))[0][0]
    text = ("Version 2.0 is out. The full release notes are on the "
            "[url=https://www.example.org/releases/2.0]project site[/url], and questions about the "
            f"update go in our [url={board.base}/viewforum.php?f=2]support forum[/url].")
    board.php("$t = " + php_string(text) + "; $uid = $bit = ''; $flags = 0;"
              "generate_text_for_storage($t, $uid, $bit, $flags, true, true, true);"
              "$db->sql_query('UPDATE ' . POSTS_TABLE . ' SET ' . $db->sql_build_array('UPDATE', "
              "['post_text' => $t, 'bbcode_uid' => $uid, 'bbcode_bitfield' => $bit]) . ' WHERE post_id = "
              + str(int(post)) + "');", check=True)
    board.purge_cache()
    shoot.shot("elonw-post-links", f"viewtopic.php?t={topic}", selector=f"#p{post}")
    shoot.shot("elonw-ucp-setting", "ucp.php?i=ucp_prefs&mode=personal&sid={sid}", admin=True,
               selector="form#ucp")


def shots_genders(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/genders: the gender selector, genders on posts and profiles, and the ACP settings.

    Needs a board with posts by several members: run with --seed and
    seed-forum's bin/seed-standard-fixtures.php. Every member gets a gender,
    cycling through the first few choices. genders-ucp-profile,
    genders-viewtopic, genders-profile and genders-acp-settings use the
    default settings (icon only, User Statistics). genders-viewtopic-text,
    genders-profile-details and genders-acp-settings-changed show the
    1.4.0-dev settings: gender text before the icon, the phpBB 3.0 MOD
    prosilver icon set, and gender in the main profile details.
    """
    users = [row[0] for row in board.sql("SELECT user_id FROM phpbb_users WHERE user_type IN (0, 3) ORDER BY user_id")]
    for n, user_id in enumerate(users):
        board.sql("UPDATE phpbb_users SET user_gender = ? WHERE user_id = ?", (n % 4 + 1, user_id))
    board.sql("UPDATE phpbb_users SET user_gender = 2 WHERE user_id = 2")
    board.purge_cache()
    _, topic = busiest_forum_and_topic(board)
    acp = "adm/index.php?i=-phpbbmodders-genders-acp-settings_module&mode=settings&sid={sid}"

    def first_posts(p) -> None:
        # Keep the title and the first three posts
        p.add_style_tag(content="#page-body > .post:nth-of-type(n+4) ~ *:not(.action-bar.bar-top),"
                                "#page-body > .post:nth-of-type(n+4) { display: none; }")
    shoot.shot("genders-ucp-profile", "ucp.php?i=ucp_profile&mode=profile_info&sid={sid}", admin=True,
               selector="form#ucp")
    shoot.shot("genders-viewtopic", f"viewtopic.php?t={topic}", selector="#page-body", prepare=first_posts)
    shoot.shot("genders-profile", "memberlist.php?mode=viewprofile&u=2&sid={sid}", admin=True, selector="#page-body")
    shoot.shot("genders-acp-settings", acp, admin=True, full_page=True)

    set_config(board, {"genders_show_text": "1", "genders_icon_set": "prosilver", "genders_profile_details": "1"})
    shoot.shot("genders-viewtopic-text", f"viewtopic.php?t={topic}", selector="#page-body", prepare=first_posts)
    shoot.shot("genders-profile-details", "memberlist.php?mode=viewprofile&u=2&sid={sid}", admin=True,
               selector="#page-body")
    shoot.shot("genders-acp-settings-changed", acp, admin=True, full_page=True)


def shots_adduser(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/adduser: the Add User page, the CSV check page, the admin-copy setting and the export pages.

    Board email is on and the new-member post limit is set, so every option
    shows; nothing is created or sent. adduser-add-user has Global
    moderators chosen as the group, so the default-group choice offers it.
    adduser-csv-check is the check page for a small file with one row of
    each kind of problem. adduser-acp-admin-copy is the User registration
    settings section that holds the admin-copy setting. adduser-export is the
    founder-only export form, and adduser-export-files lists two exports the
    page saved first (all users, then only Administrators); both files are
    deleted afterwards.
    """
    set_config(board, {"email_enable": "1", "require_activation": "0", "new_member_post_limit": "3",
                       "allow_birthdays": "1"})
    acp = "adm/index.php?i=-phpbbmodders-adduser-acp-adduser_module&mode={mode}&sid={sid}"
    csv_file = board.root / "store" / "adduser-screenshot.csv"
    csv_file.write_text("username,email,password,lang,birthday\n"
                        "Jane Doe,jane@example.com,,en,14-02-1990\n"
                        "John Smith,john@example.com,,,\n"
                        "Maria Garcia,maria@example.com,Correct-horse-42,en,\n"
                        "Jane Doe,jane.doe@example.com,,,\n"
                        "Sam Lee,not-an-email,,,31-02-1995\n")
    shoot.cleanup.append(csv_file)

    def choose_group(p) -> None:
        p.select_option("#group", label="Global moderators")
        p.locator("label.default_group").wait_for(state="visible")
        p.wait_for_timeout(400)

    def check_rows(p) -> None:
        p.set_input_files("#csv_file", str(csv_file))
        p.click("input[name=preview]")
        p.locator("table.table1").first.wait_for()

    shoot.shot("adduser-add-user", acp.replace("{mode}", "main"), admin=True, full_page=True, prepare=choose_group)
    shoot.shot("adduser-csv-check", acp.replace("{mode}", "csv"), admin=True, full_page=True, prepare=check_rows)
    shoot.shot("adduser-acp-admin-copy", "adm/index.php?i=acp_board&mode=registration&sid={sid}", admin=True,
               selector='fieldset:has(input[name="config[adduser_admin_copy]"])')

    # The founder-only export pages, from adduser 1.0.7 on
    if not (board.root / "ext/phpbbmodders/adduser/user_export.php").is_file():
        return
    shoot.cleanup.append(board.root / "store" / "phpbbmodders_adduser")

    def export_twice(p) -> None:
        """Save two exports through the export page, then open the export files list."""
        export_url = p.url.replace("mode=exports", "mode=export")
        list_url = p.url
        for group in ("All users", "Administrators"):
            p.goto(export_url, wait_until="networkidle")
            p.select_option("#group", label=group)
            p.wait_for_timeout(1200)  # phpBB's minimum time before a form may be submitted
            p.click("input[name=export]")
            p.get_by_text("The export file was saved").wait_for()
            p.wait_for_timeout(1100)  # two exports a second apart get different names
        p.goto(list_url, wait_until="networkidle")
        p.locator("table.table1").first.wait_for()

    shoot.shot("adduser-export", acp.replace("{mode}", "export"), admin=True, full_page=True)
    shoot.shot("adduser-export-files", acp.replace("{mode}", "exports"), admin=True, full_page=True,
               prepare=export_twice)


def shots_autodbbackup(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/autodbbackup: the ACP settings and its backups in ACP Restore.

    autodbbackup-acp-settings shows daily gzip backups keeping seven copies.
    autodbbackup-acp-restore is phpBB's Restore page after the backup cron
    has run twice; the backups it made are deleted afterwards.
    autodbbackup-update-settings and -update-directory-error are the
    11/07/2026 update gallery: a six-hour schedule with a custom backup
    directory, and the error for a directory inside the board.
    """
    set_config(board, {"auto_db_backup_enable": "1", "auto_db_backup_filetype": "gzip",
                       "auto_db_backup_gc": "86400", "auto_db_backup_gc_unit": "days",
                       "auto_db_backup_copies": "7"})
    acp = "adm/index.php?i=-phpbbmodders-autodbbackup-acp-auto_db_backup_module&mode=settings&sid={sid}"
    shoot.shot("autodbbackup-acp-settings", acp, admin=True, full_page=True)

    before = set((board.root / "store").glob("backup_*"))
    for _ in range(2):
        board.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'auto_db_backup_last_gc'")
        board.purge_cache()
        board.cli("cron:run", "phpbbmodders.autodbbackup.cron.task.auto_db_backup")
        time.sleep(1.1)  # a new second, so the two backups get different times
    shoot.cleanup.extend(set((board.root / "store").glob("backup_*")) - before)
    shoot.shot("autodbbackup-acp-restore", "adm/index.php?i=acp_database&mode=restore&sid={sid}", admin=True,
               selector="#main")

    # The 11/07/2026 update gallery: an hourly schedule with a custom backup directory,
    # and the error for a directory inside the board (needs the directory setting)
    if board.sql("SELECT 1 FROM phpbb_config WHERE config_name = 'auto_db_backup_directory'"):
        # Last run now, so the next backup time shown is six hours ahead, not in the past
        set_config(board, {"auto_db_backup_gc": "21600", "auto_db_backup_gc_unit": "hours",
                           "auto_db_backup_last_gc": str(int(time.time())),
                           "auto_db_backup_directory": "/var/backups/phpbb"})
        shoot.shot("autodbbackup-update-settings", acp, admin=True, full_page=True)
        set_config(board, {"auto_db_backup_directory": ""})

        def public_directory(p) -> None:
            p.fill("#auto_db_backup_directory", str(board.root / "store"))
            p.wait_for_timeout(1200)  # phpBB's minimum time before a form may be submitted
            p.click("#submit")
            p.locator(".errorbox").wait_for()
        shoot.shot("autodbbackup-update-directory-error", acp, admin=True, full_page=True, prepare=public_directory)


def shots_translationhelper(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/translationhelper: the extensions page right after an extension upgrade (with
    the "put back" notice), the editor showing a string whose English changed, the older English
    versions page, and the settings.

    Needs seed-forum's fixtures: run with --seed and seed-forum's
    bin/seed-standard-fixtures.php. seed-forum's bin/seed-translationhelper-fixtures.php,
    next to it, adds a test Swedish language and the seedforum/translatable 1.0.0
    fixture extension; a translation is then saved through the extension, and
    bin/translationhelper-upgrade-fixture.php replaces the fixture with 1.1.0 the way an
    upgrade does.
    """
    if not args.seed:
        raise RuntimeError("run with --seed and seed-forum's bin/seed-standard-fixtures.php")
    seed_bin = Path(args.seed).resolve().parent
    try:
        _translationhelper_shots(board, shoot, seed_bin)
    finally:
        # The fixtures are files, which the board's database reset does not undo
        for leftover in ("ext/seedforum", "language/sv", "store/phpbbmodders_translationhelper"):
            shutil.rmtree(board.root / leftover, ignore_errors=True)


def _translationhelper_shots(board: Board, shoot: Shooter, seed_bin: Path) -> None:
    """The work of shots_translationhelper(), whose caller removes the fixture files afterwards."""
    for script in ("seed-translationhelper-fixtures.php",):
        done = subprocess.run(["php", "-d", "opcache.enable_cli=0", str(seed_bin / script), str(board.root)],
                              capture_output=True, text=True)
        if done.returncode != 0:
            raise RuntimeError(f"{script} failed: {(done.stderr or done.stdout).strip()[-300:]}")
    board.purge_cache()
    texts = {
        '["TRANSLATABLE_QUOTE"]': "Det är en citerad text",
        '["TRANSLATABLE_HTML"]': "Läs <strong>reglerna</strong> först.",
        '["TRANSLATABLE_POSTS",1]': "%d inlägg",
        '["TRANSLATABLE_POSTS",2]': "%d inlägg",
    }
    saved = board.php("$m = $phpbb_container->get('phpbbmodders.translationhelper.manager');"
                      "$m->take_snapshots(true);"
                      f"$p = $m->save_file('seedforum/translatable', 'sv', 'common.php', json_decode({json.dumps(json.dumps(texts))}, true), [], 2);"
                      "echo $p ? 'problems' : 'saved';", check=True)
    if "saved" not in saved:
        raise RuntimeError(f"saving the fixture translation failed: {saved.strip()[-300:]}")
    upgraded = subprocess.run(["php", str(seed_bin / "translationhelper-upgrade-fixture.php"), str(board.root)],
                              capture_output=True, text=True)
    if upgraded.returncode != 0:
        raise RuntimeError(f"upgrade fixture failed: {(upgraded.stderr or upgraded.stdout).strip()[-300:]}")

    acp = "adm/index.php?i=-phpbbmodders-translationhelper-acp-main_module&mode={mode}&sid={{sid}}"
    ext = acp.format(mode="extensions") + "&lang=sv"
    shoot.shot("translationhelper-extensions", ext, admin=True, full_page=True)
    shoot.shot("translationhelper-editor", ext + "&action=edit&ext=seedforum%2Ftranslatable&file=common.php",
               admin=True, full_page=True)
    shoot.shot("translationhelper-versions", ext + "&action=versions&ext=seedforum%2Ftranslatable",
               admin=True, full_page=True)
    shoot.shot("translationhelper-settings", acp.format(mode="settings"), admin=True, full_page=True)


def shots_seenotes(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/seenotes: the reason line next to a post and on a profile, the notes button
    next to a post by a member without a reason, the MCP post notice, MCP → Moderator notes, and
    the ACP pages.

    Needs seed-forum's fixtures: run with --seed and seed-forum's
    bin/seed-standard-fixtures.php; seed-forum's bin/seed-seenotes-fixtures.php,
    next to it, then gives the members reasons, notes and warnings. Reasons are
    only shown to staff, so every shot is taken as the admin.
    """
    if not args.seed:
        raise RuntimeError("run with --seed and seed-forum's bin/seed-standard-fixtures.php")
    fixtures = Path(args.seed).resolve().parent / "seed-seenotes-fixtures.php"
    seeded = subprocess.run(["php", "-d", "opcache.enable_cli=0", str(fixtures), str(board.root)],
                            capture_output=True, text=True)
    if seeded.returncode != 0:
        raise RuntimeError(f"See Notes fixtures failed: {(seeded.stderr or seeded.stdout).strip()[-300:]}")
    board.purge_cache()

    alex = board.sql("SELECT user_id FROM phpbb_users WHERE username = 'forum_alex'")[0][0]
    drew = board.sql("SELECT user_id FROM phpbb_users WHERE username = 'forum_drew'")[0][0]
    post = board.sql("SELECT post_id FROM phpbb_posts WHERE poster_id = ? ORDER BY post_time DESC LIMIT 1", (alex,))[0][0]
    topic = board.sql("SELECT topic_id FROM phpbb_posts WHERE post_id = ?", (post,))[0][0]
    mcp = "mcp.php?i=-phpbbmodders-seenotes-mcp-main_module&mode=notes&u={user}&sid={{sid}}"
    acp = "adm/index.php?i=-phpbbmodders-seenotes-acp-main_module&mode={mode}&sid={{sid}}"
    shoot.shot("seenotes-viewtopic", f"viewtopic.php?t={topic}&sid={{sid}}", admin=True, selector=f"#p{post}")
    shoot.shot("seenotes-profile", f"memberlist.php?mode=viewprofile&u={alex}&sid={{sid}}", admin=True,
               selector="form#viewprofile")
    drew_post = board.sql("SELECT post_id FROM phpbb_posts WHERE poster_id = ? ORDER BY post_time DESC LIMIT 1",
                          (drew,))[0][0]
    drew_topic = board.sql("SELECT topic_id FROM phpbb_posts WHERE post_id = ?", (drew_post,))[0][0]
    shoot.shot("seenotes-post-button", f"viewtopic.php?t={drew_topic}&sid={{sid}}", admin=True,
               selector=f"#p{drew_post}")
    shoot.shot("seenotes-mcp-notes", mcp.format(user=alex), admin=True, selector="#page-body")
    shoot.shot("seenotes-mcp-post", f"mcp.php?i=main&mode=post_details&p={post}&sid={{sid}}", admin=True,
               selector="#page-body")
    shoot.shot("seenotes-acp-reasons", acp.format(mode="reasons"), admin=True, full_page=True)
    shoot.shot("seenotes-acp-settings", acp.format(mode="settings"), admin=True, full_page=True)
    shoot.shot("seenotes-acp-users", f"adm/index.php?i=users&mode=seenotes&u={alex}&sid={{sid}}", admin=True,
               full_page=True)


def shots_prunenotifications(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/prunenotifications: the ACP page, the Prune now confirmation and the finished prune.

    Needs seed-forum's fixtures: run with --seed and seed-forum's
    bin/seed-standard-fixtures.php. Three members are made dormant (last
    visits two to five years ago) and get 1,840 unread notifications between
    them; the admin keeps 12. prunenotifications-acp shows the counts and the
    settings, prunenotifications-acp-confirm the confirmation, and
    prunenotifications-acp-done the message after all batches ran and the
    table was optimized.
    """
    if not args.seed:
        raise RuntimeError("run with --seed and seed-forum's bin/seed-standard-fixtures.php")
    members = [r[0] for r in board.sql("SELECT user_id FROM phpbb_users WHERE user_type IN (0, 1) "
                                       "AND user_id <> 2 ORDER BY user_id")][:3]
    if len(members) < 3:
        raise RuntimeError("the seeded board needs at least three members besides the admin")
    year = 365 * 86400
    now = int(time.time())
    for user_id, (years, count) in zip(members, ((2.2, 1200), (3.5, 480), (5, 160))):
        board.sql("UPDATE phpbb_users SET user_lastvisit = ?, user_regdate = ? WHERE user_id = ?",
                  (now - int(years * year), now - int((years + 1) * year), user_id))
        board.php("for ($i = 0; $i < %d; $i++) { $db->sql_query('INSERT INTO ' . NOTIFICATIONS_TABLE . ' '"
                  " . $db->sql_build_array('INSERT', ['notification_type_id' => 1, 'item_id' => $i + 1,"
                  " 'item_parent_id' => 0, 'user_id' => %d, 'notification_read' => 0,"
                  " 'notification_time' => %d, 'notification_data' => ''])); }"
                  % (count, user_id, now - int(years * year)), check=True)
    board.php("for ($i = 0; $i < 12; $i++) { $db->sql_query('INSERT INTO ' . NOTIFICATIONS_TABLE . ' '"
              " . $db->sql_build_array('INSERT', ['notification_type_id' => 1, 'item_id' => $i + 1,"
              " 'item_parent_id' => 0, 'user_id' => 2, 'notification_read' => 0, 'notification_time' => %d,"
              " 'notification_data' => ''])); }" % now, check=True)
    set_config(board, {"prunenotifications_days": "730", "prunenotifications_batch": "500",
                       "prunenotifications_cron_enable": "1", "prunenotifications_auto_optimize": "1"})
    acp = "adm/index.php?i=-phpbbmodders-prunenotifications-acp-main_module&mode=settings&sid={sid}"
    shoot.shot("prunenotifications-acp", acp, admin=True, full_page=True)

    def open_confirm(p) -> None:
        p.wait_for_timeout(1200)  # phpBB's minimum time before a form may be submitted
        p.click("#prunenotifications_prune")
        p.locator("form#confirm").wait_for()
    shoot.shot("prunenotifications-acp-confirm", acp, admin=True, full_page=True, prepare=open_confirm)

    def run_prune(p) -> None:
        open_confirm(p)
        p.click("form#confirm input[name=confirm]")
        # The batches follow each other by meta refresh; wait for the final message
        p.get_by_text("The notifications table was optimized").wait_for(timeout=120000)
    shoot.shot("prunenotifications-acp-done", acp, admin=True, full_page=True, prepare=run_prune)


def shots_restorejumpbox(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/restorejumpbox: the "Jump to" selector open at the bottom of a forum page, a topic
    page and a forum page on a phone, all as a guest, and its ACP Load settings fieldset.

    The extension does nothing while core still has its own jumpbox, so it needs --seed-board with a
    board built from phpbb/phpbb#6927 and seed-forum's bin/seed-standard-fixtures.php, for example the
    one db-matrix.sh -b master -d sqlite -P 6927 -k keeps. General Discussion has the nested Member
    Projects forum; the Staff Room is hidden from guests, so it is left out of their selector.
    """
    if not isinstance(board, SeedBoard) or board.sql("SELECT config_value FROM phpbb_config "
                                                      "WHERE config_name = 'load_jumpbox'"):
        raise RuntimeError("needs --seed-board with a phpBB built from phpbb/phpbb#6927 "
                           "(db-matrix.sh -b master -d sqlite -P 6927 -k)")
    forum = board.sql("SELECT forum_id FROM phpbb_forums WHERE forum_name = 'General Discussion'")[0][0]
    topic = board.sql("SELECT topic_id FROM phpbb_topics WHERE forum_id = ? "
                      "ORDER BY topic_posts_approved DESC, topic_id LIMIT 1", (int(forum),))[0][0]

    def open_jumpbox(p) -> None:
        button = p.locator("#jumpbox .dropdown-trigger")
        button.scroll_into_view_if_needed()
        p.mouse.wheel(0, 10000)  # to the bottom of the page, so the list has room to open upwards
        button.click()
        p.locator("#restorejumpbox-links").wait_for(state="visible")

    shoot.shot("forum", f"viewforum.php?f={forum}", prepare=open_jumpbox)
    shoot.shot("topic", f"viewtopic.php?t={topic}", prepare=open_jumpbox)
    shoot.shot("mobile", f"viewforum.php?f={forum}", phone=True, prepare=open_jumpbox)
    shoot.shot("acp-load-settings", "adm/index.php?i=acp_board&mode=load&sid={sid}", admin=True,
               selector="fieldset:has(input[name='config[restorejumpbox_visible]'])")


TTT_SHOTS_PHP = (
    # Titania permissions for the admin, a category, an approved contribution with an author profile, and two
    # topics of the standard fixtures that guests can read, with at least four approved posts each
    "$r = $db->sql_query('SELECT auth_option_id FROM ' . ACL_OPTIONS_TABLE . \" WHERE auth_option \" . $db->sql_like_expression('u_titania' . $db->get_any_char()));"
    "$rows = []; while ($o = $db->sql_fetchrow($r)) { $rows[] = ['user_id' => 2, 'forum_id' => 0, 'auth_option_id' => (int) $o['auth_option_id'], 'auth_role_id' => 0, 'auth_setting' => 1]; }"
    "$db->sql_freeresult($r);"
    "$db->sql_query('DELETE FROM ' . ACL_USERS_TABLE . ' WHERE user_id = 2 AND forum_id = 0 AND auth_role_id = 0');"
    "$db->sql_multi_insert(ACL_USERS_TABLE, $rows); $auth->acl_clear_prefetch();"
    "$r = $db->sql_query(\"SELECT contrib_id FROM customisation_contribs WHERE contrib_name_clean = 'topic-tools'\"); $contrib = (int) $db->sql_fetchfield('contrib_id'); $db->sql_freeresult($r);"
    "if (!$contrib) {"
    " $r = $db->sql_query('SELECT MAX(right_id) AS r FROM customisation_categories'); $right = (int) $db->sql_fetchfield('r'); $db->sql_freeresult($r);"
    " $db->sql_query('INSERT INTO customisation_categories ' . $db->sql_build_array('INSERT', ['parent_id' => 0, 'left_id' => $right + 1, 'right_id' => $right + 2,"
    "  'category_type' => 8, 'category_name' => 'Board Tools', 'category_name_clean' => 'board-tools', 'category_desc' => '', 'category_contribs' => 1]));"
    " $category = (int) $db->sql_nextid();"
    " $db->sql_query('INSERT INTO customisation_contribs ' . $db->sql_build_array('INSERT', ['contrib_user_id' => 2, 'contrib_type' => 8,"
    "  'contrib_name' => 'Topic Tools', 'contrib_name_clean' => 'topic-tools', 'contrib_desc' => 'Adds a few handy tools for topics.',"
    "  'contrib_status' => 2, 'contrib_visible' => 1, 'contrib_categories' => (string) $category, 'contrib_creation_time' => time() - 86400 * 40, 'contrib_last_update' => time() - 86400 * 3]));"
    " $contrib = (int) $db->sql_nextid();"
    " $db->sql_query('INSERT INTO customisation_contrib_in_categories ' . $db->sql_build_array('INSERT', ['contrib_id' => $contrib, 'category_id' => $category]));"
    " $r = $db->sql_query('SELECT user_id FROM customisation_authors WHERE user_id = 2');"
    " if (!$db->sql_fetchrow($r)) { $db->sql_query('INSERT INTO customisation_authors ' . $db->sql_build_array('INSERT', ['user_id' => 2, 'author_contribs' => 1, 'author_desc' => ''])); }"
    " $db->sql_freeresult($r); }"
    "$readers = $auth->acl_get_list(ANONYMOUS, 'f_read'); $listers = $auth->acl_get_list(ANONYMOUS, 'f_list');"
    "$r = $db->sql_query('SELECT t.topic_id, t.forum_id FROM ' . TOPICS_TABLE . ' t JOIN ' . FORUMS_TABLE . \" f ON f.forum_id = t.forum_id"
    " WHERE f.forum_password = '' AND t.topic_status = 0 AND t.topic_visibility = 1 AND t.topic_moved_id = 0 AND t.topic_posts_approved >= 4\""
    " . ' ORDER BY t.topic_posts_approved DESC, t.topic_id');"
    "$topics = []; while ($t = $db->sql_fetchrow($r)) { $f = (int) $t['forum_id'];"
    " if (in_array(ANONYMOUS, $readers[$f]['f_read'] ?? []) && in_array(ANONYMOUS, $listers[$f]['f_list'] ?? [])) { $topics[] = (int) $t['topic_id']; }"
    " if (count($topics) === 2) { break; } }"
    "$db->sql_freeresult($r);"
    "echo json_encode(['contrib' => $contrib, 'topics' => $topics]);"
)


def shots_titaniatopictransfer(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/titaniatopictransfer: the Quick-mod option, the transfer page, the Titania support topic
    the replies went to, and a forum topic closed after a copy, with its closing reply and link.

    phpBB 4.0 and Titania only: needs --seed-board with a board that has Titania enabled before the
    extension and seed-forum's standard fixtures, for example the one db-matrix.sh -b master -d sqlite -k
    keeps when given the Titania checkout first. Sets up an approved "Topic Tools" contribution and gives
    the admin Titania's permissions, then transfers two replies of the busiest public topic and copies and
    closes the next one, as the admin, over HTTP.
    """
    if not isinstance(board, SeedBoard) or not board.sql("SELECT ext_active FROM phpbb_ext WHERE ext_name = 'phpbb/titania' "
                                                          "AND ext_active = 1"):
        raise RuntimeError("needs --seed-board with Titania enabled (db-matrix.sh -b master -d sqlite -k "
                           "path/to/customisation-db path/to/titaniatopictransfer)")
    out = board.php(TTT_SHOTS_PHP).strip().splitlines()
    setup = json.loads(out[-1]) if out and out[-1].startswith("{") else {}
    if len(setup.get("topics", [])) < 2:
        raise RuntimeError(f"could not set up the contribution and topics: {' '.join(out)[-300:]}")
    board.purge_cache()
    contrib = str(setup["contrib"])
    moved_topic, copied_topic = setup["topics"]
    moved_posts = [int(r[0]) for r in board.sql("SELECT post_id FROM phpbb_posts WHERE topic_id = ? AND post_visibility = 1 "
                                                "ORDER BY post_time, post_id", (moved_topic,))]

    def open_quickmod(p) -> None:
        trigger = p.locator(".quickmod .dropdown-trigger").first
        trigger.scroll_into_view_if_needed()
        p.mouse.wheel(0, 10000)
        trigger.click()
        # The transfer is the last option, below where the list starts to scroll
        p.locator("#quickmod .dropdown-contents").evaluate("list => { list.scrollTop = list.scrollHeight; }")
        option = p.locator("#quickmod a", has_text="Transfer to Titania support")
        option.wait_for(state="visible")
        option.hover()

    def fill_form(p) -> None:
        for post_id in moved_posts[-2:]:
            p.locator(f"input[name='posts[]'][value='{post_id}']").check()
        p.locator("#contribution_id").fill(contrib)

    shoot.shot("transfer-quickmod", f"viewtopic.php?t={moved_topic}&sid={{sid}}", admin=True, prepare=open_quickmod)
    shoot.shot("transfer-page", board.route(f"titania-transfer/{moved_topic}") + "?sid={sid}", admin=True,
               selector="#page-body", prepare=fill_form)

    admin = requests.Session()
    board.login(admin)

    def transfer(topic: int, data: dict) -> str:
        page_url = f"{board.base}/" + board.route(f"titania-transfer/{topic}")
        page = admin.get(page_url, timeout=30).text
        token = dict(re.findall(r'name="(form_token|creation_time)" value="([^"]*)"', page))
        time.sleep(1.1)  # phpBB's minimum time before a form may be submitted
        response = admin.post(page_url, data={**token, **data, "contribution_id": contrib, "submit": ""}, timeout=60)
        if "/db/" not in response.url:
            raise RuntimeError(f"the transfer of topic {topic} did not reach Titania")
        return response.url.replace(board.base + "/", "")

    titania_url = transfer(moved_topic, {"posts[]": moved_posts[-2:]})
    shoot.shot("transfer-titania-topic", titania_url, selector="#page-body")

    copied_posts = [int(r[0]) for r in board.sql("SELECT post_id FROM phpbb_posts WHERE topic_id = ? AND post_visibility = 1",
                                                 (copied_topic,))]
    transfer(copied_topic, {"posts[]": copied_posts, "copy_topic": "1",
                            "reason": "Support for Topic Tools now happens in its Customisation Database topic."})

    # The closing reply, which links to the Titania topic
    shoot.shot("transfer-closed-topic", f"viewtopic.php?t={copied_topic}", selector=".post:has(.content a[href*='/db/'])")


# Seeded members get these flags (by image file), the busiest topic's posters first, so the index
# summary and the flag pages have several flags with more than one member.
# Flags for the board's members, busiest topic's posters first, then for the made-up members below
NATIONALFLAGS_EXAMPLE_FLAGS = ["us.png", "ca.png", "gb.png", "us.png", "de.png", "fr.png"]
NATIONALFLAGS_EXAMPLE_MEMBERS = {
    "Amelia": "us.png", "Benoit": "fr.png", "Carlos": "mx.png", "Daan": "nl.png", "Elena": "it.png",
    "Farid": "ma.png", "Greta": "de.png", "Hiroshi": "jp.png", "Ingrid": "se.png", "Joao": "br.png",
    "Kiri": "nz.png", "Liam": "ie.png", "Mateusz": "pl.png", "Noor": "in.png", "Oliver": "au.png",
    "Pilar": "es.png", "Quinn": "us.png", "Rosa": "br.png", "Sven": "se.png", "Tane": "nz.png",
    "Umar": "ke.png", "Vera": "us.png", "Wei": "sg.png", "Yusuf": "tr.png"}
NATIONALFLAGS_PASSWORD = "Example-Pass-1"  # made-up member on a disposable board


def shots_nationalflags(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/nationalflags (formerly rmcgirr83/nationalflags): every place a flag is shown or
    chosen on the board, and the ACP pages.

    Needs a board with members and posts: run with --seed and seed-forum's
    bin/seed-standard-fixtures.php. Every member gets a flag from
    NATIONALFLAGS_EXAMPLE_FLAGS, and NATIONALFLAGS_EXAMPLE_MEMBERS are added so
    the flag lists are filled. One more member has no flag and sees the reminder
    to choose one. A private message to the admin is added too.
    """
    flags = {image: flag_id for flag_id, image in board.sql("SELECT flag_id, flag_image FROM phpbb_flags")}
    forum, topic = busiest_forum_and_topic(board)
    users = [row[0] for row in board.sql(
        "SELECT u.user_id FROM phpbb_users u LEFT JOIN phpbb_posts p ON p.poster_id = u.user_id AND p.topic_id = ? "
        "WHERE u.user_type IN (0, 3) GROUP BY u.user_id ORDER BY MIN(p.post_time) IS NULL, MIN(p.post_time), "
        "u.user_id", (topic,))]
    for n, user_id in enumerate(users):
        image = NATIONALFLAGS_EXAMPLE_FLAGS[n % len(NATIONALFLAGS_EXAMPLE_FLAGS)]
        board.sql("UPDATE phpbb_users SET user_flag = ? WHERE user_id = ?", (flags[image], user_id))
    for name, image in NATIONALFLAGS_EXAMPLE_MEMBERS.items():
        board.sql("UPDATE phpbb_users SET user_flag = ? WHERE user_id = ?",
                  (flags[image], board.add_user(name, NATIONALFLAGS_PASSWORD)))
    board.add_user("Zoe", NATIONALFLAGS_PASSWORD)
    admin = board.sql("SELECT user_id FROM phpbb_users WHERE username = ?", (board.admin_user,))[0][0]
    sender = next(user_id for user_id in users if user_id != admin)
    message = int(board.php(
        "require 'includes/functions_privmsgs.php';"
        f"$row = $db->sql_fetchrow($db->sql_query('SELECT * FROM ' . USERS_TABLE . ' WHERE user_id = {int(sender)}'));"
        "$text = 'Hello! I just chose my flag in the User Control Panel. It shows next to my name now.';"
        "$uid = $bitfield = ''; $options = 0; generate_text_for_storage($text, $uid, $bitfield, $options);"
        f"$data = ['address_list' => ['u' => [{int(admin)} => 'to']], 'from_user_id' => (int) $row['user_id'],"
        "'from_username' => $row['username'], 'from_user_ip' => '127.0.0.1', 'icon_id' => 0, 'enable_sig' => false,"
        "'enable_bbcode' => true, 'enable_smilies' => true, 'enable_urls' => true, 'bbcode_bitfield' => $bitfield,"
        "'bbcode_uid' => $uid, 'message' => $text];"
        "echo submit_pm('post', 'My new flag', $data, false);", check=True).strip().splitlines()[-1])
    board.purge_cache()
    posts = [row[0] for row in board.sql(
        "SELECT post_id FROM phpbb_posts WHERE topic_id = ? ORDER BY post_time, post_id LIMIT 2", (topic,))]
    # The ACP module from its stored class name, so the shots work under the old and the new vendor name
    module = board.sql("SELECT module_basename FROM phpbb_modules WHERE module_basename LIKE '%nationalflags_module' "
                       "AND module_mode = 'config'")[0][0]
    acp = "adm/index.php?i=" + module.replace("\\", "-") + "&mode={mode}&sid={sid}"

    def agree_to_terms(p) -> None:
        p.click("input[name=agreed]")
        p.locator("select[name=user_flag]").wait_for(state="visible")

    # The last category with the flags below it; the second one has several forums with posts
    shoot.shot("nationalflags-index", "index.php", selector="#page-body .forabg:not(#flags) >> nth=-1", until="#flags")
    shoot.shot("nationalflags-index-phone", "index.php", phone=True, selector="#flags")
    shoot.shot("nationalflags-index-last-post", "index.php", selector="#page-body .forabg:not(#flags) >> nth=1")
    shoot.shot("nationalflags-viewforum", f"viewforum.php?f={forum}", selector=".forumbg:not(.announcement)")
    shoot.shot("nationalflags-flags-list", "app.php/flags", selector="#page-body")
    shoot.shot("nationalflags-flag-users", "app.php/flags/US", selector="#page-body")
    shoot.shot("nationalflags-viewtopic", f"viewtopic.php?t={topic}", selector=f"#p{posts[0]}", until=f"#p{posts[-1]}")
    shoot.shot("nationalflags-search", "search.php?keywords=the&sr=posts", selector=".search.post")
    shoot.shot("nationalflags-registration", "ucp.php?mode=register", selector="form#register", prepare=agree_to_terms)
    member = requests.Session()
    board.login(member, "Zoe", NATIONALFLAGS_PASSWORD)
    shoot.shot("nationalflags-message", "index.php", session=member, selector="#nav-breadcrumbs",
               until="#information_flags")
    shoot.shot("nationalflags-profile", f"memberlist.php?mode=viewprofile&u={sender}&sid={{sid}}", admin=True,
               selector="form#viewprofile")
    shoot.shot("nationalflags-memberlist", "memberlist.php?sid={sid}", admin=True, selector="#page-body")
    shoot.shot("nationalflags-ucp-profile", "ucp.php?i=ucp_profile&mode=profile_info&sid={sid}", admin=True,
               selector="#page-body")
    shoot.shot("nationalflags-pm", f"ucp.php?i=pm&mode=view&f=0&p={message}&sid={{sid}}", admin=True,
               selector="#page-body")
    shoot.shot("nationalflags-acp-settings", acp.replace("{mode}", "config"), admin=True, full_page=True)
    shoot.shot("nationalflags-acp-flags", acp.replace("{mode}", "manage"), admin=True, full_page=True)
    shoot.shot("nationalflags-acp-add-flag", acp.replace("{mode}", "manage") + "&action=add", admin=True,
               full_page=True)
    shoot.shot("nationalflags-acp-edit-flag", acp.replace("{mode}", "manage")
               + f"&action=edit&flag_id={flags['us.png']}", admin=True, full_page=True)


def shots_useridviewtopic(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/useridviewtopic: the poster's user ID on a post, and its switch in the ACP Load settings.

    Needs a board with posts: run with --seed and seed-forum's
    bin/seed-standard-fixtures.php. The setting is on after installing.
    """
    _, topic = busiest_forum_and_topic(board)
    post = board.sql("SELECT post_id FROM phpbb_posts WHERE topic_id = ? ORDER BY post_time, post_id LIMIT 1",
                     (topic,))[0][0]
    shoot.shot("useridviewtopic-viewtopic", f"viewtopic.php?t={topic}", selector=f"#p{post}")
    shoot.shot("useridviewtopic-acp-setting", "adm/index.php?i=acp_board&mode=load&sid={sid}", admin=True,
               selector='fieldset:has(input[name="config[load_userid_viewtopic]"])')
def shots_menu(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/menu: the menu above the navbar, a sub-menu open, and the collapsed menu on a phone.

    Shown as a guest with the shipped menu, so the entries for group 528 (which need
    phpbbmodders/groupswitches) stay hidden. The sub-menus open on hover.
    """
    def open_downloads(p) -> None:
        p.hover("ul.bbm-menu > li:has(> a:text-is('Downloads'))")
        p.locator("ul.bbm-menu > li:has(> a:text-is('Downloads')) > ul").wait_for(state="visible")
        # A little room below the header so the open sub-menu is not cut off
        p.add_style_tag(content="#page-header { padding-bottom: 12px; }")

    def open_phone_menu(p) -> None:
        p.click(".bbm-menu-toggle")
        p.locator("ul.bbm-menu").wait_for(state="visible")
    shoot.shot("menu-header", "index.php", selector="#page-header")
    shoot.shot("menu-submenu", "index.php", selector="#page-header", prepare=open_downloads)
    shoot.shot("menu-phone", "index.php", phone=True, selector="#page-header")
    shoot.shot("menu-phone-open", "index.php", phone=True, selector="#page-header", prepare=open_phone_menu)
# Questions and two pending applicants for the Registration Applications screenshots. All names,
# addresses and answers are made up.
REGISTRATIONAPPLICATIONS_QUESTIONS = [
    ("How did you find this board?", 1, 10, 500),
    ("What would you like to talk about here?", 1, 20, 1000),
    ("Anything else the staff should know?", 0, 0, 500),
]
REGISTRATIONAPPLICATIONS_APPLICANTS = [
    ("new_member_sam", "sam@example.com", 7200,
     ["A friend recommended it after I asked about phpBB styles.",
      "Mostly styling and small template changes for my club's forum.", ""]),
    ("river_lee", "river@example.org", 1800,
     ["Search results for extension support.",
      "I maintain a small board and want help with permissions.", "I may post from two time zones."]),
]


def shots_registrationapplications(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """phpbbmodders/registrationapplications: the questions on the registration form, the Applications
    link and queue, the confirmation before approving, and the ACP settings.

    The extension can only be enabled with account activation set to By admin
    and board email on, so BEFORE_ENABLE sets both. REGISTRATIONAPPLICATIONS_QUESTIONS are added and
    REGISTRATIONAPPLICATIONS_APPLICANTS are inactive accounts with pending
    applications. Nothing is approved, denied or sent.
    """
    for order, (label, required, low, high) in enumerate(REGISTRATIONAPPLICATIONS_QUESTIONS, 1):
        board.sql("INSERT INTO phpbb_ra_questions (question_label, question_required, min_chars, max_chars, "
                  "question_order, question_enabled) VALUES (?, ?, ?, ?, ?, 1)", (label, required, low, high, order))
    for username, email, age, answers in REGISTRATIONAPPLICATIONS_APPLICANTS:
        user_id = int(board.php(
            "$id = user_add(['username' => " + php_string(username) + ", 'user_password' => '', "
            "'user_email' => " + php_string(email) + ", 'group_id' => 2, 'user_type' => USER_INACTIVE, "
            "'user_inactive_reason' => INACTIVE_REGISTER, 'user_inactive_time' => time(), 'user_lang' => 'en', "
            "'user_regdate' => time() - " + str(age) + "]); echo $id;", check=True).strip().splitlines()[-1])
        snapshot = [{"label": q[0], "answer": a} for q, a in zip(REGISTRATIONAPPLICATIONS_QUESTIONS, answers)]
        board.sql("INSERT INTO phpbb_ra_applications (user_id, answers, submitted_at, status, reviewed_at, "
                  "reviewer_id) VALUES (?, ?, strftime('%s', 'now') - ?, 'pending', 0, 0)",
                  (user_id, json.dumps(snapshot), age))
    board.purge_cache()
    queue = "app.php/registration-applications?sid={sid}"

    def agree(p) -> None:
        p.click("input[name=agreed]")
        p.locator("#ra_answer_1").wait_for()

    def ask_to_approve(p) -> None:
        p.wait_for_timeout(1500)  # phpBB rejects a form sent too soon after it loaded
        p.locator("button[value=approve]").first.click()
        p.locator("button[name=confirm]").wait_for()
    shoot.shot("registrationapplications-register", "ucp.php?mode=register", selector="#register",
               prepare=agree)
    shoot.shot("registrationapplications-navbar", "index.php?sid={sid}", admin=True, selector=".navbar")
    shoot.shot("registrationapplications-queue", queue, admin=True, selector="#page-body")
    shoot.shot("registrationapplications-confirm", queue, admin=True, selector="#page-body",
               prepare=ask_to_approve)
    shoot.shot("registrationapplications-acp-settings",
               "adm/index.php?i=-phpbbmodders-registrationapplications-acp-main_module&mode=settings&sid={sid}",
               admin=True, full_page=True)


def shots_topicdescription(board: Board, shoot: Shooter, args: argparse.Namespace) -> None:
    """Topic Description: descriptions in a forum's topic list and under a topic's
    title, the characters-left counters on the new topic form, the description settings in
    ACP Post settings, the error for a description that is too long, and, on versions with
    the setting, the error for a missing required description, and a description
    with an ampersand and a linked web address in the topic and topic list. Run with
    --with and a vinny/customtitlelength checkout, it also shows the title
    counter following that extension's 200-character title limit.

    Needs a board with forums: run with --seed and seed-forum's
    bin/seed-standard-fixtures.php. The limit is set to 200 for every shot.
    The error shot posts a description longer than 200 characters; the
    field's maxlength is removed first, as a pasted or scripted value would
    bypass it. Both posting shots hide the message editor below the fields.
    """
    forum, topic = busiest_forum_and_topic(board)
    set_config(board, {"topicdescription_max_chars": "200"})

    # Give the fixture topics descriptions, so the topic list and topic view show them
    summaries = {
        "Welcome to the community": "Start here: what this board is for and how to find your way around",
        "Introduce yourself": "Say hello and tell us a little about what you work on",
        "A useful reference": "Links and notes worth keeping close at hand",
        "Weekend project": "What everyone built this weekend, with photos",
        "Community guidelines": "The few rules that keep discussions friendly",
        "Reading list": "Books and articles members recommend",
        "Share your workspace": "Desks, tools and setups from around the community",
        "Project progress": "Weekly updates on the shared project",
        "Frequently asked questions": "Answers to the questions new members ask most",
        "Archived discussion": "An older thread kept for reference",
        "Staff planning": "Notes for the staff team",
        "Next community meetup": "Date, place and who is coming",
    }
    for title, summary in summaries.items():
        board.sql("UPDATE phpbb_topics SET topic_desc = ? WHERE topic_title = ?", (summary, title))
    board.purge_cache()
    shoot.shot("topicdescription-topic-list", f"viewforum.php?f={forum}",
               selector=".forumbg:not(.announcement) ul.topiclist.topics")

    def wrap_title(p) -> None:
        p.evaluate("""() => {
            const title = document.querySelector('h2.topic-title');
            const description = title.nextElementSibling;
            const box = document.createElement('div');
            box.id = 'shot-title';
            box.style.display = 'inline-block';
            box.style.paddingRight = '16px';
            title.before(box);
            box.append(title, description);
        }""")
    shoot.shot("topicdescription-topic", f"viewtopic.php?t={topic}", selector="#shot-title", prepare=wrap_title)

    # A description with an ampersand and a web address: shown once escaped, with the address linked
    board.sql("UPDATE phpbb_topics SET topic_desc = ? WHERE topic_id = ?",
              ("Questions &amp; answers for new members, with more help at www.phpbb.com", topic))
    board.purge_cache()
    shoot.shot("topicdescription-link-topic", f"viewtopic.php?t={topic}", selector="#shot-title",
               prepare=wrap_title)
    shoot.shot("topicdescription-link-list", f"viewforum.php?f={forum}",
               selector=".forumbg:not(.announcement) ul.topiclist.topics")
    description = "A short summary of what this topic is about, shown under its title in topic lists"
    editor_hidden = "#postingbox fieldset.fields1 > *:not(dl):not(.error) { display: none; }"

    def show_field_start(p) -> None:
        p.add_style_tag(content=editor_hidden)
        p.locator("#topic_desc").evaluate("e => { e.blur(); e.setSelectionRange(0, 0); e.scrollLeft = 0; }")

    def type_description(p) -> None:
        p.fill("#subject", "Welcome to the new board")
        p.fill("#topic_desc", description)
        p.wait_for_function("document.getElementById('topic_desc_chars_counter').textContent.includes('"
                            + str(len(description)) + " / 200')")
        show_field_start(p)
    shoot.shot("topicdescription-counter", f"posting.php?mode=post&f={forum}&sid={{sid}}", admin=True,
               selector="#postingbox fieldset.fields1", prepare=type_description)

    shoot.shot("topicdescription-acp-setting", "adm/index.php?i=acp_board&mode=post&sid={sid}", admin=True,
               selector="fieldset:has(#topicdescription_max_chars)")

    def post_too_long(p) -> None:
        p.fill("#subject", "Welcome to the new board")
        p.evaluate("document.getElementById('topic_desc').removeAttribute('maxlength')")
        p.fill("#topic_desc", (description + ". ") * 3)
        p.fill("#message", "Say hello and tell us a little about yourself.")
        p.wait_for_timeout(2500)  # phpBB refuses forms submitted too soon after loading
        p.click("input[name=post]")
        p.wait_for_selector("#postingbox p.error")
        show_field_start(p)
    shoot.shot("topicdescription-too-long", f"posting.php?mode=post&f={forum}&sid={{sid}}", admin=True,
               selector="#postingbox fieldset.fields1", prepare=post_too_long)

    # With Custom Topic Title Length (--with a vinny/customtitlelength checkout), set to a 200-character
    # title limit: the title counter follows that limit, and gives way to that extension's own counter.
    if board.sql("SELECT 1 FROM phpbb_config WHERE config_name = 'customtitlelength_max_chars'"):
        long_title = "Welcome to the new board: a longer title than phpBB's usual 120-character limit allows, " \
                     "now that Custom Topic Title Length is installed"

        def type_long_title(p) -> None:
            p.fill("#subject", long_title)
            p.dispatch_event("#subject", "input")
            show_field_start(p)
            p.locator("#subject").evaluate("e => { e.blur(); e.setSelectionRange(0, 0); e.scrollLeft = 0; }")
        for counter, name in (("0", "topicdescription-custom-title-length"),
                              ("1", "topicdescription-custom-title-length-counter")):
            set_config(board, {"customtitlelength_max_chars": "200", "customtitlelength_show_counter": counter})
            board.purge_cache()
            shoot.shot(name, f"posting.php?mode=post&f={forum}&sid={{sid}}", admin=True,
                       selector="#postingbox fieldset.fields1", prepare=type_long_title)

    if not board.sql("SELECT 1 FROM phpbb_config WHERE config_name = 'topicdescription_required'"):
        return
    set_config(board, {"topicdescription_required": "1"})

    def post_without_description(p) -> None:
        p.fill("#subject", "Welcome to the new board")
        p.fill("#message", "Say hello and tell us a little about yourself.")
        p.wait_for_timeout(2500)  # phpBB refuses forms submitted too soon after loading
        p.click("input[name=post]")
        p.wait_for_selector("#postingbox p.error")
        show_field_start(p)
    shoot.shot("topicdescription-required", f"posting.php?mode=post&f={forum}&sid={{sid}}", admin=True,
               selector="#postingbox fieldset.fields1", prepare=post_without_description)


# Settings some extensions check in ext.php before they can be enabled, keyed like SHOTS and applied
# to the freshly reset board just before the enable.
BEFORE_ENABLE = {
    "phpbbmodders/registrationapplications":
        lambda board: set_config(board, {"require_activation": "2", "email_enable": "1"}),
}

SHOTS = {
    "phpbbmodders/annualstar": shots_annualstar,
    "phpbbmodders/translationhelper": shots_translationhelper,
    "phpbbmodders/prunenotifications": shots_prunenotifications,
    "phpbbmodders/seenotes": shots_seenotes,
    "phpbbmodders/adduser": shots_adduser,
    "phpbbmodders/ageverification": shots_ageverification,
    "phpbbmodders/authorcolumn": shots_authorcolumn,
    "phpbbmodders/autodbbackup": shots_autodbbackup,
    "phpbbmodders/contactadmin": shots_contactadmin,
    "phpbbmodders/elonw": shots_elonw,
    "phpbbmodders/genders": shots_genders,
    "phpbbmodders/copylinks": shots_copylinks,
    "phpbbmodders/documentation": shots_documentation,
    "phpbbmodders/feedlinks": shots_feedlinks,
    "phpbbmodders/knowledgebase": shots_knowledgebase,
    "phpbbmodders/newspage": shots_newspage,
    "phpbbmodders/posteripinviewtopic": shots_posteripinviewtopic,
    "phpbbmodders/printallposts": shots_printallposts,
    "phpbbmodders/lastpostmobile": shots_lastpostmobile,
    "phpbbmodders/addbottop": shots_addbottop,
    "phpbbmodders/quickmodtop": shots_quickmodtop,
    "phpbbmodders/viewcountexempt": shots_viewcountexempt,
    "phpbbmodders/restorejumpbox": shots_restorejumpbox,
    "phpbbmodders/sfscompanion": shots_sfscompanion,
    "phpbbmodders/stopforumspam": shots_stopforumspam,
    "phpbbmodders/banhammer": shots_banhammer,
    "phpbbmodders/groupwarn": shots_groupwarn,
    "phpbbmodders/titaniatopictransfer": shots_titaniatopictransfer,
    "phpbbmodders/topicclaim": shots_topicclaim,
    "phpbbmodders/wiki": shots_wiki,
    "rmcgirr83/nationalflags": shots_nationalflags,
    "phpbbmodders/nationalflags": shots_nationalflags,
    "phpbbmodders/useridviewtopic": shots_useridviewtopic,
    "phpbbmodders/menu": shots_menu,
    "phpbbmodders/registrationapplications": shots_registrationapplications,
    "rmcgirr83/topicdescription": shots_topicdescription,
    "phpbbmodders/topicdescription": shots_topicdescription,
    "ProMinoDeux": shots_prominodeux,
}


def ensure_chromium(playwright) -> Browser:
    """Launch Chromium, installing Playwright's copy first if it is missing."""
    try:
        return playwright.chromium.launch()
    except PlaywrightError:
        print("Installing Playwright's Chromium ...", file=sys.stderr)
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True)
        return playwright.chromium.launch()


def main() -> int:
    ap = argparse.ArgumentParser(description="Take documentation screenshots of a phpbbmodders extension or style "
                                             "on a local test board.",
                                 epilog="Projects with screenshots: " + ", ".join(sorted(SHOTS))
                                        + ". Exit status: 0 all saved, 1 a screenshot failed, 2 bad arguments.")
    ap.add_argument("repo", metavar="REPO[@REF]",
                    help="extension or style git checkout, optionally with a git ref to install "
                         "(default ref: HEAD); a style is recognised by its style.cfg")
    ap.add_argument("-o", "--out", required=True, metavar="DIR",
                    help="directory to save the PNG files in, for example the project's docs/images")
    ap.add_argument("-s", "--seed", metavar="SCRIPT",
                    help="PHP script that fills the board with forums, topics and users after the install, "
                         "run as 'php SCRIPT BOARD_ROOT'; for example seed-forum's bin/seed-standard-fixtures.php")
    ap.add_argument("--build", metavar="DIR",
                    help="phpbbdocs-hugo build to serve (phpbbmodders/documentation only)")
    ap.add_argument("-w", "--with", dest="needed", action="append", default=[], metavar="PATH[@REF]",
                    help="git checkout of an extension the extension requires (default ref: HEAD); "
                         "installed and enabled first; repeat for several, in the order they must be enabled "
                         "(extensions only)")
    ap.add_argument("-b", "--board-dir",
                    help="board directory created by setup-board.sh (default: $PHPBB_TEST_BOARD)")
    ap.add_argument("-S", "--seed-board", metavar="BOARD_ROOT",
                    help="installed seed-forum board to use instead of --board-dir, with the extension already "
                         "enabled on it, for example a phpBB 4.0 or pull-request board kept by db-matrix.sh -k; "
                         "it is not reset (extensions only; --seed and --with don't apply)")
    ap.add_argument("--seed-forum", metavar="DIR", default=str(Path(__file__).resolve().parents[2] / "seed-forum"),
                    help="seed-forum checkout used with --seed-board (default: seed-forum next to this repository)")
    ap.add_argument("-p", "--port", type=int, default=8083,
                    help="port for the temporary web server (default: 8083); with --seed-board, the board's "
                         "own server_port")
    args = ap.parse_args()

    try:
        repo, ref = parse_spec(args.repo)
        needed = [parse_spec(spec) for spec in args.needed]
    except ValueError as e:
        ap.error(str(e))
    if args.seed and not Path(args.seed).is_file():
        ap.error(f"--seed {args.seed} is not a file")
    if args.build and not (Path(args.build) / "index.html").is_file():
        ap.error(f"--build {args.build} is not a built site (no index.html)")
    style = is_style(repo, ref)
    if style and needed:
        ap.error("--with is for extensions; a style needs no other extensions")
    if args.seed_board:
        if style:
            ap.error("--seed-board is for extensions; shoot a style on a setup-board.sh board")
        if args.seed or needed:
            ap.error("--seed and --with can't be combined with --seed-board; seed the board and enable "
                     "required extensions with seed-forum")
    name = style_cfg(repo, ref)["name"] if style else ext_name(repo, ref)
    if name not in SHOTS:
        ap.error(f"no screenshots defined for {name}; add them to SHOTS in {Path(__file__).name}")
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.seed_board:
        return shoot_seed_board(args, name, repo, out_dir)
    board = Board(args.board_dir, args.port)
    if style:
        ext, target = board.install_style(repo, ref)
        out = "Successfully installed"
    else:
        for package in required_packages(repo, ref):
            if package not in {ext_name(r, dep_ref) for r, dep_ref in needed}:
                print(f"  [note] {repo.name} requires {package}; if it is a phpBB extension, add --with PATH")
        ext, target, out = board.install_ext(repo, ref, needed, before_enable=BEFORE_ENABLE.get(name))
    print(f"== {ext} ({repo.name} @ {ref}) -> {out_dir}")
    try:
        if "Successfully" not in out:
            print(f"  [FAIL] enable: {out.strip()[-200:]}")
            return 1
        if args.seed:
            seeded = subprocess.run(["php", "-d", "opcache.enable_cli=0", str(Path(args.seed).resolve()),
                                     str(board.root)], capture_output=True, text=True)
            if seeded.returncode != 0:
                print(f"  [FAIL] seed: {(seeded.stderr or seeded.stdout).strip()[-300:]}")
                return 1
            print(f"  [ok] seeded: {seeded.stdout.strip().splitlines()[-1][:200] if seeded.stdout.strip() else 'done'}")
        board.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = 'sitename'", (BOARD_NAME,))
        board.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = 'site_desc'", (BOARD_DESCRIPTION,))
        board.purge_cache()
        return take_shots(board, ext, args, out_dir)
    finally:
        if style:
            board.remove_style(target)
        else:
            board.remove_ext(target)


def shoot_seed_board(args: argparse.Namespace, ext: str, repo: Path, out_dir: Path) -> int:
    """Take an extension's screenshots on an installed seed-forum board, where it is already enabled.

    Nothing is installed or reset: only the board's name and description are
    changed for the screenshots, then put back.
    """
    board = SeedBoard(args.seed_board, args.port, args.seed_forum)
    print(f"== {ext} ({repo.name}, as mounted on the board) on phpBB {board.version} -> {out_dir}")
    active = board.sql("SELECT ext_active FROM phpbb_ext WHERE ext_name = ?", (ext,))
    if not active or str(active[0][0]) != "1":
        print(f"  [FAIL] {ext} is not enabled on {board.root}; enable it with seed-forum")
        return 1
    names = dict(board.sql("SELECT config_name, config_value FROM phpbb_config "
                           "WHERE config_name IN ('sitename', 'site_desc')"))
    try:
        board.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = 'sitename'", (BOARD_NAME,))
        board.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = 'site_desc'", (BOARD_DESCRIPTION,))
        board.purge_cache()
        return take_shots(board, ext, args, out_dir)
    finally:
        for config_name, value in names.items():
            board.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, config_name))
        board.purge_cache()


def take_shots(board: Board, ext: str, args: argparse.Namespace, out_dir: Path) -> int:
    """Serve the board and run the project's SHOTS function; return the exit status."""
    with board.serve(), sync_playwright() as playwright:
        browser = ensure_chromium(playwright)
        shooter = Shooter(board, browser, out_dir)
        try:
            SHOTS[ext](board, shooter, args)
        finally:
            browser.close()
            for path in shooter.cleanup:
                if Path(path).is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    Path(path).unlink(missing_ok=True)
    errors = board.php_errors()
    if errors:
        print(f"  [FAIL] PHP errors logged: {errors[0][:200]}")
    print(f"== {len(shooter.saved)} saved, {len(shooter.failed)} failed")
    return 1 if shooter.failed or errors else 0

if __name__ == "__main__":
    sys.exit(main())

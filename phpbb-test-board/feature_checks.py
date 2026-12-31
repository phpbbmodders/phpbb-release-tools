#!/usr/bin/env python3
"""
Exercise the main feature of phpbbmodders extensions on a local test board.

For each extension checkout given, installs it into a clean copy of the board
(created by setup-board.sh), after the --with extensions it requires, serves the board, runs that extension's feature
check over HTTP, and restores the board. Checks exist for the extensions in
CHECKS below, keyed by composer name; add one there for a new extension.
With --seed-board the same checks run against an installed seed-forum board
instead, on whichever database it uses, followed by a disable/purge/enable
round trip of each extension through phpBB's CLI.
Test users get random throwaway passwords that are never printed.

Exit status: 0 if every check passed, 1 if any failed, 2 for bad arguments.
"""
import argparse
import gzip
import hashlib
import html
import io
import json
import re
import secrets
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _venv import ensure_venv  # noqa: E402

ensure_venv()

import requests  # noqa: E402

from _board import Board, SeedBoard, ext_name, parse_spec, required_packages  # noqa: E402

results: list = []


def ok(cond: object, label: str) -> None:
    """Record and print one check result."""
    results.append((bool(cond), label))
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")


def form_fields(html: str, form_id: str = "") -> tuple:
    """Return (action, hidden fields) of a form, by id or the first POST form."""
    pattern = r'(?s)<form[^>]*id="%s"[^>]*>.*?</form>' % form_id if form_id else \
        r'(?s)<form[^>]*method="post"[^>]*>.*?</form>'
    m = re.search(pattern, html)
    block = m.group(0) if m else html
    action = re.search(r'<form[^>]*action="([^"]*)"', block)
    fields = dict(re.findall(r'<input[^>]*type="hidden"[^>]*name="([^"]+)"[^>]*value="([^"]*)"', block))
    return (action.group(1).replace("&amp;", "&") if action else ""), fields


def post_back(session: requests.Session, base_url: str, page_url: str, action: str, data: dict) -> str:
    """Submit a form the way a browser would (action="" posts to the same page)."""
    time.sleep(1.1)  # phpBB's minimum time before a form may be submitted
    url = f"{base_url}/" + action.lstrip("./") if action else page_url
    return session.post(url, data=data).text


# -- checks, one per extension ---------------------------------------------

def check_annualstar(b: Board) -> None:
    """phpbbmodders/annualstar: the single star with the number of years, the ACP settings page (a forged
    form is refused), one star per year with no limit and with a limit ("+N"), and no star for a member
    registered less than a year ago, in a post and on the profile.

    Restores the settings and the poster's registration date afterwards.
    """
    modules = dict(b.sql("SELECT module_mode, module_id FROM phpbb_modules "
                         "WHERE module_basename LIKE '%annualstar%' AND module_mode <> ''"))
    ok("settings" in modules, "ACP settings module is installed")
    if "settings" not in modules:
        return

    def config(name: str) -> str:
        rows = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = ?", (name,))
        return str(rows[0][0]) if rows else ""

    poster, topic = b.sql("SELECT poster_id, topic_id FROM phpbb_posts WHERE post_id = 1")[0]
    regdate = b.sql("SELECT user_regdate FROM phpbb_users WHERE user_id = ?", (poster,))[0][0]
    start = {name: config(name) for name in ("annualstar_display_mode", "annualstar_max_stars")}
    admin = requests.Session()
    sid = b.login(admin, acp=True)
    settings_url = f"{b.base}/adm/index.php?i={modules['settings']}&sid={sid}"
    topic_url = f"{b.base}/viewtopic.php?t={topic}"
    profile_url = f"{b.base}/memberlist.php?mode=viewprofile&u={poster}"

    def stars(page: str) -> int:
        return page.count('class="fa fa-star annualstar-icon"')

    def save(fields: dict, mode: str, limit: str) -> str:
        return post_back(admin, f"{b.base}/adm", settings_url, "", {
            **fields, "annualstar_display_mode": mode, "annualstar_max_stars": limit, "submit": "Submit"})

    try:
        # 23 years and a few days ago, so the poster is in the 20-year colour tier
        b.sql("UPDATE phpbb_users SET user_regdate = ? WHERE user_id = ?",
              (int(time.time()) - 23 * 31536000 - 5 * 86400, poster))
        b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name IN "
              "('annualstar_display_mode', 'annualstar_max_stars')")
        b.purge_cache()

        page = admin.get(topic_url, timeout=20).text
        ok('annualstar-number" aria-hidden="true">23<' in page and "annualstar-tier-20" in page,
           "a post shows one star with 23 in it, in the 20-year colour")
        ok('<span class="sr-only">23 years of membership</span>' in page,
           "screen readers get \"23 years of membership\"")
        page = admin.get(profile_url, timeout=20).text
        ok("Years of membership" in page and 'annualstar-number" aria-hidden="true">23<' in page,
           "the profile shows the star")

        page = admin.get(settings_url, timeout=20).text
        ok('name="annualstar_max_stars"' in page, "ACP settings page loads")
        save({}, "1", "0")
        ok(config("annualstar_display_mode") == "0", "a settings form without its token is refused")

        _, fields = form_fields(page, "acp_annualstar")
        body = save(fields, "1", "0")
        ok("Annual Star settings saved." in body and config("annualstar_display_mode") == "1",
           "ACP saves one star per year")
        page = admin.get(topic_url, timeout=20).text
        ok(stars(page) == 23 and "annualstar-more" not in page, "with no limit, a post shows 23 stars")
        ok(stars(admin.get(profile_url, timeout=20).text) == 23, "with no limit, the profile shows 23 stars")

        _, fields = form_fields(admin.get(settings_url, timeout=20).text, "acp_annualstar")
        save(fields, "1", "10")
        page = admin.get(topic_url, timeout=20).text
        ok(config("annualstar_max_stars") == "10" and stars(page) == 10
           and '<span class="annualstar-more">+13</span>' in page,
           "with a limit of 10, a post shows 10 stars and +13")

        _, fields = form_fields(admin.get(settings_url, timeout=20).text, "acp_annualstar")
        save(fields, "1", "-5")
        ok(config("annualstar_max_stars") == "0", "a negative limit is saved as no limit")

        b.sql("UPDATE phpbb_users SET user_regdate = ? WHERE user_id = ?", (int(time.time()) - 300 * 86400, poster))
        page = admin.get(topic_url, timeout=20).text
        ok("annualstar" not in page.split("annualstar.css")[-1], "no star for a member of under a year")
    finally:
        b.sql("UPDATE phpbb_users SET user_regdate = ? WHERE user_id = ?", (regdate, poster))
        for name, value in start.items():
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, name))
        b.purge_cache()


def check_useridviewtopic(b: Board) -> None:
    body = requests.get(f"{b.base}/viewtopic.php?t=1").text
    ok(re.search(r"User ID:\s*</strong>\s*2\b", body), "on by default: poster's user ID shown under their rank")
    b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'load_userid_viewtopic'")
    b.purge_cache()
    ok("User ID" not in requests.get(f"{b.base}/viewtopic.php?t=1").text, "setting off: no user ID shown")


def check_banlist(b: Board) -> None:
    b.add_user("bannedprobe", secrets.token_urlsafe(12))
    b.php("user_ban('user', 'bannedprobe', 0, 0, 0, 'probe reason', 'probe reason');")
    admin = requests.Session()
    b.login(admin)
    body = admin.get(f"{b.base}/app.php/banlist").text
    ok("bannedprobe" in body, "banned user appears on the ban list")
    ok("probe reason" in body, "ban reason shown")
    ok(requests.get(f"{b.base}/app.php/banlist").status_code == 403, "guest without permission gets 403")


def check_bannerrotator(b: Board) -> None:
    img_dir = b.root / "images/bannerrotator"
    img_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy(b.root / "images/smilies/icon_e_smile.gif", img_dir / "probe.gif")
        b.sql("INSERT INTO phpbb_bannerrotator_banners (banner_title, image, url, weight, target_blank, "
              "rel_nofollow, active, date_start, date_end) VALUES ('Probe banner', 'probe.gif', "
              "'https://example.com/', 1, 1, 0, 1, 0, 0)")
        for key in ("phpbbmodders_bannerrotator_enabled", "phpbbmodders_bannerrotator_show_index"):
            b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = ?", (key,))
        b.purge_cache()
        body = requests.get(f"{b.base}/index.php").text
        m = re.search(r'<img src="([^"]*bannerrotator/probe\.gif)" alt="Probe banner"', body)
        ok(m, "active banner shown on the board index")
        ok('href="https://example.com/"' in body, "banner links to its target URL")
        if m:
            ok(requests.get(f"{b.base}/{m.group(1).lstrip('./')}").status_code == 200, "banner image URL loads")
        b.sql("UPDATE phpbb_bannerrotator_banners SET date_end = 1000")
        b.purge_cache()
        ok("probe.gif" not in requests.get(f"{b.base}/index.php").text, "expired banner not shown")
    finally:
        shutil.rmtree(img_dir, ignore_errors=True)


def check_groupwarn(b: Board) -> None:
    """phpbbmodders/groupwarn: warnings are refused, and the warn button and profile link hidden, until all
    of a user's groups are ticked; founders can always warn; pending group memberships don't count."""
    mod_pw = secrets.token_urlsafe(12)
    mod_id = b.add_user("gwmod", mod_pw)
    target_id = b.add_user("gwtarget", secrets.token_urlsafe(12))
    b.php(f"group_user_add(4, [{mod_id}]);")  # Global moderators
    # Give the target a post, so the warn button on posts can be checked.
    post_id, topic_id = b.sql("SELECT post_id, topic_id FROM phpbb_posts "
                               "WHERE post_id = (SELECT MIN(post_id) FROM phpbb_posts)")[0]
    b.sql("UPDATE phpbb_posts SET poster_id = ? WHERE post_id = ?", (target_id, post_id))
    b.purge_cache()
    s = requests.Session()
    b.login(s, "gwmod", mod_pw)
    admin = requests.Session()
    b.login(admin)
    url = f"{b.base}/mcp.php?i=warn&mode=warn_user&u={target_id}"

    def submit_warning() -> str:
        action, fields = form_fields(s.get(url).text, "mcp")
        return post_back(s, b.base, url, action,
                         {**fields, "warning": "probe warning", "action[add_warning]": "Submit"})

    def warnings() -> int:
        # int(): MySQL, MariaDB and PostgreSQL boards return numbers as strings here.
        return int(b.sql("SELECT user_warnings FROM phpbb_users WHERE user_id = ?", (target_id,))[0][0])

    def warn_button(session: requests.Session) -> bool:
        return f"mode=warn_post&amp;p={post_id}" in session.get(f"{b.base}/viewtopic.php?t={topic_id}").text

    def profile_link(session: requests.Session) -> bool:
        page = session.get(f"{b.base}/memberlist.php?mode=viewprofile&u={target_id}").text
        return f"mode=warn_user&amp;u={target_id}" in page

    def set_warn(group_ids: list, value: int) -> None:
        b.sql(f"UPDATE phpbb_groups SET group_warn = ? WHERE group_id IN ({','.join('?' * len(group_ids))})",
              (value, *group_ids))
        b.purge_cache()

    ok(not warn_button(s) and not profile_link(s),
       "warn button on posts and warn link on the profile hidden while the user's groups aren't ticked")
    body = submit_warning()
    ok("You cannot warn this user" in body and warnings() == 0,
       "moderator can't warn a user whose groups aren't ticked (default)")
    ok(warn_button(admin), "the founder still gets the warn button")

    groups = [r[0] for r in b.sql("SELECT group_id FROM phpbb_user_group WHERE user_id = ?", (target_id,))]
    set_warn(groups, 1)
    ok(warn_button(s) and profile_link(s), "warn button and profile link shown once all the user's groups are ticked")
    body = submit_warning()
    ok("You cannot warn this user" not in body and warnings() == 1,
       "moderator can warn once all the user's groups are ticked")

    # A pending membership of an unticked group doesn't count; a full one does.
    b.php("group_create($gid, GROUP_OPEN, 'GW pending', '', []);")
    gid = b.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'GW pending'")[0][0]
    b.php(f"group_user_add({gid}, [{target_id}], false, false, false, 0, 1);")
    b.purge_cache()
    ok(warn_button(s), "a pending membership of an unticked group doesn't block warnings")
    b.sql("UPDATE phpbb_user_group SET user_pending = 0 WHERE group_id = ? AND user_id = ?", (gid, target_id))
    b.purge_cache()
    ok(not warn_button(s), "a full membership of an unticked group blocks warnings")


def check_feedlinks(b: Board) -> None:
    """phpbbmodders/feedlinks: per-forum Atom/RSS links on the board index and the forum page, a valid RSS
    feed, and no links for forums set to none."""
    b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name IN ('feed_enable', 'feed_forum')")
    forums = [int(r[0]) for r in b.sql("SELECT forum_id FROM phpbb_forums WHERE forum_type = 1 ORDER BY left_id")]
    shown, hidden = forums[0], forums[1] if len(forums) > 1 else None
    b.sql("UPDATE phpbb_forums SET forum_feedlinks = 3 WHERE forum_id = ?", (shown,))
    if hidden is not None:
        b.sql("UPDATE phpbb_forums SET forum_feedlinks = 0 WHERE forum_id = ?", (hidden,))
    b.purge_cache()
    guest = requests.Session()

    def links_to(page: str, path: str) -> bool:
        """Whether page links to path (guests get ?sid=... appended to links)."""
        return re.search(re.escape(path) + r'["?&]', page) is not None

    index = guest.get(f"{b.base}/index.php").text
    rss_path = b.route(f"rss/forum/{shown}")
    template = b.root / "styles/prosilver/template/forumlist_body.html"
    via = ("through the forumlist_body_forum_desc_after event"
           if "forumlist_body_forum_desc_after" in template.read_text(encoding="utf-8") else "appended to the description")
    ok(links_to(index, rss_path) and links_to(index, f"feed/forum/{shown}") and "feedlinks-list" in index,
       f"board index shows Atom and RSS links for a forum set to both ({via})")
    if hidden is not None:
        ok(not links_to(index, b.route(f"rss/forum/{hidden}")), "no links for a forum set to none")
    ok(links_to(guest.get(f"{b.base}/viewforum.php?f={shown}").text, rss_path), "the forum page shows its RSS link")
    feed = guest.get(f"{b.base}/{rss_path}")
    ok(feed.status_code == 200 and "<rss" in feed.text and "<channel>" in feed.text,
       "the forum's RSS feed is served as RSS 2.0")
    b.sql("UPDATE phpbb_forums SET forum_feedlinks = 0 WHERE forum_id = ?", (shown,))
    b.purge_cache()
    ok(not links_to(guest.get(f"{b.base}/index.php").text, rss_path), "links go away when the forum is set to none")


def check_restorejumpbox(b: Board) -> None:
    """phpbbmodders/restorejumpbox: on a phpBB 4.0 build with the public jumpbox removed (phpbb/phpbb#6927,
    seed-forum board.phpbb_pull_request), the "Jump to" selector is back on forum and topic pages, nested and
    filtered by permissions, and the ACP setting hides it while keeping its links. On a phpBB that still has
    its own jumpbox, the extension stays out of the way."""
    def forum_id(name: str) -> int:
        return int(b.sql("SELECT forum_id FROM phpbb_forums WHERE forum_name = ?", (name,))[0][0])

    def jumpbox(page: str) -> str:
        """The extension's selector markup, or "" when the page has none."""
        m = re.search(r'(?s)<div class="action-bar actions-jump"[^>]*>.*?id="restorejumpbox-links".*?</ul>', page)
        return m.group(0) if m else ""

    discussion, staff = forum_id("General Discussion"), forum_id("Staff Room")
    topic_id = int(b.sql("SELECT MIN(topic_id) FROM phpbb_topics WHERE forum_id = ?", (discussion,))[0][0])
    guest = requests.Session()
    forum_page = guest.get(f"{b.base}/viewforum.php?f={discussion}").text
    if b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'load_jumpbox'"):
        ok(not jumpbox(forum_page) and 'id="jumpbox"' in forum_page,
           "on a phpBB that still has its own jumpbox, only core's selector is shown")
        return

    box = jumpbox(forum_page)
    ok(box, "guests get the selector on a forum page")
    ok(f"f={discussion}" in box and re.search(r'class="jumpbox-sub-link"[^>]*>(?:(?!</a>).)*Member Projects', box, re.S),
       "it lists forums in order, with a subforum marked as nested")
    ok(f"f={staff}" not in box, "a forum guests can't see is left out")
    ok(re.search(r"restorejumpbox/[^\"]*jumpbox\.js", forum_page), "its keyboard script is loaded")
    ok(jumpbox(guest.get(f"{b.base}/viewtopic.php?t={topic_id}").text), "the topic page has the selector")
    ok(not jumpbox(guest.get(f"{b.base}/viewtopic.php?t={topic_id}&view=print").text),
       "the printable topic view does not")
    ok(not jumpbox(guest.get(f"{b.base}/index.php").text), "the board index does not")

    admin = requests.Session()
    sid = b.login(admin, acp=True)
    ok(f"f={staff}" in jumpbox(admin.get(f"{b.base}/viewforum.php?f={discussion}").text),
       "an administrator's selector includes the staff-only forum")
    settings = admin.get(f"{b.base}/adm/index.php?i=acp_board&mode=load&sid={sid}").text
    ok('name="config[restorejumpbox_visible]"' in settings, "ACP Load settings has the visibility setting")
    action, fields = form_fields(settings, "acp_board")
    # acp_board only saves the settings a form sends, so the others stay as they are.
    data = {**fields, "config[restorejumpbox_visible]": "0", "submit": "Submit"}
    post_back(admin, f"{b.base}/adm", f"{b.base}/adm/index.php?i=acp_board&mode=load&sid={sid}", action, data)
    saved = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'restorejumpbox_visible'")
    ok(saved and str(saved[0][0]) == "0", "saving the setting as No stores it")
    b.purge_cache()
    hidden_page = guest.get(f"{b.base}/viewforum.php?f={discussion}").text
    box = jumpbox(hidden_page)
    ok(box and re.search(r'<div class="action-bar actions-jump"\s+hidden', box) and f"f={discussion}" in box,
       "set to No, the selector is hidden but its forum links stay in the page")
    ok(not re.search(r"restorejumpbox/[^\"]*jumpbox\.js", hidden_page), "and its script is not loaded")
    b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'restorejumpbox_visible'")
    b.purge_cache()


def check_knowledgebase(b: Board) -> None:
    """phpbbmodders/knowledgebase: the ACP adds a category (a forged form or move link is refused), a member
    submits an article that stays hidden until a moderator approves it (after the review, or directly when
    the ACP setting says so; the pages name the next step), then readers see and find it, also
    with the search's title-only and sort-by-title options. The author edits it from the list of all
    categories, deletes its attachment there, and deleting the category in the ACP leaves nothing behind.

    seed-forum's Knowledge Base fixtures turn on URL rewriting, which PHP's built-in server cannot do on
    phpBB 3.3 (its forms would post to /knowledgebase/... without app.php). The check turns it off for its
    run there and back on afterwards."""
    rewrite = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'enable_mod_rewrite'")
    turned_off = bool(rewrite) and str(rewrite[0][0]) == "1" and b.route("").startswith("app.php")
    if turned_off:
        b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'enable_mod_rewrite'")
        b.purge_cache()
    try:
        knowledgebase_steps(b)
    finally:
        if turned_off:
            b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'enable_mod_rewrite'")
            b.purge_cache()


def knowledgebase_steps(b: Board) -> None:
    """The steps of check_knowledgebase, with URL rewriting off on phpBB 3.3."""
    admin = requests.Session()
    sid = b.login(admin, acp=True)
    manage = f"{b.base}/adm/index.php?i=-phpbbmodders-knowledgebase-acp-manage_module&mode=manage&sid={sid}"
    name = "KB check " + secrets.token_hex(3)

    # The extension's own table names (kb_* in older builds, pmkb_* now), from its config/tables.yml
    def table(key: str) -> str:
        return b.php(f"echo $phpbb_container->getParameter('tables.{key}');", check=True).strip()

    articles, categories = table("articles_table"), table("categories_table")
    options, groups = table("kb_options_table"), table("kb_groups_table")
    fields_table, values_table = table("kb_fields_table"), table("kb_field_values_table")

    def category() -> list:
        return b.sql(f"SELECT category_id FROM {categories} WHERE category_name = ?", (name,))

    page_url = f"{manage}&action=add&parent_id=0"
    action, fields = form_fields(admin.get(page_url, timeout=20).text)
    forged = {k: v for k, v in fields.items() if k not in ("form_token", "creation_time")}
    body = post_back(admin, f"{b.base}/adm", page_url, action, {**forged, "category_name": name, "update": "Submit"})
    ok("The submitted form was invalid" in body and not category(), "the ACP refuses a category form without its token")
    post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "category_name": name, "update": "Submit"})
    rows = category()
    ok(rows, "the ACP adds a category")
    if not rows:
        return
    cat_id = int(rows[0][0])
    body = admin.get(f"{manage}&action=move_up&f={cat_id}", timeout=20).text
    ok("The submitted form was invalid" in body, "a category move link without its hash is refused")

    # Members may view the Knowledge Base and add articles to this category
    author_pw, reader_pw = secrets.token_urlsafe(12), secrets.token_urlsafe(12)
    suffix = secrets.token_hex(2)
    b.add_user("kbauthor" + suffix, author_pw)
    b.add_user("kbreader" + suffix, reader_pw)
    registered = int(b.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'REGISTERED'")[0][0])
    view = int(b.sql("SELECT auth_option_id FROM phpbb_acl_options WHERE auth_option = 'u_kb_view'")[0][0])
    add = int(b.sql(f"SELECT auth_option_id FROM {options} WHERE auth_option = 'kb_u_add'")[0][0])
    b.sql("DELETE FROM phpbb_acl_groups WHERE group_id = ? AND auth_option_id = ?", (registered, view))
    b.sql("INSERT INTO phpbb_acl_groups (group_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
          "VALUES (?, 0, ?, 0, 1)", (registered, view))
    b.sql(f"INSERT INTO {groups} (group_id, category_id, auth_option_id, auth_setting) VALUES (?, ?, ?, 1)",
          (registered, cat_id, add))
    b.sql("UPDATE phpbb_users SET user_permissions = ''")
    b.purge_cache()

    author, reader = requests.Session(), requests.Session()
    b.login(author, "kbauthor" + suffix, author_pw)
    b.login(reader, "kbreader" + suffix, reader_pw)
    title, word = "Check article " + secrets.token_hex(3), "kbcheck" + secrets.token_hex(4)
    page_url = page_url_new = f"{b.base}/{b.route('knowledgebase/posting')}?id={cat_id}"
    # Required custom fields (seed-forum's fixtures have some) get their first enabled value
    required = {f"field_values[{field_id}][]": str(value_id) for field_id, value_id in b.sql(
        f"SELECT f.field_id, MIN(v.value_id) FROM {fields_table} f JOIN {values_table} v "
        "ON v.field_id = f.field_id WHERE f.field_required = 1 AND v.enabled = 1 GROUP BY f.field_id")}
    action, fields = form_fields(author.get(page_url, timeout=20).text, "postform")
    body = post_back(author, b.base, page_url, action, {**fields, **required, "subject": title, "descr": "A check",
                     "message": f"Body with the word {word}. [attachment=7]gone.txt[/attachment]", "submit": "Submit"})
    article = b.sql(f"SELECT article_id, approved FROM {articles} WHERE article_title = ?", (title,))
    ok(article and int(article[0][1]) == 0, "a member submits an article, which waits for approval")
    if not article:
        # Say what the board answered, so a failure can be looked into
        errors = re.findall(r'<(?:p|div|dd)[^>]*class="[^"]*error[^"]*"[^>]*>(.*?)</(?:p|div|dd)>', body, re.S)
        text = " | ".join(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", e)).strip() for e in errors if e.strip())
        print(f"      the board answered: {text or 'no error message; ' + str(len(fields)) + ' form fields found'}")
        return
    art_id = int(article[0][0])
    article_url = f"{b.base}/{b.route('knowledgebase/article')}?k={art_id}"
    approve_url = f"{b.base}/{b.route('knowledgebase/approve')}?id={art_id}"
    ok(title not in reader.get(article_url, timeout=20).text, "other members cannot read it before approval")
    ok("You are not authorised" in reader.get(approve_url, timeout=20).text,
       "other members cannot open its approve page")

    # An article is assigned to a KB team and marked reviewed before it can be approved. Without a team the
    # pages say so; then the Administrators group becomes one on a board that has none
    def state() -> tuple:
        row = b.sql(f"SELECT status, approved FROM {articles} WHERE article_id = ?", (art_id,))[0]
        return int(row[0]), int(row[1])

    def set_teams(ids: list) -> None:
        b.php("$phpbb_container->get('config_text')->set('kb_team_groups', " + json.dumps(json.dumps(ids)) + ");",
              check=True)
        b.purge_cache()

    def moderate(step: dict) -> None:
        action, fields = form_fields(admin.get(approve_url, timeout=20).text)
        post_back(admin, b.base, approve_url, action, {**fields, **step})

    def queue_row(display: str = "") -> str:
        """The article's row of the queue, wherever it is listed ("all" also lists active articles)."""
        text = admin.get(f"{b.base}/{b.route('knowledgebase/queue')}?filter={display}", timeout=20).text
        return next((row for row in re.findall(r"<tr.*?</tr>", text, re.S) if title in row), "")

    def press_in_queue(value: str) -> bool:
        """Press the article's own button for an action in the queue; False when its row has no such button."""
        for form in re.findall(r"<form.*?</form>", queue_row("all"), re.S):
            if re.search(r'<button[^>]*name="action"[^>]*value="%s"' % value, form):
                action, fields = form_fields(form)
                post_back(admin, b.base, approve_url, action, {**fields, "action": value})
                return True
        return False

    approve_button = 'value="approve"'
    teams = b.sql("SELECT config_value FROM phpbb_config_text WHERE config_name = 'kb_team_groups'")
    team_ids = json.loads(teams[0][0]) if teams and teams[0][0] else []
    set_teams([])
    page = admin.get(approve_url, timeout=20).text
    queue = admin.get(f"{b.base}/{b.route('knowledgebase/queue')}", timeout=20).text
    no_team = "because no team has been chosen"
    ok(no_team in page and no_team in queue and approve_button not in page and 'value="assign"' not in page
       and 'value="assign"' not in queue_row(), "without a team the queue and the approve page say so")
    ok("permanently deletes this article" in page, "the approve page warns that Disapprove deletes the article")
    waiting = state()
    moderate({"action": "approve", "skip_message": "1"})
    ok(state() == waiting and waiting[1] == 0, "a new article cannot be approved before its review")

    if not team_ids:
        team_ids = [int(b.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'ADMINISTRATORS'")[0][0])]
    set_teams(team_ids)
    page = admin.get(approve_url, timeout=20).text
    ok("Assign this article to a team" in page and "Assign this article to a team" in queue_row()
       and no_team not in page, "a new article says to assign it first")
    moderate({"action": "assign", "team_id": str(team_ids[0])})
    page = admin.get(approve_url, timeout=20).text
    ok("Mark this article reviewed" in page and "Mark this article reviewed" in queue_row()
       and approve_button not in page, "an assigned article says to mark it reviewed next")
    row = queue_row()
    ok('value="review"' in row and ">Disapprove</a>" in row and '<select name="action"' not in row,
       "the queue offers Mark reviewed and Disapprove as buttons, not a menu with one choice")

    # The ACP setting: without the review step, the same article can be approved as it is
    settings_url = f"{b.base}/adm/index.php?i=-phpbbmodders-knowledgebase-acp-config_module&mode=settings&sid={sid}"

    def save_review_setting(on: bool) -> str:
        """Submit the ACP configuration page as it stands, with only the review checkbox changed."""
        text = admin.get(settings_url, timeout=20).text
        form = re.search(r"(?s)<form[^>]*method=\"post\"[^>]*>.*?</form>", text).group(0)
        action = html.unescape(re.search(r'<form[^>]*action="([^"]*)"', form).group(1))
        data = []
        for tag in re.findall(r"<input[^>]*>", form):
            field = re.search(r'\bname="([^"]+)"', tag)
            kind = re.search(r'\btype="([^"]+)"', tag)
            value = re.search(r'\bvalue="([^"]*)"', tag)
            if field and field[1] != "require_review" and (kind[1] if kind else "text") not in ("submit", "reset") \
                    and not (kind and kind[1] in ("checkbox", "radio") and "checked" not in tag):
                data.append((html.unescape(field[1]), html.unescape(value[1]) if value else ""))
        for field, inner in re.findall(r'(?s)<select[^>]*\bname="([^"]+)"[^>]*>(.*?)</select>', form):
            chosen = re.search(r'<option[^>]*value="([^"]*)"[^>]*selected', inner) or re.search(r'value="([^"]*)"', inner)
            data.append((field, html.unescape(chosen[1]) if chosen else ""))
        for field, inner in re.findall(r'(?s)<textarea[^>]*\bname="([^"]+)"[^>]*>(.*?)</textarea>', form):
            data.append((field, html.unescape(inner)))
        if on:
            data.append(("require_review", "1"))
        time.sleep(1.1)
        url = f"{b.base}/adm/" + action.lstrip("./") if action else settings_url
        admin.post(url, data=[*data, ("submit", "Submit")], timeout=20)
        b.purge_cache()
        return str(b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'kb_require_review'")[0][0])

    acp = f"{b.base}/adm/index.php?i=-phpbbmodders-knowledgebase-acp"
    page = admin.get(f"{acp}-logs_module&mode=logs&start=99999999999999999999&sid={sid}", timeout=60)
    ok(page.status_code == 200 and 'name="mark[]"' in page.text, "a page number past the end of the log shows its last page")
    page = admin.get(f"{acp}-search_module&mode=index&action=unknown&sid={sid}", timeout=20).text
    ok("No action specified" in page and "General Error" not in page, "an unknown search index action gives a normal message")
    size_before = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'kb_max_filesize'")[0][0]
    box = re.search(r'<input[^>]*name="require_review"[^>]*>', admin.get(settings_url, timeout=20).text)
    ok(box and "checked" in box[0] and save_review_setting(False) == "0",
       "the ACP setting for the review is on by default and can be switched off")
    kept = b.sql("SELECT config_value FROM phpbb_config_text WHERE config_name = 'kb_team_groups'")[0][0]
    ok(sorted(map(int, json.loads(kept))) == sorted(map(int, team_ids)), "saving the ACP page keeps the teams")
    size = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'kb_max_filesize'")[0][0]
    ok(str(size) == str(size_before) and int(size_before) >= 1024, "saving the ACP page keeps the maximum file size")
    b.sql(f"UPDATE {articles} SET assigned_team_id = 0 WHERE article_id = ?", (art_id,))
    set_teams([])
    page = admin.get(approve_url, timeout=20).text
    ok(approve_button in page and no_team not in page and ">Approve</a>" in queue_row(),
       "with the review off, a new article offers Approve without any team")
    ok("You are not authorised" in reader.get(approve_url, timeout=20).text,
       "other members still cannot open its approve page")
    moderate({"action": "approve", "skip_message": "1"})
    ok(state()[1] == 1, "a moderator approves it directly")

    # Back to a waiting article, for the usual way: assigned, reviewed, approved
    b.sql(f"UPDATE {articles} SET status = ?, approved = 0 WHERE article_id = ?", (waiting[0], art_id))
    set_teams(team_ids)
    ok(save_review_setting(True) == "1", "the ACP setting can be switched on again")
    moderate({"action": "assign", "team_id": str(team_ids[0])})
    ok(press_in_queue("review") and state()[0] == 1, "the queue's Mark reviewed button marks it reviewed")
    moderate({"action": "approve", "skip_message": "1"})
    ok(state()[1] == 1, "a moderator assigns it to a team, marks it reviewed and approves it")
    ok(press_in_queue("deactivate") and state()[0] == 3 and press_in_queue("reactivate") and state()[0] == 2,
       "the queue's Deactivate and Reactivate buttons hide the article and bring it back")
    ok(title in reader.get(article_url, timeout=20).text, "members can read it once approved")

    # A waiting article saved in the same second as a published one: only the published one is the "last article"
    second = "Second article " + secrets.token_hex(3)
    action, fields = form_fields(author.get(page_url_new, timeout=20).text, "postform")
    post_back(author, b.base, page_url_new, action, {**fields, **required, "subject": second, "descr": "A check",
              "message": "Second", "submit": "Submit"})
    parent_name = "KB parent " + secrets.token_hex(3)
    b.php(f"$db->sql_query('INSERT INTO {categories} ' . $db->sql_build_array('INSERT', ['category_name' => '{parent_name}', "
          "'category_details' => '', 'category_parents' => '', 'parent_id' => 0, "
          "'left_id' => 90001, 'right_id' => 90004, 'number_articles' => 0]));",
          check=True)
    parent_id = int(b.sql(f"SELECT category_id FROM {categories} WHERE category_name = ?", (parent_name,))[0][0])
    b.sql(f"UPDATE {articles} SET article_date = (SELECT d FROM (SELECT article_date AS d FROM {articles} "
          f"WHERE article_id = ?) x) WHERE article_title = ?", (art_id, second))
    b.sql(f"UPDATE {articles} SET approved = 1, status = 2 WHERE article_title = ?", (second,))
    b.sql(f"UPDATE {articles} SET approved = 0, status = ? WHERE article_id = ?", (waiting[0], art_id))
    b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'kb_hierarchical_index'")
    b.purge_cache()
    page = reader.get(f"{b.base}/{b.route('knowledgebase')}", timeout=20).text
    ok(second in page and title not in page, "the index does not name a waiting article as the last one")
    b.sql(f"UPDATE {categories} SET parent_id = ? WHERE category_id = ?", (parent_id, cat_id))
    b.purge_cache()
    page = reader.get(f"{b.base}/{b.route('knowledgebase/category')}?id={parent_id}", timeout=20).text
    ok(second in page and title not in page, "nor does the list of subcategories")
    b.sql(f"UPDATE {categories} SET parent_id = 0 WHERE category_id = ?", (cat_id,))
    b.sql(f"DELETE FROM {categories} WHERE category_id = ?", (parent_id,))
    b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'kb_hierarchical_index'")
    b.sql(f"DELETE FROM {articles} WHERE article_title = ?", (second,))
    b.sql(f"UPDATE {articles} SET approved = 1, status = 2 WHERE article_id = ?", (art_id,))
    b.purge_cache()

    # The text places file 7, which is not there; the article needs a file for its text to be checked for files
    attachments = table("kb_attachments_table")
    b.php(f"$db->sql_query('INSERT INTO {attachments} ' . $db->sql_build_array('INSERT', ['article_id' => {art_id}, "
          "'poster_id' => 2, 'is_orphan' => 0, 'physical_filename' => 'kbcheck_other', 'real_filename' => 'other.txt', "
          "'attach_comment' => '', 'extension' => 'txt', 'mimetype' => 'text/plain', 'filesize' => 0, "
          "'filetime' => time()]));", check=True)
    b.purge_cache()
    page = reader.get(article_url, timeout=20)
    ok(page.status_code == 200 and word in page.text and "<strong>gone.txt</strong> is not available" in page.text,
       "an inline attachment that is not there does not break the article")
    b.sql(f"DELETE FROM {attachments} WHERE article_id = ?", (art_id,))
    search = reader.get(f"{b.base}/{b.route('knowledgebase/search')}?keywords={word}&sf=all&cid=0", timeout=20).text
    ok(title in search, "the Knowledge Base search finds it")
    for label, query in (("two words in titles only", f"keywords={title.replace(' ', '+')}&sf=titleonly"),
                         ("titles sorted by title", f"keywords={word}&sf=all&sr=topics&sk=s&sd=a")):
        found = reader.get(f"{b.base}/{b.route('knowledgebase/search')}?{query}&cid=0", timeout=20)
        # Matched words are highlighted one by one, so compare the text without its tags
        ok(found.status_code == 200 and title in re.sub(r"<[^>]+>", "", found.text),
           f"the search also works for {label}")

    # A long BBCode article: the results show its start as text, not as code
    long_word = "kblong" + secrets.token_hex(4)
    b.php("$text = '[b]" + long_word + "[/b] ' . str_repeat('plain words ', 60); $uid = $bitfield = ''; $flags = 0;"
          "generate_text_for_storage($text, $uid, $bitfield, $flags, true, true, true);"
          f"$db->sql_query('UPDATE {articles} SET article_markdown = 0, ' . $db->sql_build_array('UPDATE', "
          "['article_body' => $text, 'bbcode_uid' => $uid]) . "
          f"' WHERE article_id = {art_id}');", check=True)
    found = reader.get(f"{b.base}/{b.route('knowledgebase/search')}?keywords={title.replace(' ', '+')}&sf=titleonly&cid=0",
                       timeout=20).text
    ok(long_word in found and "[b]" not in found and "&lt;r&gt;" not in found and "&lt;B&gt;" not in found,
       "the search results show a long BBCode article as text")

    # The permission form lists each permission once, and one that is not set starts as "No"
    form = admin.get(f"{b.base}/adm/index.php?i=-phpbbmodders-knowledgebase-acp-permissions_module&mode=permissions"
                     f"&action=settings&category_id[]={cat_id}&group_id[]={registered}&sid={sid}", timeout=20).text
    radios = [tag for tag in re.findall(r"<input[^>]*>", form) if f'name="setting[{cat_id}][{registered}][' in tag]
    ids = [re.search(r'\bid="([^"]+)"', tag)[1] for tag in radios]
    ok(ids and len(ids) == len(set(ids)) and any("[kb_m_change_author]" in i for i in ids),
       "the permission form lists each permission once")
    chosen = {re.search(r"\[(kb_\w+)\]", tag)[1]: re.search(r'\bid="[^"]*\]_(\w)"', tag)[1]
              for tag in radios if "checked" in tag}
    ok(chosen.get("kb_u_add") == "y" and chosen.get("kb_m_change_author") == "u",
       "a permission that is not set starts as No, not Never")

    # The list of all categories has edit links of its own, with no category in them
    edit = int(b.sql(f"SELECT auth_option_id FROM {options} WHERE auth_option = 'kb_u_edit'")[0][0])
    b.sql(f"INSERT INTO {groups} (group_id, category_id, auth_option_id, auth_setting) VALUES (?, ?, ?, 1)",
          (registered, cat_id, edit))
    b.purge_cache()
    # The list has pages, and a seeded board has many articles
    per_page = int(b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'kb_articles_per_page'")[0][0]) or 10
    links = []
    for start in range(0, int(b.sql(f"SELECT COUNT(*) FROM {articles}")[0][0]), per_page):
        listing = author.get(f"{b.base}/{b.route('knowledgebase/category')}?id=0&start={start}", timeout=20).text
        links = [html.unescape(link) for link in re.findall(r'href="([^"]*knowledgebase/posting[^"]*)"', listing)]
        links = [link for link in links
                 if re.search(r"[?&]mode=edit(&|$)", link) and re.search(rf"[?&]k={art_id}(&|$)", link)]
        if links:
            break
    ok(links, "the list of all categories links to the edit form of the author's article")
    if not links:
        return
    page_url = f"{b.base}/" + links[0].lstrip("./")
    page = author.get(page_url, timeout=20).text
    ok("This category does not exist" not in page and 'id="postform"' in page,
       "the edit link in the list of all categories opens the edit form")
    if 'id="postform"' not in page:
        return
    # A saved draft of an edit is the author's own: a moderator neither sees it nor saves over it
    drafts, secret = table("kb_draft_edits_table"), "private" + secrets.token_hex(4)
    action, fields = form_fields(page, "postform")
    post_back(author, b.base, page_url, action, {**fields, **required, "subject": title, "descr": "A check",
                                                 "message": f"Unfinished {secret}.", "savedraft": "Save draft"})

    def draft() -> str:
        rows = b.sql(f"SELECT article_body FROM {drafts} WHERE article_id = ?", (art_id,))
        return rows[0][0] if rows else ""

    ok(secret in draft() and secret in author.get(page_url, timeout=20).text,
       "the author saves a draft of an edit and finds it in the edit form again")
    page = admin.get(page_url, timeout=20).text
    ok('id="postform"' in page and secret not in page, "a moderator editing the article does not see the author's draft")
    action, fields = form_fields(page, "postform")
    body = post_back(admin, b.base, page_url, action, {**fields, **required, "subject": title, "descr": "A check",
                                                       "message": "The moderator's own text.", "savedraft": "Save draft"})
    ok(secret in draft() and "The moderator's own text." in html.unescape(body),
       "a moderator cannot save a draft over it, and keeps the text in the form")

    page = author.get(page_url, timeout=20).text
    action, fields = form_fields(page, "postform")
    post_back(author, b.base, page_url, action, {**fields, **required, "subject": title, "descr": "A check",
                                                 "message": "An edited body.", "submit": "Submit"})
    ok(not draft(), "submitting the edit removes the author's draft")
    revisions = b.sql(f"SELECT article_body FROM {table('kb_revisions_table')} WHERE article_id = ?", (art_id,))
    home = b.sql(f"SELECT article_category_id FROM {articles} WHERE article_id = ?", (art_id,))
    ok(revisions and "An edited body." in revisions[0][0] and int(home[0][0]) == cat_id,
       "the edit is saved for approval and the article stays in its category")

    # A file of a saved article is deleted through the address the uploader is given
    b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'kb_allow_attachments'")
    b.php("$dir = 'store/phpbbmodders_knowledgebase/files/'; touch($dir . 'kbcheck_file');"
          f"$db->sql_query('INSERT INTO {attachments} ' . $db->sql_build_array('INSERT', ['article_id' => {art_id}, "
          "'poster_id' => 2, 'is_orphan' => 0, 'physical_filename' => 'kbcheck_file', 'real_filename' => 'check.txt', "
          "'attach_comment' => '', 'extension' => 'txt', 'mimetype' => 'text/plain', 'filesize' => 0, "
          "'filetime' => time()]));", check=True)
    b.purge_cache()
    attach_id = b.sql(f"SELECT attach_id FROM {attachments} WHERE article_id = ?", (art_id,))[0][0]
    page = author.get(page_url, timeout=20).text
    uploader = re.search(r"url: '([^']*knowledgebase/posting[^']*)'", page)
    ok(uploader, "the edit form gives the uploader its address")
    if uploader:
        _, fields = form_fields(page, "postform")
        time.sleep(1.1)
        author.post(b.base + "/" + html.unescape(uploader.group(1)).lstrip("./"), headers={
            "X-PHPBB-USING-PLUPLOAD": "1", "X-Requested-With": "XMLHttpRequest"}, data={
                "form_token": fields.get("form_token", ""), "creation_time": fields.get("creation_time", ""),
                "attachment_data[0][attach_id]": attach_id, "attachment_data[0][is_orphan]": "0",
                "attachment_data[0][real_filename]": "check.txt", "attachment_data[0][attach_comment]": "",
                "delete_file[0]": "1"}, timeout=20)
        ok(not b.sql(f"SELECT attach_id FROM {attachments} WHERE attach_id = ?", (attach_id,)),
           "the author deletes an attachment of the article while editing it")

    # Deleting the category takes its subcategory, their articles and all that belongs to them along
    sub = name + " sub"
    page_url = f"{manage}&action=add&parent_id={cat_id}"
    action, fields = form_fields(admin.get(page_url, timeout=20).text)
    post_back(admin, f"{b.base}/adm", page_url, action,
              {**fields, "category_name": sub, "parent": str(cat_id), "parent_id": str(cat_id), "update": "Submit"})
    rows = b.sql(f"SELECT category_id, parent_id FROM {categories} WHERE category_name = ?", (sub,))
    ok(rows and int(rows[0][1]) == cat_id, "the ACP adds a subcategory")
    if not rows:
        return
    sub_id = int(rows[0][0])
    listed, co_authors = table("kb_article_categories_table"), table("kb_article_co_authors_table")
    b.sql(f"INSERT INTO {groups} (group_id, category_id, auth_option_id, auth_setting) VALUES (?, ?, ?, 1)",
          (registered, sub_id, add))
    b.sql(f"INSERT INTO {listed} (article_id, category_id) VALUES (?, ?)", (art_id + 100000, sub_id))
    b.sql(f"INSERT INTO {co_authors} (article_id, author_type, author_ref_id) VALUES (?, 0, 2)", (art_id,))
    page_url = f"{manage}&action=delete&f={cat_id}"
    action, fields = form_fields(admin.get(page_url, timeout=20).text)
    post_back(admin, f"{b.base}/adm", page_url, action,
              {**fields, "action_posts": "delete", "action_sub_cats": "delete", "update": "Submit"})
    left = [t for t, column, ids in (
        (categories, "category_id", (cat_id, sub_id)), (groups, "category_id", (cat_id, sub_id)),
        (listed, "category_id", (cat_id, sub_id)), (articles, "article_id", (art_id,)),
        (co_authors, "article_id", (art_id,)), (table("kb_revisions_table"), "article_id", (art_id,)))
        for value in ids if int(b.sql(f"SELECT COUNT(*) FROM {t} WHERE {column} = ?", (value,))[0][0])]
    ok(not left, "deleting the category leaves nothing of it behind" + (f": {left}" if left else ""))


def check_topicclaim(b: Board) -> None:
    """phpbbmodders/topicclaim: a moderator claims a topic with a note, other members see nothing, and the
    claim can be released (after confirmation)."""
    mod_pw = secrets.token_urlsafe(12)
    mod_id = b.add_user("tcmod", mod_pw)
    b.add_user("tcmember", secrets.token_urlsafe(12))
    b.php(f"group_user_add(4, [{mod_id}]);")  # Global moderators, whose role includes m_topicclaim
    b.purge_cache()
    topic_id = int(b.sql("SELECT topic_id FROM phpbb_topics WHERE topic_id = (SELECT MIN(topic_id) FROM phpbb_topics)")[0][0])
    mod = requests.Session()
    b.login(mod, "tcmod", mod_pw)
    page_url = f"{b.base}/{b.route(f'topicclaim/{topic_id}')}"

    def claims() -> list:
        return b.sql("SELECT user_id, claim_note FROM phpbb_topicclaim_claims WHERE topic_id = ?", (topic_id,))

    action, fields = form_fields(mod.get(page_url).text, "topicclaim")
    post_back(mod, b.base, page_url, action, {**fields, "topicclaim_note": "probe note", "topicclaim_action": "claim"})
    rows = claims()
    ok(len(rows) == 1 and int(rows[0][0]) == mod_id and rows[0][1] == "probe note",
       "a moderator claims a topic with a note")
    ok("topicclaim-notice" in mod.get(f"{b.base}/viewtopic.php?t={topic_id}").text,
       "the topic page shows the claim to moderators")
    ok("topicclaim-notice" not in requests.get(f"{b.base}/viewtopic.php?t={topic_id}").text,
       "guests don't see the claim")
    action, fields = form_fields(mod.get(page_url).text, "topicclaim")
    confirm = post_back(mod, b.base, page_url, action, {**fields, "topicclaim_action": "release"})
    action, fields = form_fields(confirm, "confirm")
    post_back(mod, b.base, page_url, action, {**fields, "confirm": "Yes"})
    ok(claims() == [], "the claim is released after confirming")


def check_wiki(b: Board) -> None:
    # Articles and a post stored through phpBB's own text parser, so the
    # extension's [[ ]] markup is parsed exactly as on a real board.
    def store(text: str) -> str:
        return ("$t = " + json.dumps(text) + "; $uid = $bit = ''; $flags = 0;"
                "generate_text_for_storage($t, $uid, $bit, $flags, true, true, true);")

    articles = (
        ("First article", "Read [[Second article]] and [[Missing page|this one]]."),
        ("Second article", "The second article."),
    )
    for title, text in articles:
        b.php(store(text) + "$db->sql_query('INSERT INTO ' . $table_prefix . 'wiki_article ' . "
              "$db->sql_build_array('INSERT', ['article_title' => " + json.dumps(title) + ", 'article_url' => "
              + json.dumps(title) + ", 'article_text' => $t, 'bbcode_uid' => $uid, 'bbcode_bitfield' => $bit, "
              "'article_approved' => 1, 'article_user_id' => 2, 'article_last_edit' => time(), "
              "'article_time_created' => time(), 'article_sources' => '', 'article_description' => '']));",
              check=True)
    b.php(store("See [[Second article]].\n[code][[Not a link]][/code]")
          + "$db->sql_query('UPDATE ' . POSTS_TABLE . ' SET ' . $db->sql_build_array('UPDATE', "
            "['post_text' => $t, 'bbcode_uid' => $uid, 'bbcode_bitfield' => $bit]) . ' WHERE post_id = 1');",
          check=True)
    b.purge_cache()

    admin = requests.Session()
    sid = b.login(admin)
    first = admin.get(f"{b.base}/app.php/wiki/First%20article").text
    ok(re.search(r'<a class="wikilink" href="[^"]*/wiki/Second%20article[^"]*"', first),
       "[[Second article]] links to the existing article")
    ok(re.search(r'<a class="wikilink wikilink-new" href="[^"]*/wiki/Missing%20page[^"]*"[^>]*>this one</a>', first),
       "[[Missing page|this one]] shows its own text and is marked as a new article")
    second = admin.get(f"{b.base}/app.php/wiki/Second%20article").text
    ok("What links here" in second and re.search(r'href="[^"]*/wiki/First%20article[^"]*">First article</a>', second),
       "Second article lists First article under What links here")
    ok("What links here" not in first, "an article nothing links to has no What links here list")
    topic = admin.get(f"{b.base}/viewtopic.php?t=1").text
    ok(re.search(r'<a class="wikilink" href="[^"]*/wiki/Second%20article', topic),
       "[[ ]] in a forum post links to the wiki article")
    ok("[[Not a link]]" in topic, "[[ ]] inside a code block stays plain text")
    posting = admin.get(f"{b.base}/posting.php?mode=reply&t=1&sid={sid}").text
    ok("bbcode-wikilink" in posting, "the posting editor has the wiki link button")


def check_documentation(b: Board) -> None:
    # The default build location moved over time (ext/.../docs-build, then
    # store/phpbbmodders_documentation), so write the probe build wherever
    # the installed version is configured to look.
    rows = b.sql("SELECT config_value FROM phpbb_config "
                 "WHERE config_name = 'phpbbmodders_documentation_docs_path'")
    if not rows:
        ok(False, "docs build path is configured")
        return
    build = b.root / rows[0][0]
    # store/ isn't reset between runs the way ext/ is, so start from an
    # empty build rather than whatever an earlier run left there.
    if build.resolve().is_relative_to(b.root.resolve()):
        shutil.rmtree(build, ignore_errors=True)
    for sub, marker in (("en", "PROBE-DOCS-HOME"), ("en/userguide", "PROBE-DOCS-SECTION")):
        (build / sub).mkdir(parents=True, exist_ok=True)
        (build / sub / "index.html").write_text(
            f'<html><head><title>{marker}</title></head><body>'
            f'<nav class="docs-nav-panel"><a href="/en/userguide/">User guide</a></nav>'
            f'<div class="utility-bar">Home</div><article class="docs-article"><h1>{marker}</h1></article></body></html>')
    g = requests.Session()
    g.get(f"{b.base}/index.php")  # the first request runs any permission sync left pending by the install
    perms = [r[0] for r in b.sql("SELECT auth_option FROM phpbb_acl_options "
                                 "WHERE auth_option LIKE 'u_phpbbmodders_documentation_%'")]
    ok("u_phpbbmodders_documentation_lang_en" in perms and "u_phpbbmodders_documentation_userguide" in perms,
       "language and section permissions exist")
    b.purge_cache()
    r = g.get(f"{b.base}/app.php/documentation")
    ok(r.status_code == 200 and "PROBE-DOCS-HOME" in r.text, f"guest can read the docs home ({r.status_code})")
    r = g.get(f"{b.base}/app.php/documentation/en/userguide")
    ok(r.status_code == 200 and "PROBE-DOCS-SECTION" in r.text, f"guest can read a section page ({r.status_code})")
    # Versions with a server-side search fallback answer a search without
    # JavaScript from <lang>/<section>/search-index.json.
    helper = b.root / "ext/phpbbmodders/documentation/controller/documentation_helper.php"
    if "SEARCH_INDEX_FILE" in helper.read_text(encoding="utf-8"):
        (build / "en/userguide/search-index.json").write_text(json.dumps(
            [{"url": "/en/userguide/", "title": "PROBE-SEARCH-TITLE", "text": "probe searchable words"}]))
        r = g.get(f"{b.base}/app.php/documentation-search/en", params={"q": "searchable words"})
        ok(r.status_code == 200 and "PROBE-SEARCH-TITLE" in r.text and "documentation/en/userguide" in r.text,
           f"search without JavaScript returns server results ({r.status_code})")
        r = g.get(f"{b.base}/app.php/documentation-search/en", params={"q": "nothing matches this"})
        ok(r.status_code == 200 and "PROBE-SEARCH-TITLE" not in r.text and 'role="status"' in r.text,
           f"search without JavaScript reports no results ({r.status_code})")
    # A guest who loses access gets the login form rather than a bare 403.
    b.sql("DELETE FROM phpbb_acl_groups "
          "WHERE group_id = (SELECT group_id FROM phpbb_groups WHERE group_name = 'GUESTS') "
          "AND auth_option_id = (SELECT auth_option_id FROM phpbb_acl_options "
          "WHERE auth_option = 'u_phpbbmodders_documentation_userguide')")
    b.sql("UPDATE phpbb_users SET user_permissions = ''")
    b.purge_cache()
    r = requests.Session().get(f"{b.base}/app.php/documentation/en/userguide")
    ok('name="username"' in r.text and "PROBE-DOCS-SECTION" not in r.text,
       f"guest without access gets the login form ({r.status_code})")


def check_separatebots(b: Board) -> None:
    requests.get(f"{b.base}/index.php",
                 headers={"User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"})
    b.purge_cache()
    admin = requests.Session()
    b.login(admin)  # guests don't see the online names list by default
    body = admin.get(f"{b.base}/index.php").text
    ok(re.search(r"<br\s*/?>\s*Bots:\s*.*Google \[Bot\]", body), "a visiting bot is listed on its own 'Bots:' line")


def check_posteripinviewtopic(b: Board) -> None:
    # The install's welcome post comes from 127.0.0.1, which the extension hides.
    # The lookup really asks ip-api.com about this documentation address, but only
    # the status code is checked, so the result doesn't depend on that service.
    b.sql("UPDATE phpbb_posts SET poster_ip = '203.0.113.7' WHERE post_id = 1")
    forum = b.sql("SELECT forum_id FROM phpbb_posts WHERE post_id = 1")[0][0]
    mod_pw, member_pw = secrets.token_urlsafe(12), secrets.token_urlsafe(12)
    mod_id = b.add_user("pipmod", mod_pw)
    b.add_user("pipmember", member_pw)
    # Standard Moderator in the welcome post's forum only, not a global moderator
    role = b.sql("SELECT role_id FROM phpbb_acl_roles WHERE role_name = 'ROLE_MOD_STANDARD'")[0][0]
    b.sql("INSERT INTO phpbb_acl_users (user_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
          "VALUES (?, ?, 0, ?, 0)", (mod_id, forum, role))
    b.sql("UPDATE phpbb_users SET user_permissions = ''")
    b.purge_cache()
    lookup = f"{b.base}/app.php/freegeoip/1"
    ajax = {"X-Requested-With": "XMLHttpRequest"}

    def sees_ip(s: requests.Session) -> bool:
        return "203.0.113.7" in s.get(f"{b.base}/viewtopic.php?t=1").text

    for label, user, pw, allowed in (("administrator", None, None, True), ("moderator of the forum", "pipmod", mod_pw, True),
                                      ("member", "pipmember", member_pw, False)):
        s = requests.Session()
        b.login(s, user, pw)
        if allowed:
            ok(sees_ip(s), f"{label} sees the poster's IP")
            ok(s.get(lookup, headers=ajax).status_code == 200, f"{label} can look the IP up")
        else:
            ok(not sees_ip(s), f"{label} doesn't see the poster's IP")
            ok(s.get(lookup, headers=ajax).status_code == 403, f"{label} gets 403 from the lookup")


def check_quickmodtop(b: Board) -> None:
    """The Quick-mod tools dropdown shows in the top action bar for moderators only, with the bottom one's options."""
    forum = b.sql("SELECT forum_id FROM phpbb_posts WHERE post_id = 1")[0][0]
    mod_pw, member_pw = secrets.token_urlsafe(12), secrets.token_urlsafe(12)
    mod_id = b.add_user("qmtmod", mod_pw)
    b.add_user("qmtmember", member_pw)
    # Standard Moderator in the welcome post's forum only, not a global moderator
    role = b.sql("SELECT role_id FROM phpbb_acl_roles WHERE role_name = 'ROLE_MOD_STANDARD'")[0][0]
    b.sql("INSERT INTO phpbb_acl_users (user_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
          "VALUES (?, ?, 0, ?, 0)", (mod_id, forum, role))
    b.sql("UPDATE phpbb_users SET user_permissions = ''")
    b.purge_cache()

    def bar(body: str, which: str) -> str:
        m = re.search(r'(?s)<div class="action-bar bar-%s">(.*?)<div class="pagination">' % which, body)
        return m.group(1) if m else ""

    def options(block: str, div_id: str) -> list:
        m = re.search(r'(?s)<div[^>]*id="%s".*?</ul>' % div_id, block)
        return re.findall(r'<li><a href="([^"]+)"', m.group(0)) if m else []

    for label, user, pw, allowed in (("administrator", None, None, True), ("moderator of the forum", "qmtmod", mod_pw, True),
                                      ("member", "qmtmember", member_pw, False), ("guest", "", "", False)):
        s = requests.Session()
        if user != "":
            b.login(s, user, pw)
        body = s.get(f"{b.base}/viewtopic.php?t=1").text
        top, bottom = bar(body, "top"), bar(body, "bottom")
        ok(top and bottom, f"{label}: the topic page has both action bars")
        top_opts, bottom_opts = options(top, "quickmod-top"), options(bottom, "quickmod")
        if allowed:
            ok(top_opts and top_opts == bottom_opts, f"{label} gets the top Quick-mod dropdown with the bottom one's options")
            ok(top.find('id="quickmod-top"') > top.find("topic-tools") >= 0, f"{label}: it comes after Topic tools")
            ok("fa-gavel" in top and "dropdown-up" not in top, f"{label}: it has the gavel icon and opens downward")
            # Without the float its container spans the bar and the menu opens at the far left
            ok(re.search(r'class="[^"]*\bdropdown-container-left\b[^"]*"[^>]*id="quickmod-top"', top),
               f"{label}: it floats like Topic tools, so the menu opens under its button")
        else:
            ok('id="quickmod-top"' not in body and not bottom_opts, f"{label} gets no Quick-mod dropdown")
        ok(body.count('id="quickmod-top"') <= 1, f"{label}: the top dropdown appears at most once")


def check_addbottop(b: Board) -> None:
    """The Manage bots list gets a working second Add bot button on top; the add form and other ACP pages don't."""
    # Only the browser runs the script that adds the button
    from playwright.sync_api import sync_playwright

    admin = requests.Session()
    sid = b.login(admin, acp=True)
    bots_url = f"{b.base}/adm/index.php?i=acp_bots&mode=bots&sid={sid}"
    ok("addbottop.js" in admin.get(bots_url, timeout=20).text, "the bot list loads the script")
    ok("addbottop.js" not in admin.get(f"{bots_url}&action=add", timeout=20).text, "the add form doesn't load it")
    ok("addbottop.js" not in admin.get(f"{b.base}/adm/index.php?i=acp_ranks&mode=ranks&sid={sid}", timeout=20).text,
       "another ACP page with an add button doesn't load it")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            options = {"user_agent": admin.headers["User-Agent"]}  # phpBB ties the session to the browser string
            cookies = [{"name": c.name, "value": c.value, "url": b.base} for c in admin.cookies]
            context = browser.new_context(**options)
            context.add_cookies(cookies)
            page = context.new_page()
            errors: list = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(bots_url)
            buttons = page.locator('#acp_bots input[name="add"]')
            ok(buttons.count() == 2, "the bot list has two Add bot buttons")
            top, bottom, table = (page.locator(s).first.bounding_box() for s in (
                '#addbottop input[name="add"]', '#acp_bots > fieldset:not(#addbottop) input[name="add"]',
                "#acp_bots table"))
            ok(top["y"] + top["height"] <= table["y"] and bottom["y"] >= table["y"] + table["height"],
               "one is above the list and one below it")
            ok(buttons.nth(0).input_value() == buttons.nth(1).input_value(), "both have the same text")
            for label, index in (("top", 0), ("bottom", 1)):
                page.goto(bots_url)
                buttons.nth(index).click()
                page.wait_for_selector("#bot_name")
                ok(page.locator("#addbottop").count() == 0, f"the {label} button opens the add form, which has no extra button")

            page.goto(f"{bots_url}&start=25")
            ok(page.locator(".top-pagination .active").inner_text().strip() == "2" and page.locator("#addbottop").count() == 1,
               "page 2 of the list has the top button too")

            # Add a bot from the top button, all the way to the saved row
            name = "Addbottop probe " + secrets.token_hex(4)
            page.goto(bots_url)
            buttons.nth(0).click()
            page.fill("#bot_name", name)
            page.fill("#bot_agent", name)
            page.wait_for_timeout(1500)  # phpBB rejects forms sent faster than this
            page.click("#submit")
            page.wait_for_load_state()
            ok(b.sql("SELECT bot_id FROM phpbb_bots WHERE bot_name = ?", (name,)), "a bot added from the top button is saved")

            # The form's other action still works with the extra button in it
            page.goto(bots_url)
            bot_id = b.sql("SELECT bot_id FROM phpbb_bots WHERE bot_name = ?", (name,))[0][0]
            page.check(f'input[name="mark[]"][value="{bot_id}"]')
            page.select_option('#acp_bots select[name="action"]', "deactivate")
            page.wait_for_timeout(1500)
            page.click('#acp_bots input[name="submit"]')
            page.wait_for_load_state()
            active = b.sql("SELECT bot_active FROM phpbb_bots WHERE bot_id = ?", (bot_id,))[0][0]
            ok(int(active) == 0, "deactivating a marked bot still works")
            ok(not errors, f"no script errors ({errors})")

            # Without JavaScript the page is phpBB's own
            plain = browser.new_context(java_script_enabled=False, **options)
            plain.add_cookies(cookies)
            page = plain.new_page()
            page.goto(bots_url)
            ok(page.locator('#acp_bots input[name="add"]').count() == 1, "without JavaScript the bottom button is still there")

            user_id = b.sql("SELECT user_id FROM phpbb_bots WHERE bot_id = ?", (bot_id,))[0][0]
            b.sql("DELETE FROM phpbb_bots WHERE bot_id = ?", (bot_id,))
            for table in ("phpbb_user_group", "phpbb_users"):
                b.sql(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
        finally:
            browser.close()


def check_lastpostmobile(b: Board) -> None:
    """Each forum row with a last post gets a matching small-screen last post line, and its stylesheet loads."""
    for label, login in (("guest", False), ("administrator", True)):
        s = requests.Session()
        if login:
            b.login(s)
        body = s.get(f"{b.base}/index.php").text
        css = re.search(r'href="([^"]*lastpostmobile\.css[^"]*)"', body)
        ok(css, f"{label}: the index links lastpostmobile.css")
        if css:
            href = css.group(1).replace("&amp;", "&")
            sheet = s.get(href if href.startswith("http") else f"{b.base}/{href.lstrip('./')}")
            ok(sheet.status_code == 200 and ".lastpostmobile" in sheet.text, f"{label}: the stylesheet loads")
        rows = re.findall(r'(?s)<li class="row">(.*?)</li>', body)
        with_post = 0
        for row in rows:
            dd = re.search(r'(?s)<dd class="lastpost">(.*?)</dd>', row)
            # phpBB's responsive-show follows the width where prosilver hides the column (700px, 750px on 4.0)
            line = re.search(r'(?s)<dl class="row-item lastpostmobile responsive-show">(.*?)</dl>', row)
            stamp = re.search(r'<time datetime="([^"]+)"', dd.group(1)) if dd else None
            if not stamp:
                ok(not line, f"{label}: a forum without a last post gets no last post line")
                continue
            with_post += 1
            ok(line, f"{label}: a forum with a last post gets the last post line")
            if not line:
                continue
            links = lambda html: sorted(set(re.findall(r'href="([^"]*#p\d+)"', html)))
            ok(links(line.group(1)) == links(dd.group(1)) and f'datetime="{stamp.group(1)}"' in line.group(1),
               f"{label}: the line links the same last post, with the same time, as the Last post column")
        ok(with_post, f"{label}: the index has at least one forum with a last post")


def check_printallposts(b: Board) -> None:
    # A reply, so the topic has two posts, and an image attached to the welcome post
    forum = b.sql("SELECT forum_id FROM phpbb_posts WHERE post_id = 1")[0][0]
    now = int(time.time())
    b.sql("INSERT INTO phpbb_posts (topic_id, forum_id, poster_id, poster_ip, post_time, post_visibility, "
          "post_subject, post_text, bbcode_uid, bbcode_bitfield) "
          "VALUES (1, ?, 2, '127.0.0.1', ?, 1, 'Re: probe', '<t>Second probe post</t>', '', '')", (forum, now))
    probe = b.root / "files" / "2_printallprobe"
    shutil.copy(b.root / "images/smilies/icon_e_smile.gif", probe)
    try:
        b.sql("INSERT INTO phpbb_attachments (post_msg_id, topic_id, in_message, poster_id, is_orphan, "
              "physical_filename, real_filename, download_count, attach_comment, extension, mimetype, filesize, "
              "filetime, thumbnail) VALUES (1, 1, 0, 2, 0, '2_printallprobe', 'printall-probe.gif', 0, '', 'gif', "
              "'image/gif', ?, ?, 0)", (probe.stat().st_size, now))
        b.sql("UPDATE phpbb_posts SET post_attachment = 1 WHERE post_id = 1")
        b.sql("UPDATE phpbb_topics SET topic_attachment = 1, topic_posts_approved = 2 WHERE topic_id = 1")
        b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'posts_per_page'")
        b.purge_cache()
        admin = requests.Session()
        b.login(admin)
        ok("view=printall" in admin.get(f"{b.base}/viewtopic.php?t=1").text, "Print all link in the Topic tools menu")
        body = admin.get(f"{b.base}/viewtopic.php?t=1&view=printall").text
        ok("Second probe post" in body and "This is an example post" in body,
           "with one post per page, the print page still shows both posts")
        ok("printall-probe.gif" in body, "the print page shows the post's attachment")
    finally:
        probe.unlink(missing_ok=True)


def check_reassignthumbs(b: Board) -> None:
    upload = b.root / "files"
    names = ["probe_image1", "probe_image2", "probe_image3"]
    try:
        for n in names:
            subprocess.run(["convert", "-size", "800x600", "plasma:", "jpg:" + str(upload / n)], check=True)
        rows = [(n, (upload / n).stat().st_size) for n in names] + [("probe_missing", 50000)]  # no file
        for n, size in rows:
            b.sql("INSERT INTO phpbb_attachments (post_msg_id, topic_id, in_message, poster_id, is_orphan, "
                  "physical_filename, real_filename, extension, mimetype, filesize, filetime, thumbnail) "
                  "VALUES (1, 1, 0, 2, 0, ?, 'probe.jpg', 'jpg', 'image/jpeg', ?, 1, 0)", (n, size))
        for key, value in (("img_create_thumbnail", "1"), ("img_min_thumb_filesize", "0"), ("img_max_thumb_width", "400")):
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, key))
        b.purge_cache()
        admin = requests.Session()
        sid = b.login(admin, acp=True)
        mid = b.sql("SELECT module_id FROM phpbb_modules WHERE module_basename LIKE '%reassignthumbs%' "
                    "AND module_mode = 'tools'")[0][0]
        page_url = f"{b.base}/adm/index.php?i={mid}&mode=tools&sid={sid}"
        action, fields = form_fields(admin.get(page_url).text)
        ok("form_token" in fields, "the ACP form carries a form token")
        body = post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "submit": "1", "limit": "2"})
        requests_made = 1
        while requests_made <= 10:
            m = re.search(r'http-equiv="refresh" content="\d+;url=([^"]+)"', body)
            if not m:
                break
            body = admin.get(f"{b.base}/adm/" + m.group(1).replace("&amp;", "&").lstrip("./")).text
            requests_made += 1
        ok("form was invalid" not in body.lower(), f"no 'invalid form' error ({requests_made} requests)")
        ok(requests_made <= 10, "the batches finish instead of looping")
        made = [n for n in names if (upload / f"thumb_{n}").exists()]
        ok(len(made) == 3, f"all 3 images got thumbnails across batches of 2 ({len(made)}/3)")
    finally:
        for n in names:
            for f in (n, f"thumb_{n}"):
                (upload / f).unlink(missing_ok=True)


def check_removeextension(b: Board) -> None:
    # File attachments on the first post; the download link text should lose only
    # the last extension (removeextension#5: "annual.report.zip" used to become "annual").
    names = {"annual.report.zip": "annual.report", "archive.tar.gz": "archive.tar", "probe.zip": "probe"}
    upload = b.root / "files"
    now = int(time.time())
    try:
        for i, real in enumerate(names):
            physical = upload / f"2_removeextprobe{i}"
            physical.write_bytes(b"probe")
            b.sql("INSERT INTO phpbb_attachments (post_msg_id, topic_id, in_message, poster_id, is_orphan, "
                  "physical_filename, real_filename, download_count, attach_comment, extension, mimetype, "
                  "filesize, filetime, thumbnail) VALUES (1, 1, 0, 2, 0, ?, ?, 0, '', ?, "
                  "'application/octet-stream', 5, ?, 0)", (physical.name, real, real.rsplit(".", 1)[1], now))
        b.sql("UPDATE phpbb_posts SET post_attachment = 1 WHERE post_id = 1")
        b.sql("UPDATE phpbb_topics SET topic_attachment = 1 WHERE topic_id = 1")
        b.purge_cache()
        admin = requests.Session()
        b.login(admin)
        body = admin.get(f"{b.base}/viewtopic.php?t=1").text
        for real, shown in names.items():
            ok(re.search(rf">\s*{re.escape(shown)}\s*</a>", body), f"{real} is shown as {shown}")
        ok(not re.search(r">\s*annual\s*</a>", body), "annual.report.zip is not cut at its first dot")
    finally:
        b.sql("DELETE FROM phpbb_attachments WHERE physical_filename LIKE '2_removeextprobe%'")
        b.sql("UPDATE phpbb_posts SET post_attachment = 0 WHERE post_id = 1")
        b.sql("UPDATE phpbb_topics SET topic_attachment = 0 WHERE topic_id = 1")
        for i in range(len(names)):
            (upload / f"2_removeextprobe{i}").unlink(missing_ok=True)


def check_tlink(b: Board) -> None:
    # The admin gets the "can use topic link" permission, then posts a topic with a link.
    forum = b.sql("SELECT forum_id FROM phpbb_posts WHERE post_id = 1")[0][0]
    option = b.sql("SELECT auth_option_id FROM phpbb_acl_options WHERE auth_option = 'u_phpbbstudio_tlink'")[0][0]
    b.sql("INSERT INTO phpbb_acl_users (user_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
          "VALUES (2, 0, ?, 0, 1)", (option,))
    b.sql("UPDATE phpbb_users SET user_permissions = ''")
    b.purge_cache()
    url = "https://www.example.com/tlink-probe"
    admin = requests.Session()
    sid = b.login(admin)
    page_url = f"{b.base}/posting.php?mode=post&f={forum}&sid={sid}"
    page = admin.get(page_url).text
    ok('name="tlink"' in page, "the new-topic form has the Link field")
    action, fields = form_fields(page, "postform")
    title = "tlink probe " + secrets.token_hex(4)  # unique, so a rerun on the same board reads its own topic
    post_back(admin, b.base, page_url, action, {**fields, "subject": title,
                                                "message": "tlink probe message", "tlink": url, "post": "Submit"})
    rows = b.sql("SELECT tlink, topic_status FROM phpbb_topics WHERE topic_title = ?", (title,))
    ok(rows and rows[0][0] == url, "the posted topic stores its link")
    ok(rows and str(rows[0][1]) == "1", "a topic with a link is locked")
    # submit_post() from code that, unlike posting.php, leaves out topic_first_post_id and post_id
    out = b.php("set_error_handler(function ($no, $msg) { echo 'PHP-WARNING: ' . $msg . \"\\n\"; return true; }, "
                "E_WARNING | E_NOTICE);"  # core's own deprecation notices aren't tlink's
                "include_once 'includes/functions_posting.php';"
                "$data = ['forum_id' => " + str(int(forum)) + ", 'topic_id' => 0, 'icon_id' => 0, 'poster_id' => 2, "
                "'enable_bbcode' => true, 'enable_smilies' => true, 'enable_urls' => true, 'enable_sig' => false, "
                "'message' => 'tlink submit_post probe', 'message_md5' => md5('tlink submit_post probe'), "
                "'bbcode_uid' => '', 'bbcode_bitfield' => '', 'enable_indexing' => true, 'notify' => false, "
                "'notify_set' => false, 'post_edit_locked' => false, 'topic_title' => 'tlink submit_post probe', "
                "'topic_time_limit' => 0, 'forum_name' => '', 'force_approved_state' => ITEM_APPROVED];"
                "$poll = []; submit_post('post', 'tlink submit_post probe', 'admin', POST_NORMAL, $poll, $data);"
                "echo 'TOPIC ' . $data['topic_id'] . \"\\n\";", check=True)
    warnings = [line for line in out.splitlines() if line.startswith("PHP-WARNING")]
    ok("TOPIC " in out and not warnings,
       "submit_post() without topic_first_post_id/post_id posts without warnings"
       + (f": {warnings[0][:150]}" if warnings else ""))


def check_topicdescription(b: Board) -> None:
    """Topic description: the ACP length limit, the posting form counter and the length errors.

    Restores the limit to its starting value afterwards.
    """
    forum = b.sql("SELECT forum_id FROM phpbb_posts WHERE post_id = 1")[0][0]
    has_limit = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'topicdescription_max_chars'")
    admin = requests.Session()
    sid = b.login(admin, acp=True)
    page_url = f"{b.base}/posting.php?mode=post&f={forum}&sid={sid}"
    page = admin.get(page_url).text
    ok('name="topic_desc"' in page, "the new-topic form has the description field")
    if not has_limit:
        print("  [skip] this version has no configurable length limit")
        return
    start = str(has_limit[0][0])
    ok(f'maxlength="{start}"' in page and f">0 / {start}<" in page and f">0 of {start} characters used<" in page,
       f"the field allows {start} characters and the counter shows 0 / {start}, "
       "with the count in words for screen readers")
    ok(re.search(r"topicdescription/[^\"]*topic_description\.js", page), "the counter script is loaded")
    ok(re.search(r"topicdescription/[^\"]*topic_description\.css", page), "the counter style sheet is loaded")

    settings_url = f"{b.base}/adm/index.php?i=acp_board&mode=post&sid={sid}"
    settings = admin.get(settings_url).text
    ok('name="config[topicdescription_max_chars]"' in settings, "ACP Post settings has the length setting")

    def save_limit(value: str) -> str:
        form = admin.get(settings_url).text
        action, fields = form_fields(form, "acp_board")
        # Send the page's text and number fields as a browser would: Post settings
        # reads config[allowed_schemes_links] on every save.
        current = {html.unescape(name): html.unescape(val) for name, val in re.findall(
            r'<input[^>]*type="(?:text|number)"[^>]*name="(config\[[^"]+\])"[^>]*value="([^"]*)"', form)}
        return post_back(admin, f"{b.base}/adm", settings_url, action,
                         {**fields, **current, "config[topicdescription_max_chars]": value, "submit": "Submit"})

    def limit() -> str:
        return str(b.sql("SELECT config_value FROM phpbb_config "
                         "WHERE config_name = 'topicdescription_max_chars'")[0][0])

    try:
        save_limit("300")
        ok(limit() == start, "a limit above the 255-character column is refused")
        save_limit("255")
        ok(limit() == "255", "the full 255 can be set")
        save_limit("200")
        ok(limit() == "200", "a limit of 200 is saved")
        b.purge_cache()

        def post(desc: str) -> tuple:
            """Submit a new topic; return (its title, the page phpBB answered with)."""
            form = admin.get(page_url).text
            action, fields = form_fields(form, "postform")
            title = "topicdesc probe " + secrets.token_hex(4)
            answer = post_back(admin, b.base, page_url, action, {
                **fields, "subject": title, "message": "topic description probe",
                "topic_desc": desc, "post": "Submit"})
            return title, answer

        form = admin.get(page_url).text
        ok('maxlength="200"' in form and ">0 / 200<" in form, "the form follows the new limit")

        desc = ("Two hundred characters & more " * 10)[:200]
        title, _ = post(desc)
        row = b.sql("SELECT topic_desc FROM phpbb_topics WHERE topic_title = ?", (title,))
        ok(row and html.unescape(row[0][0]) == desc, "a 200-character description is saved whole")

        # Shown escaped once, as typed, with its web address linked: the stored
        # text is already escaped, so escaping it again showed "&amp;" to readers
        title, _ = post('Tom & Jerry <b>"bold"</b> see www.example.com')
        row = b.sql("SELECT topic_id FROM phpbb_topics WHERE topic_title = ?", (title,))
        if row:
            for label, url in (("topic list", f"viewforum.php?f={forum}"), ("topic page", f"viewtopic.php?t={row[0][0]}")):
                body = requests.get(f"{b.base}/{url}").text
                ok("Tom &amp; Jerry &lt;b&gt;" in body and "&amp;amp;" not in body
                   and re.search(r'<a [^>]*href="http://www\.example\.com"[^>]*>www\.example\.com</a>', body),
                   f"the {label} shows the description as typed, escaped once, with its address linked")
        else:
            ok(False, "a description with HTML characters is posted")

        title, answer = post("x" * 201)
        ok("The topic description is 201 characters long. The maximum allowed is 200." in answer
           and not b.sql("SELECT 1 FROM phpbb_topics WHERE topic_title = ?", (title,)),
           "a 201-character description gets an error and no topic is posted")
        ok(">201 / 200<" in answer and "topic-desc-counter-limit" in answer,
           "the redisplayed form counts the typed text, not its escaped form, and marks the limit")

        title, answer = post("&" * 60)
        ok("too long to save" in answer
           and not b.sql("SELECT 1 FROM phpbb_topics WHERE topic_title = ?", (title,)),
           "a description too long for the column once escaped gets an error instead of being cut")
    finally:
        b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = 'topicdescription_max_chars'", (start,))
        b.purge_cache()

    check_topicdescription_required(b, admin, sid, forum)
    check_topicdescription_with_customtitlelength(b, admin, sid, forum)


def check_topicdescription_with_customtitlelength(b: Board, admin: requests.Session, sid: str, forum: int) -> None:
    """With Custom Topic Title Length (vinny/customtitlelength) also enabled: the posting form
    carries that extension's title limit for the title counter, and a topic with a title longer
    than phpBB's 120 characters keeps both its title and its description. Restores that
    extension's settings afterwards.
    """
    start = b.sql("SELECT config_name, config_value FROM phpbb_config "
                  "WHERE config_name IN ('customtitlelength_max_chars', 'customtitlelength_show_counter')")
    if not start:
        print("  [skip] Custom Topic Title Length is not enabled")
        return
    page_url = f"{b.base}/posting.php?mode=post&f={forum}&sid={sid}"
    try:
        b.sql("UPDATE phpbb_config SET config_value = '200' WHERE config_name = 'customtitlelength_max_chars'")
        b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'customtitlelength_show_counter'")
        b.purge_cache()
        form = admin.get(page_url).text
        ok('data-customtitlelength-max="200"' in form and 'id="topic_chars_counter_data"' in form,
           "the form has Custom Topic Title Length's 200 limit for the title counter")
        action, fields = form_fields(form, "postform")
        title = "long title probe " + secrets.token_hex(4) + " " + "t" * 130
        desc = "A description next to a title longer than 120 characters"
        post_back(admin, b.base, page_url, action, {
            **fields, "subject": title, "message": "custom title length probe", "topic_desc": desc, "post": "Submit"})
        row = b.sql("SELECT topic_title, topic_desc FROM phpbb_topics WHERE topic_title = ?", (title,))
        ok(row and html.unescape(row[0][1]) == desc,
           f"a {len(title)}-character title is saved whole, with its description")
    finally:
        for name, value in start:
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, name))
        b.purge_cache()


def check_topicdescription_required(b: Board, admin: requests.Session, sid: str, forum: int) -> None:
    """Topic description: the "Require a topic description" setting and the topic title counter.

    Skipped on versions without the setting. Turns the setting off again afterwards.
    """
    if not b.sql("SELECT 1 FROM phpbb_config WHERE config_name = 'topicdescription_required'"):
        print("  [skip] this version has no required-description setting")
        return

    page_url = f"{b.base}/posting.php?mode=post&f={forum}&sid={sid}"
    settings_url = f"{b.base}/adm/index.php?i=acp_board&mode=post&sid={sid}"
    empty_error = "You must enter a topic description."

    def required() -> str:
        return str(b.sql("SELECT config_value FROM phpbb_config "
                         "WHERE config_name = 'topicdescription_required'")[0][0])

    def save_required(value: str) -> None:
        form = admin.get(settings_url).text
        action, fields = form_fields(form, "acp_board")
        current = {html.unescape(name): html.unescape(val) for name, val in re.findall(
            r'<input[^>]*type="(?:text|number)"[^>]*name="(config\[[^"]+\])"[^>]*value="([^"]*)"', form)}
        post_back(admin, f"{b.base}/adm", settings_url, action,
                  {**fields, **current, "config[topicdescription_required]": value, "submit": "Submit"})

    def submit(session: requests.Session, url: str, data: dict) -> str:
        form = session.get(url).text
        action, fields = form_fields(form, "postform")
        return post_back(session, b.base, url, action, {**fields, "message": "required probe", **data})

    def topic_post(session: requests.Session, desc: str, button: str = "post") -> tuple:
        title = "topicdesc required " + secrets.token_hex(4)
        answer = submit(session, f"{b.base}/posting.php?mode=post&f={forum}",
                        {"subject": title, "topic_desc": desc, button: "x"})
        return title, answer

    def topic_id(title: str) -> Optional[int]:
        row = b.sql("SELECT topic_id FROM phpbb_topics WHERE topic_title = ?", (title,))
        return int(row[0][0]) if row else None

    form = admin.get(page_url).text
    # Twig's html_attr escaping writes spaces and colons as entities, so compare the unescaped value
    counter = re.search(r'id="topic_chars_counter_data"[^>]*data-count-text="([^"]*)"', form)
    ok(counter and html.unescape(counter.group(1)) == "%1$d / %2$d",
       "the new-topic form carries the title counter")
    reply_form = admin.get(f"{b.base}/posting.php?mode=reply&t=1&sid={sid}").text
    ok('name="subject"' in reply_form and "topic_chars_counter_data" not in reply_form,
       "a reply form has no title counter")
    ok('name="config[topicdescription_required]"' in admin.get(settings_url).text,
       "ACP Post settings has the required setting")
    ok(required() == "0", "the required setting starts off")

    title, _ = topic_post(admin, "")
    ok(topic_id(title), "setting off: a topic without a description is posted")

    try:
        save_required("1")
        ok(required() == "1", "the required setting is saved as Yes")
        b.purge_cache()
        form = admin.get(page_url).text
        ok(re.search(r'id="topic_desc"[^>]*aria-required="true"', form), "the description field is marked required")

        title, answer = topic_post(admin, "")
        ok(empty_error in answer and not topic_id(title), "setting on: an empty description gets an error")
        title, answer = topic_post(admin, "   ")
        ok(empty_error in answer and not topic_id(title), "a description of only spaces gets an error")
        _, answer = topic_post(admin, "", "preview")
        ok(empty_error not in answer, "previewing without a description gives no error")
        title, _ = topic_post(admin, "a description")
        tid = topic_id(title)
        ok(tid, "a topic with a description is posted")

        if tid:
            first = b.sql("SELECT topic_first_post_id FROM phpbb_topics WHERE topic_id = ?", (tid,))[0][0]
            answer = submit(admin, f"{b.base}/posting.php?mode=reply&t={tid}",
                            {"subject": "Re: " + title, "post": "Submit"})
            replies = b.sql("SELECT post_id FROM phpbb_posts WHERE topic_id = ? AND post_id <> ?", (tid, first))
            ok(empty_error not in answer and replies, "a reply needs no description")
            answer = submit(admin, f"{b.base}/posting.php?mode=edit&p={first}",
                            {"subject": title, "topic_desc": "", "post": "Submit"})
            kept = b.sql("SELECT topic_desc FROM phpbb_topics WHERE topic_id = ?", (tid,))[0][0]
            ok(empty_error in answer and kept == "a description",
               "editing the first post to an empty description gets an error")
            if replies:
                answer = submit(admin, f"{b.base}/posting.php?mode=edit&p={replies[0][0]}",
                                {"subject": "Re: " + title, "post": "Submit"})
                ok(empty_error not in answer, "editing a reply needs no description")

        # A poster without "Can describe topics" never sees the field, so it can't be required of them
        password = secrets.token_urlsafe(12)
        name = "tdnoperm" + secrets.token_hex(3)
        user_id = b.add_user(name, password)
        option = b.sql("SELECT auth_option_id FROM phpbb_acl_options WHERE auth_option = 'f_topic_desc'")[0][0]
        b.sql("INSERT INTO phpbb_acl_users (user_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
              "VALUES (?, ?, ?, 0, 0)", (user_id, forum, option))
        b.sql("UPDATE phpbb_users SET user_permissions = '' WHERE user_id = ?", (user_id,))
        b.purge_cache()
        member = requests.Session()
        member_sid = b.login(member, name, password)
        form = member.get(f"{b.base}/posting.php?mode=post&f={forum}&sid={member_sid}").text
        ok('name="topic_desc"' not in form and 'id="topic_chars_counter_data"' in form,
           "without the permission: no description field, but the title counter")
        title, answer = topic_post(member, "")
        ok(empty_error not in answer and topic_id(title), "without the permission: a topic is posted")

        # Someone without the permission (a moderator, say) edits a first post: the field isn't
        # on their form, and the topic's description must survive the edit
        title, _ = topic_post(admin, "keep me")
        tid = topic_id(title)
        admin_id = b.sql("SELECT user_id FROM phpbb_users WHERE username = ?", (b.admin_user,))[0][0]
        b.sql("INSERT INTO phpbb_acl_users (user_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
              "VALUES (?, ?, ?, 0, 0)", (admin_id, forum, option))
        b.sql("UPDATE phpbb_users SET user_permissions = '' WHERE user_id = ?", (admin_id,))
        b.purge_cache()
        try:
            if tid:
                first = b.sql("SELECT topic_first_post_id FROM phpbb_topics WHERE topic_id = ?", (tid,))[0][0]
                edit_url = f"{b.base}/posting.php?mode=edit&p={first}"
                ok('name="topic_desc"' not in admin.get(edit_url).text, "without the permission: no field on the edit form")
                answer = submit(admin, edit_url, {"subject": title, "post": "Submit"})
                kept = b.sql("SELECT topic_desc FROM phpbb_topics WHERE topic_id = ?", (tid,))[0][0]
                ok(empty_error not in answer and kept == "keep me",
                   "without the permission: editing the first post keeps the description")
            else:
                ok(False, "the topic for the edit check was posted")
        finally:
            b.sql("DELETE FROM phpbb_acl_users WHERE user_id = ? AND auth_option_id = ?", (admin_id, option))
            b.sql("UPDATE phpbb_users SET user_permissions = '' WHERE user_id = ?", (admin_id,))
            b.purge_cache()
    finally:
        b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'topicdescription_required'")
        b.purge_cache()


def check_activity24hours(b: Board) -> None:
    def block(body: str) -> str:
        m = re.search(r'<div class="stat-block 24stats">(.*?)</div>', body, re.S)
        return m.group(1) if m else ""

    admin = requests.Session()
    b.login(admin)
    page = admin.get(f"{b.base}/index.php")
    ok(page.status_code == 200 and "admin" in block(page.text), "the admin sees the 24-hour block, listing admin")
    ok(not block(requests.get(f"{b.base}/index.php").text), "guests don't see the 24-hour block by default")
    # Guests see it once given its permission (the install only grants it to user, moderator and admin roles)
    guests = b.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'GUESTS'")[0][0]
    option = b.sql("SELECT auth_option_id FROM phpbb_acl_options WHERE auth_option = 'u_a24hrs_view'")[0][0]
    b.sql("INSERT INTO phpbb_acl_groups (group_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
          "VALUES (?, 0, ?, 0, 1)", (guests, option))
    b.sql("UPDATE phpbb_users SET user_permissions = ''")
    b.purge_cache()
    ok(block(requests.get(f"{b.base}/index.php").text), "guests given u_a24hrs_view see the 24-hour block")
    b.sql("DELETE FROM phpbb_acl_groups WHERE group_id = ? AND auth_option_id = ?", (guests, option))
    b.sql("UPDATE phpbb_users SET user_permissions = ''")
    b.purge_cache()
    # The listener takes hidebots' listener as an optional service; a wrong type hint
    # made every index page fail with a TypeError while hidebots was enabled.
    if (b.root / "ext/rmcgirr83/hidebots/composer.json").is_file():
        was_enabled = b.sql("SELECT ext_active FROM phpbb_ext WHERE ext_name = 'rmcgirr83/hidebots'")
        enabled_here = not was_enabled or str(was_enabled[0][0]) != "1"
        if enabled_here:
            b.cli("extension:enable", "rmcgirr83/hidebots")
        b.purge_cache()
        try:
            guest_page = requests.get(f"{b.base}/index.php")
            admin_page = admin.get(f"{b.base}/index.php")
            ok(guest_page.status_code == 200 and admin_page.status_code == 200,
               f"with hidebots enabled the index still loads (guest {guest_page.status_code}, "
               f"admin {admin_page.status_code})")
            ok(block(admin_page.text), "with hidebots enabled the admin still sees the 24-hour block")
        finally:
            if enabled_here:
                b.cli("extension:disable", "rmcgirr83/hidebots")
                b.purge_cache()
    else:
        print("  [skip] hidebots isn't on this board; the optional-service check needs it")


def check_honeypot(b: Board) -> None:
    b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'enable_confirm'")
    b.purge_cache()
    g = requests.Session()
    _, fields = form_fields(g.get(f"{b.base}/ucp.php?mode=register").text, "agreement")
    time.sleep(1.1)
    page = g.post(f"{b.base}/ucp.php?mode=register", data={**fields, "agreed": "I agree to these terms"}).text
    action, fields = form_fields(page, "register")
    ok('name="hp_website"' in page, "registration form carries the hidden honeypot fields")
    time.sleep(6)  # stay above the minimum time-to-submit, so only the hidden field trips
    page = g.post(f"{b.base}/" + action.lstrip("./"), data={
        **fields, "username": "botprobe", "email": "botprobe@example.com", "new_password": "Probe-pw-12345",
        "password_confirm": "Probe-pw-12345", "lang": "en", "tz": "UTC",
        "hp_website": "http://spam.example/", "submit": "Submit"}).text
    ok("Your submission could not be processed" in page, "filled-in hidden field: registration rejected")
    ok(not b.sql("SELECT 1 FROM phpbb_users WHERE username_clean = 'botprobe'"), "no account was created")
    ok(b.sql("SELECT 1 FROM phpbb_log WHERE log_operation = 'LOG_HONEYPOT_TRIPPED'"), "the trip was logged")


def check_adduser(b: Board) -> None:
    admin = requests.Session()
    sid = b.login(admin, acp=True)
    mid = b.sql("SELECT module_id FROM phpbb_modules WHERE module_basename LIKE '%adduser%' AND module_mode = 'main'")[0][0]
    page_url = f"{b.base}/adm/index.php?i={mid}&sid={sid}"
    page = admin.get(page_url).text
    action, fields = form_fields(page)
    ok("form_token" in fields, "Add User form carries a form token")
    post_back(admin, f"{b.base}/adm", page_url, action, {
        **fields, "username": "addedprobe", "email": "addedprobe@example.com", "new_password": "Probe-pw-12345",
        "password_confirm": "Probe-pw-12345", "lang": "en", "group": "4", "submit": "Submit"})
    row = b.sql("SELECT user_id, user_email FROM phpbb_users WHERE username_clean = 'addedprobe'")
    ok(row and row[0][1] == "addedprobe@example.com", "the account was created with the given email")
    if row:
        ok(b.sql("SELECT 1 FROM phpbb_user_group WHERE user_id = ? AND group_id = 4", (row[0][0],)),
           "the user was added to the chosen group (Global moderators)")
    ok(b.sql("SELECT 1 FROM phpbb_log WHERE log_operation = 'LOG_USER_ADDED'"), "the new account was logged")
    if 'name="default_group"' in page:
        check_adduser_default_group(b, admin, page_url)
    if b.sql("SELECT 1 FROM phpbb_modules WHERE module_basename LIKE '%adduser%' AND module_mode = 'csv'"):
        check_adduser_csv(b, admin, sid)
    if b.sql("SELECT 1 FROM phpbb_config WHERE config_name = 'adduser_admin_copy'"):
        check_adduser_admin_copy(b, admin, sid)
    language = b.root / "ext/phpbbmodders/adduser/language/en/info_acp_adduser.php"
    if language.is_file() and "ADDUSER_PASSWORD_REQUIRED" in language.read_text():
        check_adduser_no_email(b, admin, sid, page_url)
    # Last: it purges and enables the extension again, which renumbers its modules
    if b.sql("SELECT 1 FROM phpbb_modules WHERE module_basename LIKE '%adduser%' AND module_mode = 'export'"):
        check_adduser_export(b, admin, sid)


def check_adduser_export(b: Board, admin: requests.Session, sid: str) -> None:
    """adduser's founder-only Export users to CSV and User export files pages.

    Exports with each filter, reads the saved files, downloads one through the
    ACP, checks that a non-founder admin is refused, deletes through the
    confirmation, and checks that purging the extension removes the folder
    (the extension is enabled again afterwards). Removes its probe users.
    """
    store = b.root / "store/phpbbmodders_adduser"
    modules = dict(b.sql("SELECT module_mode, module_id FROM phpbb_modules WHERE module_basename LIKE '%adduser%' "
                         "AND module_mode IN ('main', 'export', 'exports')"))
    export_url = f"{b.base}/adm/index.php?i={modules['export']}&sid={sid}"
    exports_url = f"{b.base}/adm/index.php?i={modules['exports']}&sid={sid}"
    admin_id = b.sql("SELECT user_id FROM phpbb_users WHERE username_clean = ?", (b.admin_user.lower(),))[0][0]
    group_id = str(b.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'GLOBAL_MODERATORS'")[0][0])
    saved_birthdays = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'allow_birthdays'")[0][0]
    b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'allow_birthdays'")
    b.purge_cache()

    def csv_files() -> list:
        return sorted(p.name for p in store.glob("users-*.csv")) if store.is_dir() else []

    def export(extra: dict) -> tuple:
        """Submit the export form; return (page text, new file contents)."""
        before = set(csv_files())
        action, fields = form_fields(admin.get(export_url).text, "adduser_export")
        body = post_back(admin, f"{b.base}/adm", export_url, action,
                         {**fields, "include_inactive": "0", "group": "0", "export": "Export", **extra})
        new = sorted(set(csv_files()) - before)
        return page_text(body), ((store / new[0]).read_text(encoding="utf-8-sig") if len(new) == 1 else "")

    def usernames(contents: str) -> list:
        return [line.split(",")[0] for line in contents.splitlines()[1:]]

    inactive_id = b.add_user("exportinactive", secrets.token_urlsafe(16))
    member_id = b.add_user("exportmember", secrets.token_urlsafe(16))
    try:
        b.sql("UPDATE phpbb_users SET user_type = 1 WHERE user_id = ?", (inactive_id,))
        b.sql("UPDATE phpbb_users SET user_birthday = ' 5- 3-1990' WHERE user_id = ?", (member_id,))
        b.sql("INSERT INTO phpbb_user_group (group_id, user_id, group_leader, user_pending) VALUES (?, ?, 0, 0)",
              (int(group_id), member_id))

        page = admin.get(export_url).text
        ok('id="adduser_export"' in page and "form_token" in form_fields(page, "adduser_export")[1],
           "export: the founder sees the export form with a form token")

        text, contents = export({})
        lines = contents.splitlines()
        names = usernames(contents)
        ok(contents and lines[0] == "username,email,lang,birthday" and "users." in text,
           "export: a file is saved with the CSV import's columns and the page says how many users")
        ok(b.admin_user in names and "exportmember" in names and "exportinactive" not in names,
           "export: active users and founders are in, inactive users are not")
        ok(not any("[Bot]" in n or n == "Anonymous" for n in names), "export: no bots and no anonymous user")
        ok("exportmember,exportmember@example.com,en,05-03-1990" in lines,
           "export: email, language and birthday (DD-MM-YYYY) written")
        ok(re.search(r"^users-\d{8}-\d{6}-[0-9a-f]{16}\.csv$", csv_files()[0]) and (store / "index.htm").is_file(),
           "export: file named with a random part, folder has an index.htm")

        _, contents = export({"include_inactive": "1"})
        ok("exportinactive" in usernames(contents), "export: inactive users included when asked")
        _, contents = export({"group": group_id})
        names = usernames(contents)
        ok("exportmember" in names and "exportinactive" not in names,
           "export: the group filter keeps only the group's members")
        text, contents = export({"group": "999999"})
        ok("does not exist" in text and not contents, "export: an unknown group is refused and nothing is saved")
        ok(int(b.sql("SELECT COUNT(*) FROM phpbb_log WHERE log_operation = 'LOG_ADDUSER_EXPORT_CREATED'")[0][0]) >= 3,
           "export: each export is in the admin log")

        listing = admin.get(exports_url).text
        links = [html.unescape(u) for u in re.findall(r'href="([^"]*action=download[^"]*)"', listing)]
        ok(len(links) == len(csv_files()) == 3, "export files: every saved file is listed with a download link")
        r = admin.get(f"{b.base}/adm/" + links[0].lstrip("./"))
        first = csv_files()
        ok(r.headers.get("Content-Type", "").startswith("text/csv")
           and "attachment" in r.headers.get("Content-Disposition", "")
           and re.search(r"[0-9a-f]{16}", r.headers.get("Content-Disposition", "")) is None
           and r.content in [(store / n).read_bytes() for n in first],
           "export files: download sends the file as an attachment, without the random part in its name")
        ok(b.sql("SELECT 1 FROM phpbb_log WHERE log_operation = 'LOG_ADDUSER_EXPORT_DOWNLOADED'"),
           "export files: the download is in the admin log")
        bad_hash = admin.get(re.sub(r"hash=[^&]+", "hash=0", f"{b.base}/adm/" + links[0].lstrip("./")))
        traversal = admin.get(re.sub(r"file=[^&]+", "file=..%2F..%2Fconfig.php", f"{b.base}/adm/" + links[0].lstrip("./")))
        ok(not bad_hash.headers.get("Content-Type", "").startswith("text/csv")
           and not traversal.headers.get("Content-Type", "").startswith("text/csv")
           and "dbpasswd" not in traversal.text,
           "export files: a wrong link hash or a path outside the folder sends nothing")
        # Not checked here: blocking direct web access to store/ is the web
        # server's job (.htaccess, nginx rules), and these boards run on php -S

        b.sql("UPDATE phpbb_users SET user_type = 0 WHERE user_id = ?", (admin_id,))
        try:
            main_page = admin.get(f"{b.base}/adm/index.php?i={modules['main']}&sid={sid}").text
            ok("Add users from CSV" in main_page and "Export users to CSV" not in main_page
               and "User export files" not in main_page,
               "non-founder admin: the export pages are not in the menu")
            ok("Only board founders" in page_text(admin.get(exports_url).text)
               and "Only board founders" in page_text(admin.get(export_url).text)
               and "attachment" not in admin.get(f"{b.base}/adm/" + links[0].lstrip("./")).headers.get(
                   "Content-Disposition", ""),
               "non-founder admin: the pages and the download are refused")
        finally:
            b.sql("UPDATE phpbb_users SET user_type = 3 WHERE user_id = ?", (admin_id,))

        def delete(button: dict) -> str:
            action, fields = form_fields(admin.get(exports_url).text, "adduser_exports")
            confirm = post_back(admin, f"{b.base}/adm", exports_url, action, {**fields, **button})
            action, fields = form_fields(confirm, "confirm")
            ok("cannot be undone" in page_text(confirm), "export files: deleting asks for confirmation first")
            return page_text(post_back(admin, f"{b.base}/adm", exports_url, action, {**fields, "confirm": "Yes"}))

        target = csv_files()[0]
        text = delete({"mark[]": target, "delete_marked": "Delete marked"})
        ok("1 export file was deleted" in text and target not in csv_files() and len(csv_files()) == 2,
           "export files: Delete marked removes only the marked file")
        text = delete({"delete_all": "Delete all"})
        ok("2 export files were deleted" in text and csv_files() == [], "export files: Delete all removes the rest")
        ok(int(b.sql("SELECT COUNT(*) FROM phpbb_log WHERE log_operation = 'LOG_ADDUSER_EXPORT_DELETED'")[0][0]) == 3,
           "export files: each deletion is in the admin log")
        ok("There are no export files" in page_text(admin.get(exports_url).text), "export files: empty list shown")

        export({})
        b.cli("extension:disable", "phpbbmodders/adduser")
        b.cli("extension:purge", "phpbbmodders/adduser")
        ok(not store.exists(), "purge: the export folder and its files are removed")
        b.cli("extension:enable", "phpbbmodders/adduser")
        ok(b.sql("SELECT 1 FROM phpbb_modules WHERE module_basename LIKE '%adduser%' AND module_mode = 'exports'"),
           "purge: enabling again brings the export pages back")
    finally:
        for user_id in (inactive_id, member_id):
            b.sql("DELETE FROM phpbb_user_group WHERE user_id = ?", (user_id,))
            b.sql("DELETE FROM phpbb_users WHERE user_id = ?", (user_id,))
        b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = 'allow_birthdays'", (saved_birthdays,))
        b.purge_cache()


def check_adduser_no_email(b: Board, admin: requests.Session, sid: str, page_url: str) -> None:
    """adduser with board email off: a password is required, and the account is active at once.

    Runs with admin activation on, the setting that used to send admins an
    activation notice for an account that was already active. Restores the
    settings it changes.
    """
    saved = dict(b.sql("SELECT config_name, config_value FROM phpbb_config WHERE config_name IN "
                       "('email_enable', 'require_activation')"))
    b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'email_enable'")
    b.sql("UPDATE phpbb_config SET config_value = '2' WHERE config_name = 'require_activation'")
    b.purge_cache()
    try:
        page = admin.get(page_url).text
        ok("Board email is disabled" in page and 'name="activate"' not in page,
           "email off: the page says no email is sent and offers no activation box")

        def add(name: str, password: str) -> str:
            action, fields = form_fields(admin.get(page_url).text)
            return post_back(admin, f"{b.base}/adm", page_url, action, {
                **fields, "username": name, "email": f"{name}@example.com", "new_password": password,
                "password_confirm": password, "lang": "en", "group": "0", "submit": "Submit"})

        body = add("noemailblank", "")
        ok("enter a password" in body and not b.sql("SELECT 1 FROM phpbb_users WHERE username_clean = 'noemailblank'"),
           "email off: a blank password is refused instead of generating one nobody learns")
        body = add("noemailprobe", "Probe-pw-12345")
        row = b.sql("SELECT user_id, user_type FROM phpbb_users WHERE username_clean = 'noemailprobe'")
        ok(row and str(row[0][1]) == "0" and "no email was sent" in body,
           "email off: the account is created active and the message says no email was sent")
        if row:
            notices = b.sql("SELECT 1 FROM phpbb_notifications n JOIN phpbb_notification_types t "
                            "ON t.notification_type_id = n.notification_type_id "
                            "WHERE t.notification_type_name = 'notification.type.admin_activate_user' "
                            "AND n.item_id = ?", (row[0][0],))
            ok(not notices, "email off: admins get no activation notice for the already active account")
        mid = b.sql("SELECT module_id FROM phpbb_modules WHERE module_basename LIKE '%adduser%' "
                    "AND module_mode = 'csv'")[0][0]
        csv_url = f"{b.base}/adm/index.php?i={mid}&sid={sid}"
        _, fields = form_fields(admin.get(csv_url).text, "adduser_csv")
        time.sleep(1.1)
        r = admin.post(csv_url, data={**fields, "group": "0", "preview": "1"},
                       files={"csv_file": ("users.csv", b"username,email\nnoemailcsv,noemailcsv@example.com\n",
                                           "text/csv")}).text
        ok("this row needs a password" in page_text(r) and "No rows are ready" in page_text(r),
           "email off: a CSV row without a password is skipped")
    finally:
        for name, value in saved.items():
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, name))
        b.purge_cache()


def check_adduser_default_group(b: Board, admin: requests.Session, page_url: str) -> None:
    """adduser's default-group choice: Registered users, Newly registered users or the chosen group.

    Runs with board email off and the new-member post limit on, and restores
    the settings it changes.
    """
    saved = dict(b.sql("SELECT config_name, config_value FROM phpbb_config WHERE config_name IN "
                       "('email_enable', 'new_member_post_limit', 'new_member_group_default')"))
    b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'email_enable'")
    b.sql("UPDATE phpbb_config SET config_value = '3' WHERE config_name = 'new_member_post_limit'")
    try:
        groups = dict(b.sql("SELECT group_name, group_id FROM phpbb_groups WHERE group_name IN "
                            "('REGISTERED', 'NEWLY_REGISTERED', 'GLOBAL_MODERATORS')"))

        def add(name: str, extra: dict) -> str:
            page = admin.get(page_url).text
            action, fields = form_fields(page)
            return post_back(admin, f"{b.base}/adm", page_url, action, {
                **fields, "username": name, "email": f"{name}@example.com", "new_password": "Probe-pw-12345",
                "password_confirm": "Probe-pw-12345", "lang": "en", "group": "0", "new_user": "0",
                "submit": "Submit", **extra})

        def default_of(name: str) -> str:
            row = b.sql("SELECT group_id FROM phpbb_users WHERE username_clean = ?", (name,))
            return str(row[0][0]) if row else ""

        for setting, expected in (("0", "registered"), ("1", "newly_registered")):
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = 'new_member_group_default'",
                  (setting,))
            b.purge_cache()
            page = admin.get(page_url).text
            ok(re.search(r'value="%s"[^>]*checked' % expected, page),
               f"default group starts out as {expected} when the board's NRU-default setting is {setting}")

        add("dgprobenru", {"default_group": "newly_registered"})
        new = b.sql("SELECT user_new FROM phpbb_users WHERE username_clean = 'dgprobenru'")
        ok(default_of("dgprobenru") == str(groups["NEWLY_REGISTERED"]) and new and str(new[0][0]) == "1",
           "Newly registered users as default: set, and the account marked as a new user")
        add("dgprobereg", {"default_group": "registered", "new_user": "1"})
        ok(default_of("dgprobereg") == str(groups["REGISTERED"]),
           "Registered users as default wins over the board's NRU-default setting")
        add("dgprobegrp", {"default_group": "group", "group": str(groups["GLOBAL_MODERATORS"])})
        ok(default_of("dgprobegrp") == str(groups["GLOBAL_MODERATORS"]), "the chosen group as default")
        r = add("dgprobenone", {"default_group": "group"})
        ok("Choose a group above" in page_text(r) and not default_of("dgprobenone"),
           "the chosen group as default without a group is refused")
    finally:
        ids = [str(row[0]) for row in b.sql("SELECT user_id FROM phpbb_users WHERE username_clean LIKE 'dgprobe%'")]
        if ids:
            b.sql(f"DELETE FROM phpbb_user_group WHERE user_id IN ({','.join(ids)})")
            b.sql(f"DELETE FROM phpbb_users WHERE user_id IN ({','.join(ids)})")
        for name, value in saved.items():
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, name))
        b.purge_cache()


def check_adduser_admin_copy(b: Board, admin: requests.Session, sid: str) -> None:
    """adduser's administrator copy of welcome emails, through the CSV page.

    Board email goes to phpBB's queue (email_package_size on), so nothing is
    sent and the queued emails can be read from the queue file, which is
    emptied first and restored afterwards.
    """
    registration = admin.get(f"{b.base}/adm/index.php?i=acp_board&mode=registration&sid={sid}").text
    ok('name="config[adduser_admin_copy]"' in registration,
       "admin copy setting shown in ACP > Board settings > User registration settings")
    queue = b.root / "cache" / "production" / "queue.php"
    if not queue.parent.is_dir():
        queue = b.root / "cache" / "queue.php"
    saved_queue = queue.read_bytes() if queue.exists() else None
    saved = dict(b.sql("SELECT config_name, config_value FROM phpbb_config WHERE config_name IN "
                       "('email_enable', 'email_package_size', 'require_activation', 'adduser_admin_copy')"))
    b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'email_enable'")
    b.sql("UPDATE phpbb_config SET config_value = '20' WHERE config_name = 'email_package_size'")
    b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'require_activation'")
    admin_email = b.sql("SELECT user_email FROM phpbb_users WHERE username_clean = 'admin'")[0][0]
    mid = b.sql("SELECT module_id FROM phpbb_modules WHERE module_basename LIKE '%adduser%' AND module_mode = 'csv'")[0][0]
    url = f"{b.base}/adm/index.php?i={mid}&sid={sid}"

    def create(rows: str) -> str:
        queue.unlink(missing_ok=True)
        _, fields = form_fields(admin.get(url).text, "adduser_csv")
        time.sleep(1.1)
        r = admin.post(url, data={**fields, "group": "0", "preview": "1"},
                       files={"csv_file": ("users.csv", ("username,email\n" + rows).encode(), "text/csv")}).text
        _, create_fields = form_fields(r, "adduser_csv_create")
        time.sleep(1.1)
        admin.post(url, data={**create_fields, "create": "1"})
        return queue.read_text(errors="replace") if queue.exists() else ""

    try:
        for value, label in (("0", "off"), ("1", "on")):
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = 'adduser_admin_copy'", (value,))
            b.purge_cache()
            n = 2 if value == "1" else 1
            rows = "".join(f"copyprobe{label}{i},copyprobe{label}{i}@example.com\n" for i in range(n))
            text = create(rows)
            copies = text.count("Accounts created on")
            if value == "0":
                ok("copyprobeoff0@example.com" in text and copies == 0,
                   "admin copy off: the welcome email is queued, no copy")
                continue
            ok(copies == 1 and admin_email in text, "admin copy on: one copy for the whole file, to the admin")
            body = re.search(r"This is your copy.*?not included in this copy", text, re.S)
            ok(body and "copyprobeon0" in body.group(0) and "copyprobeon1" in body.group(0),
               "admin copy lists every created account")
            ok(body and "reset_password" not in body.group(0) and "mode=activate" not in body.group(0),
               "admin copy has no set-password or activation link")
    finally:
        ids = [str(row[0]) for row in b.sql("SELECT user_id FROM phpbb_users WHERE username_clean LIKE 'copyprobe%'")]
        if ids:
            b.sql(f"DELETE FROM phpbb_user_group WHERE user_id IN ({','.join(ids)})")
            b.sql(f"DELETE FROM phpbb_users WHERE user_id IN ({','.join(ids)})")
        for name, value in saved.items():
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, name))
        queue.unlink(missing_ok=True)
        if saved_queue is not None:
            queue.write_bytes(saved_queue)
        b.purge_cache()


def page_text(html: str) -> str:
    """Visible text of a page, whitespace collapsed, for matching messages."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def check_adduser_csv(b: Board, admin: requests.Session, sid: str) -> None:
    """adduser's "Add users from CSV" page: upload, check rows, create, summary.

    Runs with board email off (no mail is sent) and restores the settings it
    changes. The 50-row run guards against PHP's time limit: hashing each
    password with phpBB's default algorithm is slow on purpose.
    """
    saved = dict(b.sql("SELECT config_name, config_value FROM phpbb_config WHERE config_name IN "
                       "('email_enable', 'require_activation', 'allow_birthdays')"))
    b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name IN ('email_enable', 'require_activation')")
    b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'allow_birthdays'")
    b.purge_cache()
    try:
        mid = b.sql("SELECT module_id FROM phpbb_modules WHERE module_basename LIKE '%adduser%' "
                    "AND module_mode = 'csv'")[0][0]
        url = f"{b.base}/adm/index.php?i={mid}&sid={sid}"
        page = admin.get(url).text
        _, fields = form_fields(page, "adduser_csv")
        ok('enctype="multipart/form-data"' in page and "form_token" in fields,
           "CSV upload form takes a file and carries a form token")

        def upload(content: bytes, extra: dict = None) -> str:
            time.sleep(1.1)
            data = {**fields, "group": "0", "preview": "1", **(extra or {})}
            return admin.post(url, data=data, files={"csv_file": ("users.csv", content, "text/csv")}).text

        def confirm(data: dict) -> str:
            time.sleep(1.1)
            return admin.post(url, data={**data, "create": "1"}).text

        def count_csv_users() -> int:
            return int(b.sql("SELECT COUNT(*) FROM phpbb_users WHERE username_clean LIKE 'csvprobe%' "
                             "OR username_clean LIKE '%csvprobex%'")[0][0])

        r = upload(b"username,email,<b>phone</b>\n")
        ok("&lt;b&gt;phone" in r and "<b>phone</b>" not in r,
           "CSV: an unknown column is reported, its name escaped")
        time.sleep(1.1)
        ok("Choose a CSV file" in page_text(admin.post(url, data={**fields, "preview": "1"}).text),
           "CSV: a missing file is reported")

        group_id = str(b.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'GLOBAL_MODERATORS'")[0][0])
        csv = ("\ufeffUsername;Email;Password;Lang;Birthday\r\n"
               "csvprobea;csvprobea@example.com;Probe-pass-123;en;05-03-1990\r\n"
               "csvprobeb;csvprobeb@example.com;Probe-pass-123;;\r\n"
               "csvprobeb;csvprobeb2@example.com;;;\r\n"
               "csvprobec;not-an-email;;;\r\n"
               "admin;csvprobeadmin@example.com;;;\r\n"
               "csvprobed;csvprobed@example.com;;;1990-03-05\r\n"
               "csvprobee;csvprobee@example.com;;xx;\r\n"
               ";;;;\r\n"
               "<i>csvprobex</i>;csvprobex@example.com;Probe-pass-123;;\r\n").encode()
        log_before = int(b.sql("SELECT COUNT(*) FROM phpbb_log WHERE log_operation = 'LOG_USER_ADDED'")[0][0])
        r = upload(csv, {"group": group_id, "group_default": "1", "default_group": "group"})
        t = page_text(r)
        ok("3 rows are ready" in t and "5 rows are skipped" in t,
           "CSV check page: 3 rows ready, 5 skipped (semicolons, byte order mark, header in title case)")
        ok("The same username is on row 3" in t, "CSV check page: duplicate username in the file reported")
        ok("DD-MM-YYYY" in t and "The language you specified is not valid" in t,
           "CSV check page: wrong birthday format and unknown language reported")
        ok("&lt;i&gt;csvprobex&lt;/i&gt;" in r and "<i>csvprobex</i>" not in r,
           "CSV check page: markup in a username is escaped")
        ok("Probe-pass-123" not in r, "CSV check page: no plaintext password in the page")
        ok(count_csv_users() == 0, "CSV: checking creates nothing")

        _, create = form_fields(r, "adduser_csv_create")
        bad = confirm({**create, "csv_hash": "0" * 64})
        ok("were changed or are incomplete" in page_text(bad) and count_csv_users() == 0,
           "CSV: a tampered payload is refused and creates nothing")
        t = page_text(confirm(create))
        ok("3 accounts were created" in t and "5 rows are skipped" in t, "CSV summary: 3 created, 5 skipped")
        ok(count_csv_users() == 3, "CSV: exactly the 3 ready accounts exist")
        alice = b.sql("SELECT user_id, user_birthday, group_id FROM phpbb_users WHERE username_clean = 'csvprobea'")
        ok(alice and alice[0][1].replace(" ", "") == "5-3-1990" and str(alice[0][2]) == group_id,
           "CSV: birthday stored and the chosen group made the default group")
        log_after = int(b.sql("SELECT COUNT(*) FROM phpbb_log WHERE log_operation = 'LOG_USER_ADDED'")[0][0])
        ok(log_after - log_before == 3, "CSV: each created account was logged")
        ok("No accounts were created" in page_text(confirm(create)),
           "CSV: sending the same rows again creates nothing")

        def rows(n: int) -> bytes:
            return ("username,email,password\n" + "".join(
                f"csvprobebulk{i:03d},csvprobebulk{i:03d}@example.com,Probe-pass-123\n" for i in range(n))).encode()

        ok("more than 50 rows" in page_text(upload(rows(51))), "CSV: a 51-row file is refused")
        r = upload(rows(50))
        _, create = form_fields(r, "adduser_csv_create")
        ok("50 rows are ready" in page_text(r) and "50 accounts were created" in page_text(confirm(create)),
           "CSV: a full 50-row file is checked and created within PHP's time limit")
    finally:
        ids = [str(row[0]) for row in b.sql("SELECT user_id FROM phpbb_users WHERE username_clean LIKE "
                                            "'csvprobe%' OR username_clean LIKE '%csvprobex%'")]
        if ids:
            b.sql(f"DELETE FROM phpbb_user_group WHERE user_id IN ({','.join(ids)})")
            b.sql(f"DELETE FROM phpbb_users WHERE user_id IN ({','.join(ids)})")
        for name, value in saved.items():
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, name))
        b.purge_cache()


def check_stopforumspam(b: Board) -> None:
    admin = requests.Session()
    sid = b.login(admin, acp=True)
    page = f"{b.base}/adm/index.php?i=-phpbbmodders-stopforumspam-acp-stopforumspam_module&mode=settings&sid={sid}"
    settings = admin.get(page).text
    ok("board’s own Stop Forum Spam checks" in settings, "settings: the switch explains it covers the board's own checks")
    lang = b.root / "ext/phpbbmodders/stopforumspam/language/en/stopforumspam.php"
    if "'SFS_FORM'" in lang.read_text(encoding="utf-8"):
        check_stopforumspam_log_form(b, admin, sid)
    companion = b.sql("SELECT ext_active FROM phpbb_ext WHERE ext_name = 'phpbbmodders/sfscompanion'")
    if not companion or str(companion[0][0]) != "1":
        ok("SFS Companion is installed" not in settings, "settings: no SFS Companion note without SFS Companion")
        return

    ok("SFS Companion is installed" in settings, "settings: SFS Companion note shown while SFS Companion is enabled")
    # With the board's own checks off, SFS Companion must still reach Stop Forum Spam
    # through this extension's API service (a query only; nothing is reported)
    b.php("$config->set('allow_sfs', 0);", check=True)
    try:
        ok("SFS Companion is installed" in admin.get(page).text, "settings: note still shown with the switch off")
        answer = b.php("$r = $phpbb_container->get('phpbbmodders.sfscompanion.core.functions')"
                       "->check_stopforumspam('', '8.8.8.8', ''); echo json_encode($r);", check=True)
        ok('"ip":' in answer, "SFS Companion still queries Stop Forum Spam with the switch off")
    finally:
        b.php("$config->set('allow_sfs', 1);", check=True)

    if b.sql("SELECT 1 FROM phpbb_config WHERE config_name = 'sfs_queue'"):
        check_stopforumspam_queue(b, admin, page)

    out = b.cli("extension:disable", "phpbbmodders/sfscompanion")
    try:
        ok("Successfully" in out and "SFS Companion is installed" not in admin.get(page).text,
           "settings: note gone once SFS Companion is disabled")
    finally:
        b.cli("extension:enable", "phpbbmodders/sfscompanion")


def check_stopforumspam_log_form(b: Board, admin: requests.Session, sid: str) -> None:
    """Blocked attempts name their form in the log (1.7.0+): registration, guest post, and
    Contact Admin's form when that extension is enabled, phpBB's contact page otherwise (Contact
    Admin turns that page off). An entry logged before the form was added still shows correctly.

    Uses a live Stop Forum Spam answer: a@a.com is blacklisted (frequency 255).
    Bans are turned off so the board's own address is never banned; everything
    changed is put back afterwards.
    """
    names = ("sfs_log_message", "sfs_ban_ip", "sfs_fake_redirect_spammers", "sfs_threshold", "sfs_contactadmin",
             "enable_confirm", "enable_post_confirm", "email_check_mx", "email_enable", "contact_admin_form_enable",
             "flood_interval", "require_activation", "sfsc_hp_enabled", "contactadmin_method", "contactadmin_confirm")
    saved = {k: v for k, v in b.sql("SELECT config_name, config_value FROM phpbb_config WHERE "
                                     + " OR ".join("config_name = ?" for _ in names), names)}
    forum = int(b.sql("SELECT forum_id FROM phpbb_posts WHERE post_id = 1")[0][0])
    guests = int(b.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'GUESTS'")[0][0])
    guest_acl = b.sql("SELECT auth_option_id, auth_role_id, auth_setting FROM phpbb_acl_groups "
                      "WHERE group_id = ? AND forum_id = ?", (guests, forum))
    tag = secrets.token_hex(4)
    old_name = f"sfsf-old-{tag}"

    def set_config(**values: object) -> None:
        b.php("".join(f"$config->set('{k}', {json.dumps(str(v))});" for k, v in values.items()), check=True)

    def logged(name: str) -> str:
        rows = b.sql("SELECT log_data FROM phpbb_log WHERE log_operation = 'LOG_SFS_MESSAGE' AND log_data LIKE ?",
                     (f"%{name}%",))
        return rows[0][0] if rows else ""

    try:
        changes = dict(sfs_log_message=1, sfs_ban_ip=0, sfs_fake_redirect_spammers=0, sfs_threshold=5,
                       enable_confirm=0, enable_post_confirm=0, email_check_mx=0, email_enable=1,
                       contact_admin_form_enable=1, flood_interval=0, require_activation=0)
        if "sfsc_hp_enabled" in saved:
            changes["sfsc_hp_enabled"] = 0  # SFS Companion's honeypot would catch the scripted forms first
        set_config(**changes)
        opts = {name: oid for oid, name in b.sql("SELECT auth_option_id, auth_option FROM phpbb_acl_options "
                                                 "WHERE auth_option IN ('f_list', 'f_read', 'f_post', 'f_noapprove') "
                                                 "AND is_local = 1")}
        b.sql("DELETE FROM phpbb_acl_groups WHERE group_id = ? AND forum_id = ?", (guests, forum))
        for oid in opts.values():
            b.sql("INSERT INTO phpbb_acl_groups (group_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
                  "VALUES (?, ?, ?, 0, 1)", (guests, forum, oid))
        b.php("$auth->acl_clear_prefetch();", check=True)
        b.purge_cache()

        # Registration
        g = requests.Session()
        _, fields = form_fields(g.get(f"{b.base}/ucp.php?mode=register").text, "agreement")
        time.sleep(1.1)
        page = g.post(f"{b.base}/ucp.php?mode=register", data={**fields, "agreed": "I agree to these terms"}).text
        action, fields = form_fields(page, "register")
        time.sleep(6)
        page = g.post(f"{b.base}/" + action.lstrip("./"), data={
            **fields, "username": f"sfsf-reg-{tag}", "email": "a@a.com", "new_password": "Probe-pw-12345",
            "password_confirm": "Probe-pw-12345", "lang": "en", "tz": "UTC", "submit": "Submit"}).text
        ok("stopforumspam.com/removal" in page and not b.sql("SELECT 1 FROM phpbb_users WHERE username = ?",
                                                             (f"sfsf-reg-{tag}",)), "registration with a listed email is refused")
        ok("Form: Registration" in logged(f"sfsf-reg-{tag}"), "log: the blocked registration names its form")

        # Guest post
        g = requests.Session()
        url = f"{b.base}/posting.php?mode=post&f={forum}"
        action, fields = form_fields(g.get(url).text, "postform")
        page = post_back(g, b.base, url, action, {**fields, "username": f"sfsf-post-{tag}", "email": "a@a.com",
                                                   "subject": "sfs form probe", "message": "sfs form probe text",
                                                   "post": "Submit"})
        ok("stopforumspam.com/removal" in page, "a guest post with a listed email is refused")
        ok("Form: Guest post" in logged(f"sfsf-post-{tag}"), "log: the blocked guest post names its form")

        # Contact Admin's form when that extension is enabled; it turns phpBB's
        # own contact page off on every page load, so test that page otherwise
        ca = b.sql("SELECT ext_active FROM phpbb_ext WHERE ext_name = 'phpbbmodders/contactadmin'")
        if ca and str(ca[0][0]) == "1":
            set_config(sfs_contactadmin=1, contactadmin_method=2, contactadmin_confirm=0)
            b.purge_cache()
            g = requests.Session()
            url = f"{b.base}/{b.route('contactadmin')}"
            action, fields = form_fields(g.get(url).text, "postform")
            page = post_back(g, b.base, url, action, {
                **fields, "username": f"sfsf-ca-{tag}", "email": "a@a.com", "email_confirm": "a@a.com",
                "contact_subject": "sfs form probe", "message": "sfs form probe text", "submit": "Submit"})
            ok("sent successfully" not in page, "Contact Admin's form refuses a listed email")
            ok("Form: Contact Admin" in logged(f"sfsf-ca-{tag}"), "log: the blocked Contact Admin message names its form")
            # With the Contact Admin check turned off, the same message goes through
            # (on phpBB 4.0 this setting used to have no effect)
            set_config(sfs_contactadmin=0)
            b.purge_cache()
            g = requests.Session()
            action, fields = form_fields(g.get(url).text, "postform")
            page = post_back(g, b.base, url, action, {
                **fields, "username": f"sfsf-ca-off-{tag}", "email": "a@a.com", "email_confirm": "a@a.com",
                "contact_subject": "sfs form probe", "message": "sfs form probe text", "submit": "Submit"})
            ok("sent successfully" in page and not logged(f"sfsf-ca-off-{tag}"),
               "Contact Admin's form isn't checked while that setting is off")
        else:
            g = requests.Session()
            url = f"{b.base}/memberlist.php?mode=contactadmin"
            form = g.get(url).text
            action, fields = form_fields(form, "post")
            page = post_back(g, b.base, url, action, {**fields, "name": f"sfsf-contact-{tag}", "email": "a@a.com",
                                                       "subject": "sfs form probe", "message": "sfs form probe text",
                                                       "submit": "Submit"})
            ok("stopforumspam.com/removal" in page, "the contact page refuses a listed email")
            ok("Form: Contact page" in logged(f"sfsf-contact-{tag}"), "log: the blocked contact page message names its form")

        # An entry from before the form was logged: three values
        b.php(f"$phpbb_log->add('user', 1, '203.0.113.30', 'LOG_SFS_MESSAGE', false, "
              f"['reportee_id' => 1, '{old_name}', '203.0.113.30', 'old@example.com']);", check=True)
        logs = admin.get(f"{b.base}/adm/index.php?i=acp_logs&mode=users&sid={sid}").text
        ok("Form: Guest post" in logs, "ACP user log shows the form")
        entry = re.search(r"(?s)%s.*?</td>" % re.escape(old_name), logs)
        ok(entry and "Form:" not in entry.group(0) and "%4" not in entry.group(0) and "old@example.com" in entry.group(0),
           "ACP user log: an entry from before the change still shows, without a form")
    finally:
        set_config(**{k: v for k, v in saved.items()})
        b.sql("DELETE FROM phpbb_acl_groups WHERE group_id = ? AND forum_id = ?", (guests, forum))
        for oid, role, setting in guest_acl:
            b.sql("INSERT INTO phpbb_acl_groups (group_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
                  "VALUES (?, ?, ?, ?, ?)", (guests, forum, oid, role, setting))
        b.sql("DELETE FROM phpbb_log WHERE log_data LIKE ? OR log_data LIKE ?", (f"%sfsf-%-{tag}%", f"%{old_name}%"))
        b.php("$auth->acl_clear_prefetch();", check=True)
        b.purge_cache()


def check_stopforumspam_queue(b: Board, admin: requests.Session, page: str) -> None:
    """Approval queue (1.7.0+): which new posts are held, the MCP tab, and its Approve and Disapprove.

    Uses live Stop Forum Spam answers: test@test.com is listed with about 80%
    confidence, and a@a.com is blacklisted (frequency 255, 99.95%). The
    blocking threshold is raised to 99 so the guest with test@test.com gets
    past it. Everything changed is put back afterwards.
    """
    names = ("sfs_queue", "sfs_queue_confidence", "sfs_queue_down", "sfs_threshold", "sfs_log_message",
             "flood_interval", "enable_post_confirm", "email_check_mx", "sfsc_hp_enabled")
    saved = {k: v for k, v in b.sql("SELECT config_name, config_value FROM phpbb_config WHERE "
                                     + " OR ".join("config_name = ?" for _ in names), names)}
    forum = int(b.sql("SELECT forum_id FROM phpbb_posts WHERE post_id = 1")[0][0])
    guests = int(b.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'GUESTS'")[0][0])
    guest_acl = b.sql("SELECT auth_option_id, auth_role_id, auth_setting FROM phpbb_acl_groups "
                      "WHERE group_id = ? AND forum_id = ?", (guests, forum))
    tag = secrets.token_hex(4)
    new_member = f"sfsq-new-{tag}"
    old_member = f"sfsq-old-{tag}"
    password = "SfsQueue-" + secrets.token_hex(6)
    mcp_tab = f"{b.base}/mcp.php?i=-phpbbmodders-stopforumspam-mcp-queue_module&mode=queue"

    def set_config(**values: object) -> None:
        b.php("".join(f"$config->set('{k}', {json.dumps(str(v))});" for k, v in values.items()), check=True)

    def save_settings(**values: object) -> str:
        form = admin.get(page).text
        action, fields = form_fields(form, "acp_stopforumspam")
        current = dict(re.findall(r'<input[^>]*type="radio"[^>]*name="([^"]+)" value="([^"]*)"[^>]*checked', form))
        current.update(dict(re.findall(r'<input[^>]*type="(?:text|number)"[^>]*name="([^"]+)"[^>]*value="([^"]*)"', form)))
        current["sfs_ban_time"] = "0"
        return post_back(admin, f"{b.base}/adm", page, action,
                         {**fields, **current, **{k: str(v) for k, v in values.items()}, "submit": "Submit"})

    def new_post(session: requests.Session, url: str, extra: dict) -> tuple:
        subject = "sfs queue probe " + secrets.token_hex(4)
        form = session.get(url).text
        action, fields = form_fields(form, "postform")
        answer = post_back(session, b.base, url, action,
                           {**fields, "subject": subject, "message": "sfs queue probe text", "post": "Submit", **extra})
        row = b.sql("SELECT post_id, post_visibility FROM phpbb_posts WHERE post_subject = ?", (subject,))
        return (int(row[0][0]), int(row[0][1])) if row else (0, -1), answer

    def held(post_id: int) -> list:
        return b.sql("SELECT queue_reason, queue_checked, email_freq, email_conf FROM phpbb_sfs_queue "
                     "WHERE post_id = ?", (post_id,))

    try:
        # test.com has no mail server, which phpBB's own MX check would refuse first
        set_config(sfs_threshold=99, sfs_log_message=1, flood_interval=0, enable_post_confirm=0, email_check_mx=0)
        if "sfsc_hp_enabled" in saved:
            # SFS Companion's honeypot would restrict the probe members for posting by script
            set_config(sfsc_hp_enabled=0)
        b.sql("DELETE FROM phpbb_acl_groups WHERE group_id = ? AND forum_id = ?", (guests, forum))
        for option in ("f_list", "f_read", "f_post", "f_reply", "f_noapprove"):
            b.sql("INSERT INTO phpbb_acl_groups (group_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
                  "SELECT ?, ?, auth_option_id, 0, 1 FROM phpbb_acl_options WHERE auth_option = ? AND is_local = 1",
                  (guests, forum, option))
        b.php("$auth->acl_clear_prefetch();", check=True)

        guest_url = f"{b.base}/posting.php?mode=post&f={forum}"
        listed_guest = {"username": f"sfsq-guest-{tag}", "email": "test@test.com"}
        (post_id, visibility), _ = new_post(requests.Session(), guest_url, listed_guest)
        ok(post_id and visibility == 1 and not held(post_id), "queue off by default: a listed guest's post is approved")

        settings = admin.get(page).text
        ok('name="sfs_queue"' in settings and 'name="sfs_queue_confidence"' in settings
           and 'name="sfs_queue_down"' in settings, "settings: the approval queue options are shown")
        ok("confidence is too large" in save_settings(sfs_queue=1, sfs_queue_confidence=101),
           "settings: a confidence over 100 is refused")
        ok(b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'sfs_queue'")[0][0] == "0",
           "settings: nothing saved when the confidence is refused")
        save_settings(sfs_queue=1, sfs_queue_confidence=50, sfs_queue_down=0)
        ok(b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'sfs_queue'")[0][0] == "1",
           "settings: the approval queue is turned on")

        (guest_post, visibility), answer = new_post(requests.Session(), guest_url, listed_guest)
        row = held(guest_post)
        ok(guest_post and visibility == 0, "a guest with a listed email (80%) is saved unapproved")
        ok(row and row[0][0] == "score" and int(row[0][1]) == 7 and float(row[0][3]) >= 50,
           "the held guest post is recorded with its email score")
        ok(b.sql("SELECT 1 FROM phpbb_log WHERE log_operation = 'LOG_SFS_QUEUED' AND log_data LIKE ?",
                 (f"%sfsq-guest-{tag}%",)), "holding the post is logged")
        (clean_post, visibility), _ = new_post(requests.Session(), guest_url,
                                                {"username": f"sfsq-clean-{tag}", "email": f"sfsq-{tag}@example.com"})
        ok(clean_post and visibility == 1 and not held(clean_post), "a guest who isn't listed is approved")
        (blocked, _v), answer = new_post(requests.Session(), guest_url,
                                         {"username": f"sfsq-spam-{tag}", "email": "a@a.com"})
        ok(not blocked and "stopforumspam.com/removal" in answer,
           "a guest at the blocking threshold is still refused, not queued")

        new_id = b.add_user(new_member, password)
        old_id = b.add_user(old_member, password)
        b.sql("UPDATE phpbb_users SET user_email = 'a@a.com', user_new = 1 WHERE user_id = ?", (new_id,))
        b.sql("UPDATE phpbb_users SET user_email = 'a@a.com', user_new = 0 WHERE user_id = ?", (old_id,))
        # 100% can't be reached (a@a.com is 99.95%), so only the blocking threshold can hold the member
        set_config(sfs_queue_confidence=100)
        member = requests.Session()
        b.login(member, new_member, password)
        member_url = f"{b.base}/posting.php?mode=post&f={forum}"
        (member_post, visibility), answer = new_post(member, member_url, {})
        ok(member_post and visibility == 0 and held(member_post),
           "a newly registered member at the blocking threshold is held, not refused")
        cache_name = "_sfs_queue_" + hashlib.sha256(f"{new_member.lower()}\n127.0.0.1\na@a.com".encode()).hexdigest()
        ok(b.php(f"echo is_array($phpbb_container->get('cache.driver')->get('{cache_name}')) ? 'yes' : 'no';").strip()
           .endswith("yes"), "the member's answer is cached under a hashed name")
        reply_url = f"{b.base}/posting.php?mode=reply&t=" + str(b.sql("SELECT topic_id FROM phpbb_posts WHERE post_id = 1")[0][0])
        (reply_post, visibility), _ = new_post(member, reply_url, {})
        ok(reply_post and visibility == 0 and held(reply_post), "the member's reply is held too")
        established = requests.Session()
        b.login(established, old_member, password)
        (old_post, visibility), _ = new_post(established, member_url, {})
        ok(old_post and visibility == 1 and not held(old_post), "an established member isn't checked")
        set_config(sfs_queue_confidence=50)

        tab = admin.get(mcp_tab).text
        ok("Held posts" in tab and f"sfsq-guest-{tag}" in tab and new_member in tab,
           "MCP tab lists the held posts")
        ok("80% confidence" in tab or "confidence, frequency" in tab, "MCP tab shows the scores")
        ok("test@test.com" not in tab and "a@a.com" not in tab, "MCP tab never shows email addresses")
        ok("Stop Forum Spam" in admin.get(f"{b.base}/mcp.php").text, "the MCP has a Stop Forum Spam tab")
        ok("Held posts" not in member.get(mcp_tab).text, "a member can't open the tab")

        # Approve the guest post from the tab, through phpBB's own confirm screen
        confirm = admin.post(mcp_tab, data={"action[approve]": "Approve", "post_id_list[]": [guest_post]}).text
        action, fields = form_fields(confirm, "confirm")
        ok("confirm_uid" in fields or "confirm_token" in fields, "Approve asks for confirmation")
        post_back(admin, b.base, mcp_tab, action, {**fields, "confirm": "Yes"})
        ok(int(b.sql("SELECT post_visibility FROM phpbb_posts WHERE post_id = ?", (guest_post,))[0][0]) == 1
           and not held(guest_post), "Approve approves the post and takes it off the list")

        # Disapprove the member's first post, with a reason
        confirm = admin.post(mcp_tab, data={"action[disapprove]": "Disapprove", "post_id_list[]": [member_post]}).text
        action, fields = form_fields(confirm, "confirm")
        reasons = re.findall(r'<option value="(\d+)"[^>]*>([^<]+)</option>', confirm)
        reason = next((rid for rid, text in reasons if "other" not in text.lower()), reasons[0][0] if reasons else "1")
        post_back(admin, b.base, mcp_tab, action, {**fields, "reason_id": reason, "confirm": "Yes"})
        ok(not b.sql("SELECT 1 FROM phpbb_posts WHERE post_id = ?", (member_post,)) and not held(member_post),
           "Disapprove removes the post and takes it off the list")

        # Deleting a held post some other way also takes it off the list
        b.php(f"include_once($phpbb_root_path . 'includes/functions_admin.php'); delete_posts('post_id', [{reply_post}]);",
              check=True)
        ok(not held(reply_post), "deleting a held post takes it off the list")

        set_config(sfs_queue=0)
        ok("Held posts" not in admin.get(mcp_tab).text, "the tab is gone with the queue off")
    finally:
        set_config(**saved)
        b.sql("DELETE FROM phpbb_acl_groups WHERE group_id = ? AND forum_id = ?", (guests, forum))
        for option_id, role_id, setting in guest_acl:
            b.sql("INSERT INTO phpbb_acl_groups (group_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
                  "VALUES (?, ?, ?, ?, ?)", (guests, forum, option_id, role_id, setting))
        probe_posts = [int(r[0]) for r in b.sql("SELECT post_id FROM phpbb_posts WHERE post_subject LIKE 'sfs queue probe %'")]
        if probe_posts:
            b.php("include_once($phpbb_root_path . 'includes/functions_admin.php');"
                  f"delete_posts('post_id', [{', '.join(map(str, probe_posts))}]);", check=True)
        for name in (new_member, old_member):
            b.php("include_once($phpbb_root_path . 'includes/functions_user.php');"
                  f"$id = (int) $db->sql_fetchfield('user_id', false, $db->sql_query(\"SELECT user_id FROM \" . USERS_TABLE . \" WHERE username = '{name}'\"));"
                  "if ($id) { user_delete('remove', $id); }")
        b.sql("DELETE FROM phpbb_log WHERE log_data LIKE ?", (f"%sfsq-%-{tag}%",))
        b.php("$auth->acl_clear_prefetch();", check=True)


def check_sfscompanion(b: Board) -> None:
    # Log entries in the shape rmcgirr83/stopforumspam writes them, plus one
    # unrelated admin entry that neither log page may show.
    b.php("$phpbb_log->add('user', 2, '203.0.113.9', 'LOG_SFS_MESSAGE', false, "
          "['reportee_id' => 2, 'probe-spammer', '203.0.113.9', 'probe-spammer@example.com']);"
          "$phpbb_log->add('admin', 2, '198.51.100.7', 'LOG_SFS_DOWN', false, ['probe-down@example.com']);"
          "$phpbb_log->add('admin', 2, '198.51.100.8', 'LOG_CONFIG_SETTINGS');")
    admin = requests.Session()
    sid = b.login(admin, acp=True)
    page = f"{b.base}/adm/index.php?i=-phpbbmodders-sfscompanion-acp-main_module&sid={sid}&mode="

    blocks = admin.get(page + "blocks").text
    ok("probe-spammer" in blocks, "Spam blocks page lists the blocked registration")
    ok("was down" not in blocks and "Altered board settings" not in blocks, "Spam blocks page shows nothing else")
    errors = admin.get(page + "errors").text
    ok("was down" in errors, "SFS errors page lists the outage")
    ok("probe-spammer" not in errors and "Altered board settings" not in errors, "SFS errors page shows nothing else")
    ok("probe-spammer" in admin.get(page + "blocks&isearch=203.0.113.*").text
       and "probe-spammer" not in admin.get(page + "blocks&isearch=192.0.2.*").text, "IP search filters the list")
    held_ops = b.php("echo implode(',', \\phpbbmodders\\sfscompanion\\event\\listener::SFS_BLOCK_OPS);")
    if "LOG_SFS_QUEUED" in held_ops:
        # Stop Forum Spam 1.7.0's held posts are listed with the blocks
        b.php("$phpbb_log->add('user', 2, '203.0.113.10', 'LOG_SFS_QUEUED', false, "
              "['reportee_id' => 2, 'probe-held', '203.0.113.10', 'probe-held@example.com', '80']);")
        ok("probe-held" in admin.get(page + "blocks").text and "probe-held" not in admin.get(page + "errors").text,
           "Spam blocks page lists posts held for approval")

    action, fields = form_fields(blocks, "sfs_log")
    body = post_back(admin, f"{b.base}/adm", page + "blocks", action, {**fields, "delall": "Delete all"})
    action, fields = form_fields(body, "confirm")
    # phpBB 3.3.20 replaced confirm_uid with a signed confirm_token
    ok("confirm_uid" in fields or "confirm_token" in fields, "Delete all asks for confirmation")
    post_back(admin, f"{b.base}/adm", page + "blocks", action, {**fields, "delall": "1", "confirm": "Yes"})
    ops = [r[0] for r in b.sql("SELECT log_operation FROM phpbb_log")]
    ok("LOG_SFS_MESSAGE" not in ops and "LOG_SFS_DOWN" in ops and "LOG_CONFIG_SETTINGS" in ops,
       "Delete all removed only the spam block entries")
    ok("LOG_CLEAR_SFS_BLOCKS" in ops, "the deletion was logged")

    # Clearing the honeypot trip log, logged through phpBB's log service (add_log() is gone in phpBB 4.0)
    # Every TEXT column is given a value: MySQL's strict mode has no default for them
    b.sql("INSERT INTO phpbb_sfsc_honeypot_trips (trip_time, trip_form, trip_reason, username, user_ip, excerpt) "
          "VALUES (?, 'register', 'field', 'probe-trip', '192.0.2.44', '')", (int(time.time()),))
    trips_page = page + "honeypot_trips"
    action, fields = form_fields(admin.get(trips_page).text, "sfs_honeypot_trips")
    body = post_back(admin, f"{b.base}/adm", trips_page, action, {**fields, "delall": "Delete all"})
    action, fields = form_fields(body, "confirm")
    post_back(admin, f"{b.base}/adm", trips_page, action, {**fields, "delall": "1", "confirm": "Yes"})
    ok(b.sql("SELECT COUNT(*) FROM phpbb_sfsc_honeypot_trips") == [("0",)] or
       b.sql("SELECT COUNT(*) FROM phpbb_sfsc_honeypot_trips") == [(0,)], "honeypot trips: Delete all emptied the log")
    ok(b.sql("SELECT COUNT(*) FROM phpbb_log WHERE log_operation = 'LOG_SFSC_HP_TRIPS_CLEARED'") in ([("1",)], [(1,)]),
       "honeypot trips: the deletion was logged")

    # Ban and delete a confirmed spammer (no report is sent to Stop Forum Spam)
    spam_id = b.add_user("sfsprobespam", secrets.token_urlsafe(12))
    out = b.php(f"var_dump($phpbb_container->get('phpbbmodders.sfscompanion.core.functions')"
                f"->ban_and_delete({spam_id}, 'sfsprobespam', '192.0.2.45', 'sfsprobespam@example.com'));", check=True)
    ok("bool(true)" in out and not b.sql("SELECT user_id FROM phpbb_users WHERE user_id = ?", (spam_id,)),
       "ban and delete removed the account")
    ok(b.sql("SELECT COUNT(*) FROM phpbb_log WHERE log_operation = 'LOG_USER_DELETED' AND log_data LIKE ?",
             ("%sfsprobespam%",)) in ([("1",)], [(1,)]), "ban and delete was logged")
    check_sfscompanion_bans(b, admin, page)

    settings = page + "settings"
    action, fields = form_fields(admin.get(settings).text, "acp_sfs_settings")
    post_back(admin, f"{b.base}/adm", settings, action, {**fields, "sfsc_expire_days": "7", "submit": "Submit"})
    ok(b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'sfsc_expire_days'") == [("7",)],
       "settings: log prune interval saved")

    ok("sfs-companion/finder" in admin.get(f"{b.base}/memberlist.php?mode=viewprofile&u=2").text,
       "admin sees the 'Check via StopForumSpam' link on a profile")
    member_pw = secrets.token_urlsafe(12)
    b.add_user("sfsmember", member_pw)
    member = requests.Session()
    b.login(member, "sfsmember", member_pw)
    profile = member.get(f"{b.base}/memberlist.php?mode=viewprofile&u=2").text
    ok("sfsmember" in profile and "sfs-companion/finder" not in profile,
       "a signed-in member without m_chk_sfs doesn't see the link")
    ok("not authorised" in member.get(f"{b.base}/app.php/sfs-companion/finder?u=2").text,
       "a member without m_chk_sfs can't open the lookup page")

    # The IP lookups arrived in SFS Companion 1.2.0
    if b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'sfsc_lookup_cache_ttl'"):
        check_sfscompanion_lookups(b, admin, page)
    # The Who is online lookup arrived later in 1.2.0
    if b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'sfsc_lookup_overlay'"):
        check_sfscompanion_viewonline(b, admin, page)
    # The MCP lookup panel and its permission arrived last in 1.2.0
    if b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'sfsc_lookup_sfs_email'"):
        check_sfscompanion_mcp(b, admin, page)
        check_sfscompanion_mcpipinfo_copy(b)
        check_sfscompanion_mark_all(b, admin, page)
    # The login honeypot and staff-only PMs for restricted accounts need phpBB 3.3.20
    if b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'sfsc_hp_check_login'"):
        check_sfscompanion_login_honeypot(b, admin, page)
        check_sfscompanion_restricted_pm(b)


def sfsc_config(b: Board, names: tuple) -> dict:
    """Return the current values of the given config settings."""
    return {k: v for k, v in b.sql("SELECT config_name, config_value FROM phpbb_config WHERE "
                                   + " OR ".join("config_name = ?" for _ in names), names)}


def sfsc_set_config(b: Board, **values: object) -> None:
    b.php("".join(f"$config->set('{k}', {json.dumps(str(v))});" for k, v in values.items()), check=True)


def check_sfscompanion_login_honeypot(b: Board, admin: requests.Session, page: str) -> None:
    """Login honeypot (1.2.0, phpBB 3.3.20+): a filled-in decoy field refuses the login and logs a
    "login" trip without restricting the account; the minimum time isn't checked; the setting
    turns it off. Automatic bans are off meanwhile, so the board's own address is never banned."""
    names = ("sfsc_hp_enabled", "sfsc_hp_check_login", "sfsc_hp_min_seconds", "sfsc_hp_ban_threshold")
    saved = sfsc_config(b, names)
    tag = secrets.token_hex(3)
    name, password = f"sfsclogin{tag}", secrets.token_urlsafe(12)
    user_id = b.add_user(name, password)

    def attempt(decoy: str) -> bool:
        """Log in through the login page; return whether the session is now the member's."""
        session = requests.Session()
        url = f"{b.base}/ucp.php?mode=login"
        form = session.get(url).text
        fields = dict(re.findall(r'name="(form_token|creation_time|sid|redirect)" value="([^"]*)"', form))
        time.sleep(1.1)  # phpBB's own minimum form time
        session.post(url, data={**fields, "username": name, "password": password, "login": "Login",
                                "hp_website": decoy, "hp_phone": ""})
        sid = next((c.value for c in session.cookies if c.name.endswith("_sid")), "")
        row = b.sql("SELECT session_user_id FROM phpbb_sessions WHERE session_id = ?", (sid,))
        return bool(row) and int(row[0][0]) == user_id

    try:
        # A minimum time far above the second the form takes proves it isn't checked on login
        sfsc_set_config(b, sfsc_hp_enabled=1, sfsc_hp_check_login=1, sfsc_hp_min_seconds=60, sfsc_hp_ban_threshold=0)
        b.purge_cache()
        ok('name="hp_website"' in requests.get(f"{b.base}/ucp.php?mode=login").text,
           "login form carries the hidden honeypot fields")
        ok(attempt(""), "login: an ordinary login works, however quick (no time check)")
        ok(not attempt("http://spam.example/"), "login: a filled-in hidden field refuses the login")
        trip = b.sql("SELECT trip_reason, user_id FROM phpbb_sfsc_honeypot_trips WHERE trip_form = 'login' AND username = ?",
                     (name,))
        ok(trip and trip[0][0] == "field" and int(trip[0][1]) == 1, "login: the trip is logged as a login, with no account")
        ok(not b.sql("SELECT 1 FROM phpbb_user_group ug, phpbb_groups g WHERE ug.group_id = g.group_id "
                     "AND g.group_name = 'SFSC_HONEYPOT_RESTRICTED' AND ug.user_id = ?", (user_id,)),
           "login: the account named isn't restricted")
        ok("Login" in admin.get(page + "honeypot_trips").text, "honeypot trips: the login trip is listed")
        ok("sfsc_hp_check_login" in admin.get(page + "honeypot").text, "honeypot settings: the login setting is shown")
        sfsc_set_config(b, sfsc_hp_check_login=0)
        ok(attempt("http://spam.example/"), "login: with the login check off, the hidden field is ignored")
    finally:
        sfsc_set_config(b, **saved)
        b.sql("DELETE FROM phpbb_sfsc_honeypot_trips WHERE username = ?", (name,))
        b.purge_cache()


def check_sfscompanion_restricted_pm(b: Board) -> None:
    """Restricted accounts PM staff only (1.2.0, phpBB 3.3.20+): administrators, forum moderators
    and a group of only staff get the message; a regular member and a mixed group don't. An
    account that isn't restricted can still PM anyone."""
    names = ("sfsc_hp_enabled", "sfsc_hp_min_seconds", "sfsc_hp_ban_threshold")
    saved = sfsc_config(b, names)
    receive = b.sql("SELECT group_id, group_receive_pm FROM phpbb_groups WHERE group_name IN ('ADMINISTRATORS', 'REGISTERED')")
    tag = secrets.token_hex(3)
    pw = {k: secrets.token_urlsafe(12) for k in ("restricted", "member", "modr", "free")}
    ids = {k: b.add_user(f"sfscpm{k}{tag}", pw[k]) for k in pw}
    restricted_group = int(b.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'SFSC_HONEYPOT_RESTRICTED'")[0][0])
    admins_group = int(b.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'ADMINISTRATORS'")[0][0])
    registered_group = int(b.sql("SELECT group_id FROM phpbb_groups WHERE group_name = 'REGISTERED'")[0][0])
    forum = int(b.sql("SELECT forum_id FROM phpbb_posts WHERE post_id = 1")[0][0])
    option = {n: int(b.sql("SELECT auth_option_id FROM phpbb_acl_options WHERE auth_option = ? AND is_local = 1", (n,))[0][0])
              for n in ("m_", "m_approve")}

    def send(who: str, recipients: dict) -> bool:
        """Send a PM from one of the probe accounts; return whether it was stored."""
        session = requests.Session()
        b.login(session, f"sfscpm{who}{tag}", pw[who])
        url = f"{b.base}/ucp.php?i=pm&mode=compose"
        action, fields = form_fields(session.get(url).text, "postform")
        subject = "sfsc pm probe " + secrets.token_hex(4)
        answer = post_back(session, b.base, url, action, {**fields, **recipients, "subject": subject,
                                                           "message": "sfsc pm probe text", "post": "Submit"})
        sent = bool(b.sql("SELECT 1 FROM phpbb_privmsgs WHERE message_subject = ?", (subject,)))
        if not sent:
            send.last_answer = answer
        return sent

    try:
        sfsc_set_config(b, sfsc_hp_enabled=1, sfsc_hp_min_seconds=0, sfsc_hp_ban_threshold=0)
        b.sql("INSERT INTO phpbb_user_group (group_id, user_id, group_leader, user_pending) VALUES (?, ?, 0, 0)",
              (restricted_group, ids["restricted"]))
        for name in ("m_", "m_approve"):
            b.sql("INSERT INTO phpbb_acl_users (user_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
                  "VALUES (?, ?, ?, 0, 1)", (ids["modr"], forum, option[name]))
        # phpBB itself drops a group recipient unless the group can receive messages
        b.sql("UPDATE phpbb_groups SET group_receive_pm = 1 WHERE group_name IN ('ADMINISTRATORS', 'REGISTERED')")
        b.sql("UPDATE phpbb_users SET user_permissions = ''")
        b.purge_cache()

        ok(not send("restricted", {f"address_list[u][{ids['member']}]": "to"})
           and "only send private messages to the board" in getattr(send, "last_answer", ""),
           "restricted PM: refused to a regular member, saying why")
        ok(send("restricted", {"address_list[u][2]": "to"}), "restricted PM: an administrator gets it")
        ok(send("restricted", {f"address_list[u][{ids['modr']}]": "to"}), "restricted PM: a forum moderator gets it")
        ok(not send("restricted", {"address_list[u][2]": "to", f"address_list[u][{ids['member']}]": "to"}),
           "restricted PM: refused when one of several recipients isn't staff")
        ok(send("restricted", {f"address_list[g][{admins_group}]": "to"}),
           "restricted PM: a group of only staff (Administrators) gets it")
        ok(not send("restricted", {f"address_list[g][{registered_group}]": "to"})
           and "only send private messages to the board" in getattr(send, "last_answer", ""),
           "restricted PM: refused to a group with regular members (Registered users)")
        ok(send("free", {f"address_list[u][{ids['member']}]": "to"}),
           "an account that isn't restricted can still PM a regular member")
    finally:
        sfsc_set_config(b, **saved)
        b.sql("DELETE FROM phpbb_user_group WHERE group_id = ? AND user_id = ?", (restricted_group, ids["restricted"]))
        b.sql("DELETE FROM phpbb_acl_users WHERE user_id = ?", (ids["modr"],))
        for group_id, value in receive:
            b.sql("UPDATE phpbb_groups SET group_receive_pm = ? WHERE group_id = ?", (value, group_id))
        b.sql("UPDATE phpbb_users SET user_permissions = ''")
        b.purge_cache()


def sfsc_ip_bans(b: Board, ip: str) -> list:
    """Return (reason, reason shown) of the bans on an IP, from phpBB 4.0's bans table or 3.3's banlist."""
    if b.php("echo defined('BANS_TABLE') ? 'yes' : 'no';").strip().endswith("yes"):
        return b.sql("SELECT ban_reason, ban_reason_display FROM phpbb_bans WHERE ban_mode = 'ip' AND ban_item = ?", (ip,))
    return b.sql("SELECT ban_reason, ban_give_reason FROM phpbb_banlist WHERE ban_ip = ?", (ip,))


def check_sfscompanion_bans(b: Board, admin: requests.Session, page: str) -> None:
    """Bans on phpBB 3.3 and 4.0 (4.0 replaced the banlist table and dropped an argument of
    user_ban()): ban and delete's IP ban carries the "Spam" reason; enough honeypot trips from one
    IP ban it with the automatic-ban reason; the honeypot settings page counts and deletes those
    bans and leaves others alone. Trips come from documentation addresses, never the board's own."""
    spam_ip, trip_ip = "192.0.2.45", "192.0.2.77"
    ok(sfsc_ip_bans(b, spam_ip) == [("Spam", "Spam")], "ban and delete: the IP ban has the Spam reason")

    names = ("sfsc_hp_enabled", "sfsc_hp_ban_threshold", "sfsc_hp_ban_window_hours", "sfsc_hp_ban_days",
             "sfsc_hp_ban_match", "sfsc_hp_ban_all_reasons")
    saved = {k: v for k, v in b.sql("SELECT config_name, config_value FROM phpbb_config WHERE "
                                     + " OR ".join("config_name = ?" for _ in names), names)}
    settings_url = page + "honeypot"
    try:
        b.php("$config->set('sfsc_hp_enabled', 1); $config->set('sfsc_hp_ban_threshold', 2);"
              "$config->set('sfsc_hp_ban_window_hours', 24); $config->set('sfsc_hp_ban_days', 1);"
              "$config->set('sfsc_hp_ban_match', 0); $config->set('sfsc_hp_ban_all_reasons', 0);", check=True)
        # Two hidden-field trips from the same documentation address, through the listener's own logging
        out = b.php(f"$user->ip = '{trip_ip}';"
                    "$listener = $phpbb_container->get('phpbbmodders.sfscompanion.honeypot_listener');"
                    "$log = new ReflectionMethod($listener, 'log_trip'); $log->setAccessible(true);"
                    "for ($i = 0; $i < 2; $i++) { $log->invoke($listener, 'register', 'field', ANONYMOUS, "
                    "'sfscbanprobe', 'sfscbanprobe@example.com', '', ''); } echo 'logged';", check=True)
        ok("logged" in out and sfsc_ip_bans(b, trip_ip) == [("SFS Companion honeypot auto-ban", "")],
           "honeypot: enough trips from one IP ban it, with the automatic-ban reason and no reason shown")

        settings = admin.get(settings_url).text
        count = re.search(r"Active automatic bans:\s*<strong>(\d+)</strong>", settings)
        ok(count and count.group(1) == "1", "honeypot settings: the page loads and counts the automatic ban")
        action, fields = form_fields(settings, "acp_sfs_honeypot")
        body = post_back(admin, f"{b.base}/adm", settings_url, action, {**fields, "delete_auto_bans": "Delete"})
        action, fields = form_fields(body, "confirm")
        post_back(admin, f"{b.base}/adm", settings_url, action, {**fields, "delete_auto_bans": "1", "confirm": "Yes"})
        ok(not sfsc_ip_bans(b, trip_ip) and sfsc_ip_bans(b, spam_ip),
           "honeypot settings: Delete automatic bans removed only the honeypot's ban")
    finally:
        b.php("".join(f"$config->set('{k}', {json.dumps(v)});" for k, v in saved.items()), check=True)
        b.sql("DELETE FROM phpbb_sfsc_honeypot_trips WHERE username = 'sfscbanprobe'")
        b.php(f"if (!function_exists('user_unban')) include($phpbb_root_path . 'includes/functions_user.php');"
              f"$table = defined('BANS_TABLE') ? BANS_TABLE : BANLIST_TABLE;"
              f"$col = defined('BANS_TABLE') ? 'ban_item' : 'ban_ip';"
              f"$r = $db->sql_query('SELECT ban_id FROM ' . $table . ' WHERE ' . $db->sql_in_set($col, ['{spam_ip}', '{trip_ip}']));"
              f"$ids = array_column($db->sql_fetchrowset($r), 'ban_id'); if ($ids) user_unban('ip', $ids);", check=True)
        b.purge_cache()


# Every field of SFS Companion's IP lookups form at its default; form_fields() only returns hidden fields,
# and a radio button left out of a post is saved as "No"
SFSC_LOOKUP_FORM = {"sfsc_lookup_whois": "1", "sfsc_lookup_hostname": "1", "sfsc_lookup_location": "1",
                    "sfsc_lookup_tor": "1", "sfsc_lookup_sfs_ip": "1", "sfsc_lookup_sfs_email": "0", "sfsc_lookup_vpn": "0",
                    "sfsc_lookup_location_key": "", "sfsc_lookup_vpn_key": "", "sfsc_lookup_cache_ttl": "60",
                    "sfsc_lookup_tor_ttl": "30", "sfsc_lookup_overlay": "1", "sfsc_lookup_map": "0",
                    "submit": "Submit"}


def check_sfscompanion_viewonline(b: Board, admin: requests.Session, page: str) -> None:
    """The Who is online Whois link opens SFS Companion's IP lookup, in the overlay or as a popup (1.2.0+).

    A member's session is moved to 8.8.8.8 (Google's public DNS), so the lookup really asks the registries,
    ip-api.com and Stop Forum Spam; only stable facts are checked. Restores the overlay and map settings.
    """
    def config(name: str) -> str:
        rows = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = ?", (name,))
        return str(rows[0][0]) if rows else ""

    start = {name: config(name) for name in ("sfsc_lookup_overlay", "sfsc_lookup_map")}
    member_pw = secrets.token_urlsafe(12)
    member_name = f"sfsclookup{secrets.token_hex(3)}"  # unique, so the check can rerun on a seed board
    b.add_user(member_name, member_pw)
    member = requests.Session()
    member_sid = b.login(member, member_name, member_pw)
    b.sql("UPDATE phpbb_sessions SET session_ip = '8.8.8.8' WHERE session_id = ?", (member_sid,))
    route = f"{b.route('sfs-companion/lookup')}/{member_sid}"

    try:
        online = admin.get(f"{b.base}/viewonline.php").text
        ok(route in html.unescape(online), "Who is online: the Whois link points to the IP lookup")
        ok("sfsc_lookup_overlay.js" in online and 'id="sfsc-lookup-overlay"' in online,
           "Who is online: the overlay is loaded (default on)")
        ok("sfsc_lookup_overlay.js" not in member.get(f"{b.base}/viewonline.php").text,
           "Who is online: members, who see no IP links, don't get the overlay")

        popup = admin.get(f"{b.base}/{route}", timeout=90)
        ok(popup.status_code == 200 and "IP lookup: 8.8.8.8" in popup.text, "IP lookup page: an admin gets it")
        ok("<strong>whois.arin.net</strong>" in popup.text and "AS15169" in popup.text and "dns.google" in popup.text,
           "IP lookup page: ARIN record, ASN and host name")
        ok("sfsc_lookup.css" in popup.text and "phpbbmoddersSfscLookupClose" in popup.text,
           "IP lookup page: loads its stylesheet, and Close window also closes the overlay")
        ok("View the location on a map" in popup.text and "sfsc-lookup-map" not in popup.text,
           "IP lookup page: a map link, but no embedded map by default")
        ok("Couldn" not in popup.text, "IP lookup page: no lookup failed")
        ok(member.get(f"{b.base}/{route}").status_code == 403, "IP lookup page: a member gets 403")
        ended = admin.get(f"{b.base}/{b.route('sfs-companion/lookup')}/{'0' * 32}")
        ok(ended.status_code == 200 and "no longer online" in ended.text, "IP lookup page: an ended session gets a message")
        ok(admin.get(f"{b.base}/{b.route('sfs-companion/lookup')}/8.8.8.8").status_code == 404,
           "IP lookup page: a raw address in the URL is not accepted")

        settings = page + "lookups"
        action, fields = form_fields(admin.get(settings).text, "acp_sfs_lookups")
        post_back(admin, f"{b.base}/adm", settings, action,
                  {**fields, **SFSC_LOOKUP_FORM, "sfsc_lookup_overlay": "0", "sfsc_lookup_map": "1"})
        ok(config("sfsc_lookup_overlay") == "0" and config("sfsc_lookup_map") == "1", "IP lookups: overlay and map saved")
        b.purge_cache()
        online = admin.get(f"{b.base}/viewonline.php").text
        ok(route in html.unescape(online) and "sfsc_lookup_overlay.js" not in online,
           "Who is online: with the overlay off, the link opens the popup window as before")
        ok("sfsc-lookup-map" in admin.get(f"{b.base}/{route}", timeout=90).text,
           "IP lookup page: the embedded map shows when it is turned on")
    finally:
        for name, value in start.items():
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, name))
        b.purge_cache()


def check_sfscompanion_mcp(b: Board, admin: requests.Session, page: str) -> None:
    """The IP lookup panel in the MCP, its page and the m_ip_lookup permission (SFS Companion 1.2.0+).

    The welcome post is moved to 8.8.8.8, so the panel really asks the registries, ip-api.com and
    Stop Forum Spam; only stable facts are checked. Everything changed is put back afterwards.
    """
    def config(name: str) -> str:
        rows = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = ?", (name,))
        return str(rows[0][0]) if rows else ""

    def option_id(name: str) -> int:
        return b.sql("SELECT auth_option_id FROM phpbb_acl_options WHERE auth_option = ?", (name,))[0][0]

    forum, old_ip, poster = b.sql("SELECT forum_id, poster_ip, poster_id FROM phpbb_posts WHERE post_id = 1")[0]
    email = b.sql("SELECT user_email FROM phpbb_users WHERE user_id = ?", (poster,))[0][0]
    b.sql("UPDATE phpbb_posts SET poster_ip = '8.8.8.8' WHERE post_id = 1")
    post_page = f"{b.base}/{b.route('sfs-companion/lookup/post')}/1"
    panel = post_page + "/panel"
    details = f"{b.base}/mcp.php?i=main&mode=post_details&p=1"

    # A Standard Moderator of the forum (the role gets m_ip_lookup), a moderator with only
    # "Can view post details" there, and a member
    suffix = secrets.token_hex(3)  # unique names, so the check can rerun on a seed board
    pw = {name: secrets.token_urlsafe(12) for name in ("mod", "info", "member")}
    mod_id = b.add_user(f"sfscmod{suffix}", pw["mod"])
    info_id = b.add_user(f"sfscinfo{suffix}", pw["info"])
    b.add_user(f"sfscmember{suffix}", pw["member"])
    role = b.sql("SELECT role_id FROM phpbb_acl_roles WHERE role_name = 'ROLE_MOD_STANDARD'")[0][0]
    b.sql("INSERT INTO phpbb_acl_users (user_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
          "VALUES (?, ?, 0, ?, 0)", (mod_id, forum, role))
    for option in ("m_", "m_info"):
        b.sql("INSERT INTO phpbb_acl_users (user_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
              "VALUES (?, ?, ?, 0, 1)", (info_id, forum, option_id(option)))
    b.sql("UPDATE phpbb_users SET user_permissions = ''")
    b.purge_cache()
    sessions = {}
    for name in ("mod", "info", "member"):
        sessions[name] = requests.Session()
        b.login(sessions[name], f"sfsc{name}{suffix}", pw[name])

    now = int(time.time())
    reason = b.sql("SELECT MIN(reason_id) FROM phpbb_reports_reasons")[0][0]
    b.sql("INSERT INTO phpbb_reports (reason_id, post_id, user_id, user_notify, report_closed, report_time, report_text, "
          "pm_id, reported_post_text, reported_post_uid, reported_post_bitfield) "
          "VALUES (?, 1, 2, 0, 0, ?, 'probe', 0, '', '', '')", (reason, now))
    report_id = b.sql("SELECT MAX(report_id) FROM phpbb_reports")[0][0]
    b.sql("UPDATE phpbb_posts SET post_reported = 1 WHERE post_id = 1")
    b.sql("INSERT INTO phpbb_posts (topic_id, forum_id, poster_id, poster_ip, post_time, post_visibility, "
          "post_subject, post_text, bbcode_uid, bbcode_bitfield) "
          "VALUES (1, ?, 2, '8.8.8.8', ?, 0, 'Re: probe', '<t>Unapproved probe post</t>', '', '')", (forum, now))
    queued = b.sql("SELECT MAX(post_id) FROM phpbb_posts")[0][0]

    try:
        ok(option_id("m_ip_lookup") and b.sql(
            "SELECT 1 FROM phpbb_acl_roles_data d JOIN phpbb_acl_roles r ON r.role_id = d.role_id "
            "WHERE r.role_name = 'ROLE_MOD_FULL' AND d.auth_option_id = ?", (option_id("m_ip_lookup"),)),
           "permission: m_ip_lookup exists and the Full Moderator role has it")

        body = admin.get(details).text
        ok('class="panel sfsc-lookup-panel"' in body and "sfsc_lookup_panel.js" in body and "sfsc_lookup.css" in body,
           "MCP post details: the lookup panel placeholder, its script and stylesheet")
        ok(f"{b.route('sfs-companion/lookup/post')}/1" in html.unescape(body), "MCP post details: the post's IP link opens the IP lookup page")
        ok("action=whois" in html.unescape(body), "MCP post details: the other-IPs list keeps phpBB's Whois links")

        answer = admin.get(panel, timeout=90)
        ok(answer.status_code == 200 and "IP lookup: 8.8.8.8" in answer.text and "<html" not in answer.text,
           "panel: an admin gets the panel's HTML only")
        ok("AS15169" in answer.text and "dns.google" in answer.text and "whois.arin.net" in answer.text,
           "panel: ASN, host name and ARIN record")
        ok("Couldn" not in answer.text and re.search(r'Stop Forum Spam email check</th>\s*<td class="sfsc-state-off"', answer.text),
           "panel: no lookup failed, and the email check is off by default")
        full = admin.get(post_page, timeout=90)
        ok(full.status_code == 200 and 'id="page-header"' in full.text and "Back to the post details" in full.text,
           "IP lookup page: a full board page with a link back to the post")

        for label, url in (("report details", f"{b.base}/mcp.php?i=reports&mode=report_details&r={report_id}"),
                           ("approval details", f"{b.base}/mcp.php?i=queue&mode=approve_details&p={queued}")):
            ok('class="panel sfsc-lookup-panel"' in admin.get(url).text, f"MCP {label}: the lookup panel is shown")

        mod = sessions["mod"]
        ok('class="panel sfsc-lookup-panel"' in mod.get(details).text and mod.get(panel, timeout=90).status_code == 200,
           "Standard Moderator of the forum: sees and can load the panel")
        info = sessions["info"]
        body = info.get(details).text
        ok("8.8.8.8" in body and "sfsc-lookup-panel" not in body and "sfs-companion/lookup/post" not in body,
           "moderator without m_ip_lookup: sees the post's IP and phpBB's Whois link, but no panel")
        ok(info.get(panel).status_code == 403 and info.get(post_page).status_code == 403,
           "moderator without m_ip_lookup: the lookup routes give 403")
        ok(sessions["member"].get(panel).status_code == 403, "member: the panel route gives 403")
        ok(admin.get(f"{b.base}/{b.route('sfs-companion/lookup/post')}/999999/panel").status_code == 404,
           "panel: a missing post gives 404")

        settings = page + "lookups"
        action, fields = form_fields(admin.get(settings).text, "acp_sfs_lookups")
        post_back(admin, f"{b.base}/adm", settings, action, {**fields, **SFSC_LOOKUP_FORM, "sfsc_lookup_sfs_email": "1"})
        ok(config("sfsc_lookup_sfs_email") == "1", "IP lookups: the email check is saved")
        answer = admin.get(panel, timeout=90).text
        ok(re.search(r'Stop Forum Spam email check</th>\s*<td class="sfsc-state-(found|not_listed)', answer) and email not in answer,
           "panel: the email check runs without showing the address")
    finally:
        b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'sfsc_lookup_sfs_email'")
        b.sql("DELETE FROM phpbb_reports WHERE report_id = ?", (report_id,))
        b.sql("DELETE FROM phpbb_posts WHERE post_id = ?", (queued,))
        b.sql("UPDATE phpbb_posts SET poster_ip = ?, post_reported = 0 WHERE post_id = 1", (old_ip,))
        b.sql("DELETE FROM phpbb_acl_users WHERE user_id IN (?, ?)", (mod_id, info_id))
        b.sql("UPDATE phpbb_users SET user_permissions = ''")
        b.purge_cache()


def check_sfscompanion_mark_all(b: Board, admin: requests.Session, page: str) -> None:
    """Mark all / Unmark all on the lists with checkboxes, shown only when a list has entries (1.2.0+)."""
    b.php("$phpbb_log->add('user', 2, '203.0.113.20', 'LOG_SFS_MESSAGE', false, "
          "['reportee_id' => 2, 'probe-markall', '203.0.113.20', 'probe-markall@example.com']);"
          "$phpbb_log->add('admin', 2, '198.51.100.20', 'LOG_SFS_DOWN', false, ['probe-markall@example.com']);")
    b.sql("INSERT INTO phpbb_sfsc_honeypot_trips (trip_time, trip_form, trip_reason, username, user_ip, excerpt) "
          "VALUES (?, 'register', 'field', 'probe-markall', '192.0.2.60', '')", (int(time.time()),))
    try:
        for mode, form, name in (("blocks", "sfs_log", "mark"), ("errors", "sfs_log", "mark"),
                                 ("honeypot_trips", "sfs_honeypot_trips", "mark"), ("scan", "sfs_scan", "id_list")):
            body = admin.get(page + mode).text
            ok(f"marklist('{form}', '{name}', true)" in body and f"marklist('{form}', '{name}', false)" in body,
               f"{mode}: Mark all and Unmark all for the list's checkboxes")
    finally:
        b.sql("DELETE FROM phpbb_log WHERE log_data LIKE ?", ("%probe-markall%",))
        b.sql("DELETE FROM phpbb_sfsc_honeypot_trips WHERE username = 'probe-markall'")
    ok("marklist('sfs_log'" not in admin.get(page + "errors&isearch=192.0.2.250").text,
       "errors: no Mark all when the list is empty")


def check_sfscompanion_mcpipinfo_copy(b: Board) -> None:
    """MCP Post details enhanced's settings are carried over by SFS Companion's migration (1.2.0+).

    Runs the migration's copy step against config rows as that extension leaves them; puts the settings back.
    """
    names = ("sfsc_lookup_location", "sfsc_lookup_location_key", "sfsc_lookup_sfs_ip", "sfsc_lookup_sfs_email",
             "sfsc_lookup_cache_ttl")
    start = dict(b.sql("SELECT config_name, config_value FROM phpbb_config WHERE config_name IN (?, ?, ?, ?, ?)", names))
    copy = ("$c = $phpbb_container; $args = [$config, $db, $c->get('dbal.tools'), $phpbb_root_path, $phpEx, $table_prefix];"
            "if ($c->hasParameter('tables')) { $args[] = $c->getParameter('tables'); }"
            "(new \\phpbbmodders\\sfscompanion\\migrations\\lookup_mcp_1_2_0(...$args))->copy_mcpipinfo_settings();")
    try:
        b.php("$config->set('claudeai_mcpipinfo_ipapi_enable', 0); $config->set('claudeai_mcpipinfo_ipapi_key', 'probeKey_1');"
              "$config->set('claudeai_mcpipinfo_sfs_enable', 1); $config->set('claudeai_mcpipinfo_sfs_email', 1);"
              "$config->set('claudeai_mcpipinfo_cache_hours', 24);" + copy, check=True)
        saved = dict(b.sql("SELECT config_name, config_value FROM phpbb_config WHERE config_name IN (?, ?, ?, ?, ?)", names))
        ok(saved == {"sfsc_lookup_location": "0", "sfsc_lookup_location_key": "probeKey_1", "sfsc_lookup_sfs_ip": "1",
                     "sfsc_lookup_sfs_email": "1", "sfsc_lookup_cache_ttl": "1440"},
           "mcpipinfo settings copy: switches, key, email check and 24 hours as 1440 minutes")
    finally:
        b.sql("DELETE FROM phpbb_config WHERE config_name LIKE 'claudeai_mcpipinfo_%'")
        for name, value in start.items():
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, name))
        b.purge_cache()


def check_sfscompanion_lookups(b: Board, admin: requests.Session, page: str) -> None:
    """The IP lookups settings page and the lookup page behind the ACP IP links (SFS Companion 1.2.0+)."""
    settings = page + "lookups"
    body = admin.get(settings).text
    ok("ip-api.com" in body and "plain HTTP" in body and "stopforumspam.com/privacy" in body,
       "IP lookups: the privacy box names each service")
    action, fields = form_fields(body, "acp_sfs_lookups")
    form = {**fields, **SFSC_LOOKUP_FORM, "sfsc_lookup_cache_ttl": "30", "sfsc_lookup_tor_ttl": "45"}
    post_back(admin, f"{b.base}/adm", settings, action, form)
    saved = dict(b.sql("SELECT config_name, config_value FROM phpbb_config WHERE config_name IN "
                       "('sfsc_lookup_cache_ttl', 'sfsc_lookup_tor_ttl', 'sfsc_lookup_vpn')"))
    ok(saved == {"sfsc_lookup_cache_ttl": "30", "sfsc_lookup_tor_ttl": "45", "sfsc_lookup_vpn": "0"},
       "IP lookups: settings saved")
    action, fields = form_fields(admin.get(settings).text, "acp_sfs_lookups")
    bad = post_back(admin, f"{b.base}/adm", settings, action, {**form, **fields, "sfsc_lookup_vpn_key": "<x>"})
    ok("valid key" in bad and b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'sfsc_lookup_vpn_key'")
       in ([("",)], []), "IP lookups: a malformed key is refused")

    private = admin.get(page + "blocks&whois=true&ip=10.0.0.5").text
    ok("10.0.0.5" in private and "Private or reserved address" in private and "Whois record" not in private,
       "lookup page: a private address is not sent anywhere")
    ok("valid IP address" in admin.get(page + "blocks&whois=true&ip=not-an-ip").text,
       "lookup page: an invalid address is refused")

    # A real lookup of a well-known public address (registries, ip-api.com, Stop Forum Spam)
    public = admin.get(page + "scan&whois=true&ip=8.8.8.8", timeout=90).text
    ok("whois.arin.net" in public and "Whois record" in public, "lookup page: the record comes from ARIN")
    ok("AS15169" in public and "Google" in public, "lookup page: summary shows the ASN and organisation")
    ok("United States" in public, "lookup page: location from ip-api.com")
    ok("Couldn" not in public, "lookup page: no lookup failed")
    names = [f.name for f in (b.root / "cache/production").glob("*sfsc_lookup*")]
    ok(names and not any("8.8.8.8" in n for n in names), "lookup answers are cached under hashed names")


def check_contactadmin(b: Board) -> None:
    def nav_links(html: str) -> tuple:
        """Return whether the header and footer navigation bars link to the contact page."""
        header = re.search(r'(?s)id="nav-main".*?id="nav-breadcrumbs"', html)
        footer = re.search(r'(?s)id="nav-footer".*', html)
        return tuple(bool(m and re.search(r"(app|index)\.php/contactadmin", m.group(0))) for m in (header, footer))

    contact_url = f"{b.base}/{b.route('contactadmin')}"
    # A fresh board can't send email, so deliver by private message; with
    # email delivery the contact page shows an error and the ACP won't save.
    # No visual confirmation, so a guest can send the form.
    b.sql("UPDATE phpbb_config SET config_value = '2' WHERE config_name = 'contactadmin_method'")
    b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'contactadmin_confirm'")
    b.purge_cache()
    ok(nav_links(requests.get(f"{b.base}/index.php").text) == (True, True),
       "guest sees the contact link in the header and footer navigation")
    ok('name="message"' in requests.get(contact_url).text, "guest contact form loads")

    # A guest's message is stored as a private message to the administrators
    guest = requests.Session()
    page = guest.get(contact_url).text
    action, fields = form_fields(page, "postform")
    before_pms = int(b.sql("SELECT COUNT(msg_id) FROM phpbb_privmsgs")[0][0])
    body = post_back(guest, b.base, contact_url, action, {
        **fields, "username": "Jane Example", "email": "jane@example.com", "email_confirm": "jane@example.com",
        "contact_subject": "Feature check", "message": "Probe message from the feature check.", "submit": "Submit"})
    ok("sent successfully" in body, "guest message sent through the contact form")
    ok(int(b.sql("SELECT COUNT(msg_id) FROM phpbb_privmsgs")[0][0]) == before_pms + 1,
       "the message was stored as a private message")

    check_contactadmin_extension_captcha(b, contact_url)
    check_contactadmin_acp_gzip(b)

    if not b.sql("SELECT 1 FROM phpbb_config WHERE config_name = 'contactadmin_header_link'"):
        print("  [skip] header/footer link settings (not in this version)")
        return
    admin = requests.Session()
    sid = b.login(admin, acp=True)
    mid = b.sql("SELECT module_id FROM phpbb_modules WHERE module_basename LIKE '%contactadmin%' "
                "AND module_mode = 'configuration'")[0][0]
    page_url = f"{b.base}/adm/index.php?i={mid}&sid={sid}"

    def save(header: str, footer: str) -> None:
        """Submit the settings page as shown, changing only the two link settings."""
        html = admin.get(page_url).text
        form = re.search(r'(?s)<form[^>]*id="contactadmin".*?</form>', html).group(0)
        action, fields = form_fields(html, "contactadmin")
        for tag in re.findall(r'<input\b[^>]*>', form):
            attrs = dict(re.findall(r'(\w+)="([^"]*)"', tag))
            if "name" in attrs and (attrs.get("type") in ("text", "number")
                                    or (attrs.get("type") == "radio" and "checked" in attrs)):
                fields[attrs["name"]] = attrs.get("value", "")
        fields.update(re.findall(r'(?s)<textarea[^>]*name="([^"]+)"[^>]*>(.*?)</textarea>', form))
        for name, options in re.findall(r'(?s)<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>', form):
            selected = re.search(r'<option value="([^"]*)"[^>]*selected', options)
            if selected:
                fields[name] = selected.group(1)
        post_back(admin, f"{b.base}/adm", page_url, action,
                  {**fields, "header_link": header, "footer_link": footer, "submit": "Submit"})

    def config(name: str) -> str:
        return b.sql("SELECT config_value FROM phpbb_config WHERE config_name = ?", (name,))[0][0]

    before = {r[0]: r[1] for r in b.sql("SELECT config_name, config_value FROM phpbb_config "
                                         "WHERE config_name LIKE 'contactadmin_%'")}
    save("0", "1")
    ok(config("contactadmin_header_link") == "0", "ACP: header link turned off")
    ok(nav_links(requests.get(f"{b.base}/index.php").text) == (False, True), "header link gone, footer link kept")
    save("1", "0")
    ok(nav_links(requests.get(f"{b.base}/index.php").text) == (True, False), "footer link gone, header link kept")
    save("0", "0")
    ok(nav_links(requests.get(f"{b.base}/index.php").text) == (False, False), "both links off: neither shown")
    ok('name="message"' in requests.get(contact_url).text,
       "both links off: the contact form still loads")
    after = {r[0]: r[1] for r in b.sql("SELECT config_name, config_value FROM phpbb_config "
                                        "WHERE config_name LIKE 'contactadmin_%'")}
    changed = sorted(k for k in before if before[k] != after.get(k)
                     and k not in ("contactadmin_header_link", "contactadmin_footer_link"))
    ok(not changed, "saving the settings changed no other setting" + (f": {changed}" if changed else ""))


def check_contactadmin_extension_captcha(b: Board, contact_url: str) -> None:
    """The guest contact form with a CAPTCHA from another extension (Sortables CAPTCHA).

    Its template includes its CSS by a bare file name, which phpBB only finds in
    the CAPTCHA's own extension when the contact page includes the template with
    phpBB's INCLUDE rather than Twig's include. Runs only when
    derky/sortablescaptcha is enabled on the board too.
    """
    active = b.sql("SELECT ext_active FROM phpbb_ext WHERE ext_name = 'derky/sortablescaptcha'")
    if not active or str(active[0][0]) != "1":
        print("  [skip] CAPTCHA from another extension (derky/sortablescaptcha not enabled)")
        return
    # Sortables orders by RAND() on phpBB's sqlite3 layer, which SQLite lacks, so it can't show there
    if b.php("echo $db->get_sql_layer();").strip().endswith("sqlite3"):
        print("  [skip] CAPTCHA from another extension (Sortables CAPTCHA does not run on SQLite)")
        return
    lang = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'default_lang'")[0][0]
    previous_plugin = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'captcha_plugin'")[0][0]
    # Sortables only shows when it has a question in the board's default language
    b.sql("INSERT INTO phpbb_sortables_questions (sort, lang_id, lang_iso, question_text, name_left, name_right) "
          "VALUES (0, 0, ?, 'Feature check question', 'Left', 'Right')", (lang,))
    qid = b.sql("SELECT MAX(question_id) FROM phpbb_sortables_questions")[0][0]
    for answer_sort, text in ((0, "Left answer"), (1, "Right answer")):
        b.sql("INSERT INTO phpbb_sortables_answers (question_id, answer_sort, answer_text) VALUES (?, ?, ?)",
              (qid, answer_sort, text))
    b.sql("UPDATE phpbb_config SET config_value = 'derky.sortablescaptcha.captcha.sortables' "
          "WHERE config_name = 'captcha_plugin'")
    b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'contactadmin_confirm'")
    b.purge_cache()
    try:
        page = requests.get(contact_url).text
        error = re.search(r"(?:Unable to find template|SQL ERROR)[^<]{0,200}", page)
        ok(not error and 'name="message"' in page,
           "guest contact form loads with Sortables CAPTCHA" + (f": {html.unescape(error.group(0))}" if error else ""))
        ok("Feature check question" in page, "Sortables CAPTCHA question shown on the contact form")
        ok(re.search(r'<link[^>]+sortablescaptcha\.css', page) is not None,
           "Sortables CAPTCHA stylesheet linked from the contact form")
    finally:
        b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = 'captcha_plugin'", (previous_plugin,))
        b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'contactadmin_confirm'")
        b.sql("DELETE FROM phpbb_sortables_answers WHERE question_id = ?", (qid,))
        b.sql("DELETE FROM phpbb_sortables_questions WHERE question_id = ?", (qid,))
        b.purge_cache()


def check_contactadmin_acp_gzip(b: Board) -> None:
    """Contact Admin's ACP pages with phpBB's GZip compression on.

    phpBB only starts compressing an ACP page after the module has run, so a PHP
    error while the page is sent reaches the browser as a broken gzip stream
    ("Content encoding error") instead of an error message. Fetches the
    settings page and the extension's Details page without letting requests
    decode them, and checks that each one is valid gzip with the expected page
    inside and no PHP warning. Then runs the same checks with the
    contactadmin_reasons config_text row removed, as found on a board that had
    lost it, and restores the row afterwards.
    """
    previous = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'gzip_compress'")[0][0]
    b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'gzip_compress'")
    b.purge_cache()
    try:
        admin = requests.Session()
        sid = b.login(admin, acp=True)
        mid = b.sql("SELECT module_id FROM phpbb_modules WHERE module_basename LIKE '%contactadmin%' "
                    "AND module_mode = 'configuration'")[0][0]
        pages = {
            "settings page": (f"{b.base}/adm/index.php?i={mid}&sid={sid}", 'id="contactadmin"'),
            "Details page": (f"{b.base}/adm/index.php?i=acp_extensions&mode=main&action=details"
                             f"&ext_name=phpbbmodders%2Fcontactadmin&sid={sid}", "phpbbmodders/contactadmin"),
        }

        def check_pages(condition: str) -> None:
            """Fetch each page compressed and check it decompresses to the complete page."""
            for label, (url, marker) in pages.items():
                r = admin.get(url, headers={"Accept-Encoding": "gzip"}, stream=True, timeout=60)
                raw = r.raw.read(decode_content=False)
                encoding = r.headers.get("Content-Encoding", "")
                body, problem = "", ""
                if encoding != "gzip":
                    problem = f"not compressed (Content-Encoding: {encoding or 'none'})"
                else:
                    try:
                        body = gzip.decompress(raw).decode("utf-8", "replace")
                    except (OSError, EOFError) as e:
                        problem = f"broken gzip ({len(raw)} bytes): {e}"
                    warning = re.search(r"\[phpBB Debug\][^\n]{0,200}", body)
                    if not problem and warning:
                        problem = html.unescape(re.sub(r"<[^>]+>", "", warning.group(0)))
                    elif not problem and marker not in body:
                        problem = f"page incomplete ({len(body)} bytes after decompressing)"
                ok(not problem and r.status_code == 200 and marker in body,
                   f"ACP {label} with GZip compression on{condition} is valid gzip and complete"
                   + (f": {problem}" if problem else ""))

        check_pages("")
        # A board can lack a config_text row the migrations add; the settings
        # page used to stop with "Undefined array key" there.
        reasons = b.sql("SELECT config_value FROM phpbb_config_text WHERE config_name = 'contactadmin_reasons'")
        b.sql("DELETE FROM phpbb_config_text WHERE config_name = 'contactadmin_reasons'")
        try:
            check_pages(" and no contactadmin_reasons row")
        finally:
            b.sql("INSERT INTO phpbb_config_text (config_name, config_value) VALUES ('contactadmin_reasons', ?)",
                  (reasons[0][0] if reasons else "",))
    finally:
        b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = 'gzip_compress'", (previous,))
        b.purge_cache()


def check_nationalflags(b: Board) -> None:
    """phpbbmodders/nationalflags: ACP settings (a forged form is refused), adding a flag by upload,
    the ACP flag list, renaming a flag to another flag's name (refused), a member choosing a flag in
    the UCP (a flag that doesn't exist is refused), the index and memberlist lists, the flag pages and
    preview route, and deleting a flag, which clears it from its members. Also flag names with an emoji,
    too long for the database or like a language entry, a missing image file, page numbers past the
    end, choosing no flag, a flag next to the user name in a private message, the avatars on a flag's
    page, the memberlist setting, the find a member popup, and the names of the flags it corrects.

    Restores the settings it changes and removes the test flag and member's choice afterwards.
    """
    modules = dict(b.sql("SELECT module_mode, module_id FROM phpbb_modules "
                         "WHERE module_basename LIKE '%nationalflags%' AND module_mode <> ''"))
    ok({"config", "manage"} <= set(modules), "ACP settings and flag management modules are installed")
    if not {"config", "manage"} <= set(modules):
        return
    admin = requests.Session()
    sid = b.login(admin, acp=True)

    def config(name: str) -> str:
        rows = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = ?", (name,))
        return str(rows[0][0]) if rows else ""

    names = ("flags_num_display", "flags_display_index", "flags_display_to_guests", "allow_flags",
             "flags_memberlist", "flags_avatars", "flag_position", "flags_required", "posts_per_page")
    start = {name: config(name) for name in names}
    def set_config(name: str, value: str) -> None:
        b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, name))
        b.purge_cache()

    settings_url = f"{b.base}/adm/index.php?i={modules['config']}&sid={sid}"
    manage_url = f"{b.base}/adm/index.php?i={modules['manage']}&sid={sid}"

    def save_settings(fields: dict, num: str) -> str:
        return post_back(admin, f"{b.base}/adm", settings_url, "", {
            **fields, "flags_num_display": num, "flags_display_index": "1", "flags_display_to_guests": "1",
            "flags_memberlist": "1", "flags_avatars": "1", "allow_flags": "1", "submit": "Submit"})

    member = requests.Session()
    member_name = "flagprobe" + secrets.token_hex(3)
    member_id = b.add_user(member_name, password := secrets.token_urlsafe(12))
    flag_name = "Probe flag " + secrets.token_hex(3)
    pm_subject = "Flag probe " + secrets.token_hex(3)
    try:
        page = admin.get(settings_url, timeout=20).text
        ok('name="flags_num_display"' in page, "ACP settings page loads")
        save_settings({}, "7")
        ok(config("flags_num_display") == start["flags_num_display"], "a settings form without its token is refused")
        _, fields = form_fields(page)
        body = save_settings(fields, "7")
        ok("National Flags settings changed." in body and config("flags_num_display") == "7",
           "ACP saves the settings")

        # Add a flag by uploading an image of the size the ACP accepts (32x24)
        add_url = f"{manage_url}&action=add"
        page = admin.get(add_url, timeout=20).text
        uploads = 'name="flag_upload"' in page
        ok('name="flag_name"' in page, "ACP add-flag form loads" + ("" if uploads else " (uploads unavailable)"))
        action, fields = form_fields(page, "acp_add_flag")
        image = (Path(b.root) / "ext/phpbbmodders/nationalflags/flags/us.png").read_bytes()  # a bundled 32x24 flag
        time.sleep(1.1)
        url = f"{b.base}/adm/" + action.lstrip("./") if action else add_url
        data = {**fields, "flag_name": flag_name, "flag_default": "0", "submit": "Submit"}
        if uploads:
            body = admin.post(url, data=data, files={"flag_upload": ("probe.png", image, "image/png")}).text
        else:
            body = admin.post(url, data={**data, "flag_image": "us.png"}).text
        added = b.sql("SELECT flag_id, flag_image FROM phpbb_flags WHERE flag_name = ?", (flag_name,))
        ok("New flag has been added." in body and added, "ACP adds a flag")
        if not added:
            return
        flag_id, flag_image = int(added[0][0]), str(added[0][1])
        if uploads:
            ok(re.fullmatch(r"upload/[a-f0-9]{32}\.png", flag_image), "the upload is stored under a generated name")
            served = admin.get(f"{b.base}/{b.route('flag-image/' + flag_image[7:])}", timeout=20)
            ok(served.ok and served.headers.get("Content-Type") == "image/png" and served.content == image,
               "the uploaded image is served by the flag-image route")
        listing = admin.get(manage_url, timeout=20)
        ok(listing.ok and "action=edit" in listing.text and "SQL ERROR" not in listing.text,
           "the ACP flag list loads")

        def rename(name: str) -> str:
            """Submit the ACP edit form with this flag name and no new image; return the resulting page."""
            url = f"{manage_url}&flag_id={flag_id}&action=edit"
            action, fields = form_fields(admin.get(url, timeout=20).text, "acp_add_flag")
            time.sleep(1.1)
            return admin.post(f"{b.base}/adm/" + action.lstrip("./"), timeout=20,
                              data={**fields, "flag_name": name, "flag_image": flag_image, "submit": "Submit"},
                              files={"flag_upload": ("", b"")}).text  # what a browser sends for an empty file field

        def stored_name() -> str:
            return str(b.sql("SELECT flag_name FROM phpbb_flags WHERE flag_id = ?", (flag_id,))[0][0])

        # MySQL's utf8 can't hold an emoji, and the column holds 255 characters of the escaped name
        body = rename(flag_name + " \U0001F600")
        ok("Flag has been edited." in body and stored_name() == flag_name + " &#128512;",
           "a flag name with an emoji is saved")
        kept = stored_name()
        body = rename("&" * 100)
        ok("The flag name is too long" in body and stored_name() == kept,
           "a flag name too long for the database is refused")
        # "Flag users" is also the key of a language entry with plural forms
        rename("Flag users")
        pages = [admin.get(f"{b.base}/{url}", timeout=20) for url in
                 (b.route(f"flags/{flag_id}"), "ucp.php?i=ucp_profile&mode=profile_info")]
        ok(stored_name() == "Flag users" and all(page.ok and "Flag users" in page.text for page in pages),
           "a flag named like a language entry works")
        rename(flag_name)
        ok(stored_name() == flag_name, "the flag gets its name back")
        names_now = {str(row[0]) for row in b.sql("SELECT flag_name FROM phpbb_flags")}
        ok("Namibia" in names_now and "Nambia" not in names_now, "the flag of Namibia has the right name")

        # An image file deleted by hand leaves the flag's name, not a broken image
        b.sql("UPDATE phpbb_flags SET flag_image = 'missing.png' WHERE flag_id = ?", (flag_id,))
        b.purge_cache()
        page = admin.get(f"{b.base}/{b.route(f'flags/{flag_id}')}", timeout=20)
        ok(page.ok and flag_name in page.text and 'src=""' not in page.text,
           "a flag without its image file shows its name")
        b.sql("UPDATE phpbb_flags SET flag_image = ? WHERE flag_id = ?", (flag_image, flag_id))
        b.purge_cache()

        # Renaming the flag to another flag's name is refused, as adding one is
        other = b.sql("SELECT flag_name FROM phpbb_flags WHERE flag_id <> ? ORDER BY flag_id", (flag_id,))
        if other:
            edit_url = f"{manage_url}&flag_id={flag_id}&action=edit"
            action, fields = form_fields(admin.get(edit_url, timeout=20).text, "acp_add_flag")
            body = post_back(admin, f"{b.base}/adm", edit_url, action,
                             {**fields, "flag_name": html.unescape(str(other[0][0])), "submit": "Submit"})
            ok("A flag with that name already exists" in body
               and b.sql("SELECT flag_name FROM phpbb_flags WHERE flag_id = ?", (flag_id,))[0][0] == flag_name,
               "renaming a flag to another flag's name is refused")

        # A member chooses the flag; a flag that doesn't exist is refused
        msid = b.login(member, member_name, password)
        ucp = f"{b.base}/ucp.php?i=ucp_profile&mode=profile_info&sid={msid}"
        page = member.get(ucp, timeout=20).text
        ok('name="user_flag"' in page and f'value="{flag_id}"' in page, "UCP profile lists the new flag")
        ok('src=""' not in page, "UCP profile has no empty image before a flag is chosen")
        action, fields = form_fields(page, "ucp")
        post_back(member, b.base, ucp, action, {**fields, "user_flag": "999999", "submit": "Submit"})
        ok(str(b.sql("SELECT user_flag FROM phpbb_users WHERE user_id = ?", (member_id,))[0][0]) == "0",
           "a flag that doesn't exist is refused")
        page = member.get(ucp, timeout=20).text
        action, fields = form_fields(page, "ucp")
        post_back(member, b.base, ucp, action, {**fields, "user_flag": str(flag_id), "submit": "Submit"})
        ok(str(b.sql("SELECT user_flag FROM phpbb_users WHERE user_id = ?", (member_id,))[0][0]) == str(flag_id),
           "UCP saves the chosen flag")
        preview = member.get(f"{b.base}/{b.route(f'flag_id/{flag_id}')}", timeout=20)
        ok(preview.ok and html.unescape(preview.json().get("flag_name", "")) == flag_name,
           "the flag preview route returns the flag")
        no_flag = f"{b.base}/{b.route('flag_id/0')}"
        ok("error" not in member.get(no_flag, timeout=20).json(), "choosing no flag is fine when a flag is optional")
        set_config("flags_required", "1")
        ok("error" in member.get(no_flag, timeout=20).json(), "choosing no flag is an error when a flag is required")
        set_config("flags_required", start["flags_required"])

        # A private message from the member shows the flag on either side of the name
        compose = f"{b.base}/ucp.php?i=pm&mode=compose"
        action, fields = form_fields(member.get(compose, timeout=20).text, "postform")
        post_back(member, b.base, compose, action, {**fields, "address_list[u][2]": "to", "subject": pm_subject,
                                                    "message": "Flag probe text", "post": "Submit"})
        sent = b.sql("SELECT msg_id FROM phpbb_privmsgs WHERE message_subject = ?", (pm_subject,))
        ok(sent, "the member sends a private message")
        for position, side in (("3", "after"), ("4", "before")):
            set_config("flag_position", position)
            admin.get(f"{b.base}/ucp.php?i=pm&folder=inbox", timeout=20)
            page = admin.get(f"{b.base}/ucp.php?i=pm&mode=view&p={sent[0][0]}", timeout=20).text if sent else ""
            author = page.partition("</dt>")[0].rpartition("<dt")[2]
            flag, name = author.find('class="flag_image"'), author.find(">" + member_name)
            ok(-1 < name < flag if side == "after" else -1 < flag < name,
               f"a private message shows the flag {side} the user name")
        set_config("flag_position", start["flag_position"])

        guest = requests.Session()
        index = guest.get(f"{b.base}/index.php", timeout=20).text
        ok(flag_name in index, "the index lists the most chosen flags")
        ok(flag_name in admin.get(f"{b.base}/memberlist.php", timeout=20).text,
           "the memberlist lists the most chosen flags")
        popup = admin.get(f"{b.base}/memberlist.php?mode=searchuser&form=postform&field=username_list", timeout=20).text
        ok(member_name in popup and 'id="flags"' not in popup, "the find a member popup shows no flags box")
        b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'flags_display_index'")
        set_config("flags_memberlist", "0")
        ok('id="flags"' not in admin.get(f"{b.base}/memberlist.php", timeout=20).text,
           "the memberlist shows no flags box when its setting is off")
        b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'flags_display_index'")
        set_config("flags_memberlist", start["flags_memberlist"])
        listing = guest.get(f"{b.base}/{b.route('flags')}", timeout=20)
        ok(listing.ok and flag_name in listing.text, "the flags page lists the flag")
        users = guest.get(f"{b.base}/{b.route(f'flags/{flag_id}')}", timeout=20)
        ok(users.ok and member_name in users.text, "the flag's page lists the member who chose it")
        ok('<img class="avatar"' in users.text, "the flag's page shows the member's avatar")
        for number in ("2", "9" * 20):
            past = guest.get(f"{b.base}/{b.route(f'flags/{flag_id}/page/{number}')}", timeout=20)
            title = re.search(r"<title>(.*?)</title>", past.text, re.S)
            ok(past.ok and member_name in past.text and title and f"Page {number}" not in title[1],
               f"page {number} of 1 shows the last page")
        # Two members, one per page
        chosen = b.sql("SELECT user_flag FROM phpbb_users WHERE user_id = 2")[0][0]
        b.sql("UPDATE phpbb_users SET user_flag = ? WHERE user_id = 2", (flag_id,))
        set_config("posts_per_page", "1")
        first, second, past = (guest.get(f"{b.base}/{b.route(f'flags/{flag_id}/page/{number}')}", timeout=20).text
                               for number in ("1", "2", "9"))
        b.sql("UPDATE phpbb_users SET user_flag = ? WHERE user_id = 2", (chosen,))
        set_config("posts_per_page", start["posts_per_page"])
        titles = [re.search(r"<title>(.*?)</title>", text, re.S) for text in (first, second, past)]
        ok(all(titles) and ["Page 2" in title[1] for title in titles] == [False, True, True]
           and [member_name in text for text in (first, second, past)] == [False, True, True],
           "with two pages, page 2 and any later one show the second page")
        ok(guest.get(f"{b.base}/{b.route('flags/999999')}", timeout=20).status_code == 404,
           "a flag that doesn't exist gives 404")

        # Delete the flag through the confirm box; its member's choice is cleared
        delete_url = f"{manage_url}&flag_id={flag_id}&action=delete"
        action, fields = form_fields(admin.get(delete_url, timeout=20).text, "confirm")
        body = post_back(admin, f"{b.base}/adm", delete_url, action, {**fields, "confirm": "Yes"})
        ok("Flag has been deleted." in body and not b.sql("SELECT 1 FROM phpbb_flags WHERE flag_id = ?", (flag_id,)),
           "ACP deletes the flag")
        ok(str(b.sql("SELECT user_flag FROM phpbb_users WHERE user_id = ?", (member_id,))[0][0]) == "0",
           "deleting a flag clears it from the member who chose it")
        if uploads:
            gone = admin.get(f"{b.base}/{b.route('flag-image/' + flag_image[7:])}", timeout=20)
            ok(gone.status_code == 404, "the deleted flag's uploaded image is removed")
        if not b.sql("SELECT 1 FROM phpbb_users WHERE user_flag > 0"):
            b.purge_cache()
            ok('id="flags"' not in admin.get(f"{b.base}/memberlist.php", timeout=20).text,
               "with no flags chosen, the memberlist shows no empty flags box")
    finally:
        for (msg_id,) in b.sql("SELECT msg_id FROM phpbb_privmsgs WHERE message_subject = ?", (pm_subject,)):
            b.sql("DELETE FROM phpbb_privmsgs_to WHERE msg_id = ?", (msg_id,))
            b.sql("DELETE FROM phpbb_privmsgs WHERE msg_id = ?", (msg_id,))
        b.sql("DELETE FROM phpbb_flags WHERE flag_name = ?", (flag_name,))
        b.sql("UPDATE phpbb_users SET user_flag = 0 WHERE user_id = ?", (member_id,))
        for name, value in start.items():
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (value, name))
        b.purge_cache()


def check_genders(b: Board) -> None:
    """Exercise the reported profile and UCP paths with the stock board style."""
    member = requests.Session()
    sid = b.login(member, acp=True)
    ucp = f"{b.base}/ucp.php?i=ucp_profile&mode=profile_info&sid={sid}"
    page = member.get(ucp, timeout=20)
    action, fields = form_fields(page.text, "ucp")
    ok(page.ok and 'name="user_gender"' in page.text and "form_token" in fields,
       "UCP profile displays the gender selector and form token")
    post_back(member, b.base, ucp, action, {**fields, "user_gender": "2", "submit": "Submit"})
    saved = b.sql("SELECT user_gender FROM phpbb_users WHERE user_id = 2")
    ok(saved and str(saved[0][0]) == "2", "UCP saves the selected gender")
    page = member.get(ucp, timeout=20)
    ok(re.search(r'<option\s+value="2"\s+selected=', page.text),
       "UCP displays the saved choice")
    profile = member.get(f"{b.base}/memberlist.php?mode=viewprofile&u=2", timeout=20)
    ok(profile.ok and 'class="fa fa-venus"' in profile.text, "member profile displays the saved gender icon")
    preview = member.get(f"{b.base}/{b.route('gender_id/2')}", timeout=20)
    ok(preview.ok and preview.json().get("gender") == "fa-venus", "gender preview route returns the correct icon")
    acp = member.get(f"{b.base}/adm/index.php?i=users&mode=profile&u=2&sid={sid}", timeout=20)
    ok(acp.ok and 'name="user_gender"' in acp.text, "ACP user profile displays the gender selector")


def check_autodbbackup(b: Board) -> None:
    """Save the ACP settings, run the backup cron three times and check retention and ACP Restore."""
    marker = "picoautodbbackup"  # kept by phpbbmodders/autodbbackup so older backups are still pruned
    on_storage = getattr(b, "version", "").startswith("4.")  # phpBB 4.0 keeps backups in its storage and backups table

    def backups() -> list:
        """Names of the backups phpBB knows about: the backups table on 4.0, store/ files on 3.3."""
        if on_storage:
            return sorted(r[0] for r in b.sql("SELECT filename FROM phpbb_backups"))
        out = b.php("foreach (glob($phpbb_root_path . 'store/backup_*') as $f) { echo basename($f), \"\\n\"; }")
        return sorted(line for line in out.splitlines() if line.startswith("backup_"))

    def config(name: str) -> str:
        rows = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = ?", (name,))
        return rows[0][0] if rows else ""

    admin = requests.Session()
    sid = b.login(admin, acp=True)
    mid = b.sql("SELECT module_id FROM phpbb_modules WHERE module_basename LIKE '%autodbbackup%' "
                "AND module_mode = 'settings'")
    ok(mid, "ACP module is installed")
    if not mid:
        return
    page_url = f"{b.base}/adm/index.php?i={mid[0][0]}&sid={sid}"
    page = admin.get(page_url, timeout=20)
    ok(page.ok and 'id="acp_auto_db_backup"' in page.text and "BUY_ME" not in page.text,
       "ACP settings page loads")

    # On MySQL and MariaDB the cron also optimizes fragmented tables first
    optimize = "1" if isinstance(b, SeedBoard) and board_database(b) in ("mysql", "mariadb") else "0"
    # Two hours from now, on the board's own clock
    when = json.loads(b.php("echo json_encode(getdate(time() + 7200));"))
    action, fields = form_fields(page.text, "acp_auto_db_backup")
    body = post_back(admin, f"{b.base}/adm", page_url, action, {
        **fields, "auto_db_backup_enable": "1", "auto_db_backup_filetype": "text",
        "auto_db_backup_optimize": optimize, "auto_db_backup_gc": "2", "auto_db_backup_gc_unit": "hours",
        "auto_db_backup_copies": "2", "auto_db_backup_day": str(when["mday"]),
        "auto_db_backup_month": str(when["mon"]), "auto_db_backup_year": str(when["year"]),
        "auto_db_backup_hour": str(when["hours"]), "auto_db_backup_minute": str(when["minutes"]),
        "submit": "Submit"})
    ok("Settings changed" in body or "settings changed" in body.lower(), "ACP saves the settings")
    saved = {k: config(f"auto_db_backup_{k}") for k in ("enable", "gc", "gc_unit", "copies", "optimize")}
    ok(saved == {"enable": "1", "gc": "7200", "gc_unit": "hours", "copies": "2", "optimize": optimize},
       f"settings stored: {saved}")
    chosen_start = int(b.php(f"echo mktime({when['hours']}, {when['minutes']}, 0, "
                             f"{when['mon']}, {when['mday']}, {when['year']});", check=True))
    ok(int(config("auto_db_backup_last_gc")) + 7200 == chosen_start,
       "ACP saves the exact chosen backup start on the board's clock")

    # A backup due in January must be selectable in December: next year is offered
    page = admin.get(page_url, timeout=20)
    ok(f'<option value="{when["year"] + 1}"' in page.text, "the next backup time offers next year too")
    # A file type the server can't write is refused and leaves the setting alone
    action, fields = form_fields(page.text, "acp_auto_db_backup")
    post_back(admin, f"{b.base}/adm", page_url, action, {
        **fields, "auto_db_backup_enable": "1", "auto_db_backup_filetype": "zip",
        "auto_db_backup_gc": "2", "auto_db_backup_gc_unit": "hours", "auto_db_backup_copies": "2",
        "auto_db_backup_day": str(when["mday"]), "auto_db_backup_month": str(when["mon"]),
        "auto_db_backup_year": str(when["year"]), "auto_db_backup_hour": str(when["hours"]),
        "auto_db_backup_minute": str(when["minutes"]), "submit": "Submit"})
    ok(config("auto_db_backup_filetype") == "text", "an unknown file type is refused")

    # A manual backup that retention must leave alone
    manual = "backup_1700000000_manualprobe00000000.sql"
    if on_storage:
        b.php(f"$s = $phpbb_container->get('storage.backup'); $s->write('{manual}', fopen('php://memory', 'rb'));"
              f"$db->sql_query('INSERT INTO ' . BACKUPS_TABLE . \" (filename) VALUES ('{manual}')\");", check=True)
    else:
        b.php(f"file_put_contents($phpbb_root_path . 'store/{manual}', '-- probe');", check=True)

    task = "phpbbmodders.autodbbackup.cron.task.auto_db_backup"
    for run in range(3):
        # Start several intervals late, away from a boundary, to detect cadence drift.
        anchor = int(b.php("echo time() - 3 * 7200 - 600;", check=True)) if run == 0 else 0
        b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = 'auto_db_backup_last_gc'",
              (str(anchor),))
        b.purge_cache()
        if run == 0:
            ready = b.php(f"$task = $phpbb_container->get('cron.manager')->find_task('{task}');"
                          "echo json_encode($task && $task->is_ready());", check=True)
            ok(json.loads(ready), "an overdue hourly backup is ready to run")
        out = b.cli("cron:run", task)
        ok("rror" not in out, f"cron run {run + 1} finished" + ("" if "rror" not in out else f": {out[-200:]}"))
        if run == 0:
            state = json.loads(b.php(
                f"$task = $phpbb_container->get('cron.manager')->find_task('{task}');"
                "echo json_encode([(int) $config['auto_db_backup_last_gc'], $task && $task->is_ready()]);",
                check=True))
            ok(state == [anchor + 3 * 7200, False], "a late hourly backup preserves its cadence and is no longer due")
        time.sleep(1.1)  # a new second, so each backup's timestamp differs
    auto = [f for f in backups() if marker in f]
    ok(len(auto) == 2, f"retention keeps the newest 2 automatic backups ({len(auto)} left)")
    ok(manual in backups(), "the manual backup is kept")
    ok(int(config("auto_db_backup_last_gc")) > 0, "the next backup time moved on after the run")
    logs = b.sql("SELECT COUNT(log_id) FROM phpbb_log WHERE log_operation = 'LOG_AUTO_DB_BACKUP'")
    ok(logs and int(logs[0][0]) >= 3, "each run is logged in the admin log")

    restore = admin.get(f"{b.base}/adm/index.php?i=acp_database&mode=restore&sid={sid}", timeout=20)
    # ACP Restore lists each backup by the SHA-1 of its file name
    ok(restore.ok and all(f'value="{hashlib.sha1(f.encode()).hexdigest()}"' in restore.text for f in auto),
       "ACP Restore lists the automatic backups")

    # Leave the board as it was: remove the probe and the backups this check made
    for name in auto + [manual]:
        if on_storage:
            b.php(f"$phpbb_container->get('storage.backup')->delete('{name}');"
                  f"$db->sql_query('DELETE FROM ' . BACKUPS_TABLE . \" WHERE filename = '{name}'\");")
        else:
            b.php(f"@unlink($phpbb_root_path . 'store/{name}');")
    if b.sql("SELECT 1 FROM phpbb_config WHERE config_name = 'auto_db_backup_directory'"):
        check_autodbbackup_directory(b, admin, page_url, when, task, marker, backups, config)
    b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'auto_db_backup_enable'")
    b.purge_cache()


def check_autodbbackup_directory(b: Board, admin: requests.Session, page_url: str, when: dict, task: str,
                                 marker: str, backups: Callable, config: Callable) -> None:
    """autodbbackup's optional private backup directory: ACP validation, cron writes there, retention, refusal."""
    def save(directory: str) -> None:
        action, fields = form_fields(admin.get(page_url, timeout=20).text, "acp_auto_db_backup")
        post_back(admin, f"{b.base}/adm", page_url, action, {
            **fields, "auto_db_backup_enable": "1", "auto_db_backup_filetype": "text",
            "auto_db_backup_optimize": "0", "auto_db_backup_gc": "2", "auto_db_backup_gc_unit": "hours",
            "auto_db_backup_copies": "2", "auto_db_backup_directory": directory,
            "auto_db_backup_day": str(when["mday"]), "auto_db_backup_month": str(when["mon"]),
            "auto_db_backup_year": str(when["year"]), "auto_db_backup_hour": str(when["hours"]),
            "auto_db_backup_minute": str(when["minutes"]), "submit": "Submit"})

    def custom_files(directory: str) -> list:
        out = b.php(f"foreach (glob('{directory}/backup_*') as $f) {{ echo basename($f), \"\\n\"; }}")
        return sorted(line for line in out.splitlines() if marker in line)

    def run_cron(times: int) -> None:
        for _ in range(times):
            b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'auto_db_backup_last_gc'")
            b.purge_cache()
            b.cli("cron:run", task)
            time.sleep(1.1)

    # A private directory the PHP process owns, outside the board and any web root. On a
    # seed-forum board it goes in BOARD_ROOT.outside (made by run_seed_board before the
    # server starts), which board-php.py mounts into MSSQL driver containers; each of
    # those has its own /tmp.
    outside = b.root.with_name(b.root.name + ".outside") if isinstance(b, SeedBoard) else None
    base = f"'{outside}'" if outside is not None and outside.is_dir() else "sys_get_temp_dir()"
    directory = b.php(f"$d = {base} . '/adb-check-' . bin2hex(random_bytes(4));"
                      "echo (mkdir($d, 0700) ? realpath($d) : '');").strip()
    ok(directory, f"made a private test directory ({directory})")
    if not directory:
        return
    try:
        save(str(b.root / "store"))
        ok(config("auto_db_backup_directory") == "", "ACP refuses a directory inside the board")
        # A real private directory whose path is longer than phpBB's 255-character config column
        long_dir = b.php(f"$d = '{directory}/' . str_repeat('a', 120) . '/' . str_repeat('b', 120);"
                         "echo (mkdir($d, 0700, true) && chmod(dirname($d), 0700) ? realpath($d) : '');").strip()
        if long_dir and len(long_dir) > 255:
            save(long_dir)
            ok(config("auto_db_backup_directory") == "", f"ACP refuses a {len(long_dir)}-character directory path")
            b.php(f"@rmdir('{long_dir}'); @rmdir(dirname('{long_dir}'));")
        save(directory)
        ok(config("auto_db_backup_directory") == directory, "ACP saves a private directory outside the board")
        before = backups()
        run_cron(3)
        ok(len(custom_files(directory)) == 2, f"backups go to the custom directory, newest 2 kept "
                                              f"({len(custom_files(directory))} there)")
        private = json.loads(b.php(
            f"$files = glob('{directory}/backup_*{marker}*.sql'); $private = count($files) > 0;"
            "foreach ($files as $file) { $private = $private && filesize($file) > 0 "
            "&& (fileperms($file) & 0777) === 0600; } echo json_encode($private);", check=True))
        ok(private, "custom backup archives are nonempty and have private 0600 permissions")
        ok(backups() == before, "no backup is left in phpBB's own backup location")
        # Opened to other users: refused at run time, logged, nothing written
        b.php(f"chmod('{directory}', 0777);", check=True)
        failed = int(b.sql("SELECT COUNT(log_id) FROM phpbb_log "
                           "WHERE log_operation = 'LOG_AUTO_DB_BACKUP_DIRECTORY_FAILED'")[0][0])
        kept = custom_files(directory)
        run_cron(1)
        ok(int(b.sql("SELECT COUNT(log_id) FROM phpbb_log "
                     "WHERE log_operation = 'LOG_AUTO_DB_BACKUP_DIRECTORY_FAILED'")[0][0]) == failed + 1
           and custom_files(directory) == kept, "a directory open to other users is refused and logged")
    finally:
        b.sql("UPDATE phpbb_config SET config_value = '' WHERE config_name = 'auto_db_backup_directory'")
        b.php(f"array_map('unlink', glob('{directory}/*')); @rmdir('{directory}');")
        b.purge_cache()


def check_elonw(b: Board) -> None:
    """Post external and same-site links, then check marking, new windows and the UCP setting in a browser."""
    # Only this check needs a browser
    from playwright.sync_api import TimeoutError as PlaywrightTimeout, sync_playwright

    forum = b.sql("SELECT forum_id FROM phpbb_posts WHERE post_id = 1")[0][0]
    external = "https://example.org/elonw-probe"
    internal = f"{b.base}/index.php"
    admin = requests.Session()
    sid = b.login(admin)
    page_url = f"{b.base}/posting.php?mode=post&f={forum}&sid={sid}"
    action, fields = form_fields(admin.get(page_url, timeout=20).text, "postform")
    title = "elonw probe " + secrets.token_hex(4)  # unique, so a rerun on the same board reads its own topic
    post_back(admin, b.base, page_url, action, {**fields, "subject": title, "post": "Submit",
                                                "message": f"[url]{external}[/url] and [url]{internal}[/url]"})
    topic = b.sql("SELECT topic_id FROM phpbb_topics WHERE topic_title = ?", (title,))
    ok(topic, "the probe topic was posted")
    if not topic:
        return
    topic_url = f"{b.base}/viewtopic.php?t={topic[0][0]}"
    ok("elonw.js" in requests.get(topic_url, timeout=20).text, "guests get the script by default")

    def external_stub(route) -> None:
        """Answer every request to another host locally, so nothing leaves the machine."""
        if route.request.url.startswith(b.base):
            route.continue_()
        else:
            route.fulfill(status=200, content_type="text/html", body="<p>stub</p>")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=[
            "--host-resolver-rules=MAP forum.tutorbrasil.com.br 127.0.0.1",
            "--no-proxy-server",
        ])
        try:
            context = browser.new_context()
            context.route("**/*", external_stub)
            context.add_cookies([{"name": c.name, "value": c.value, "url": b.base} for c in admin.cookies])
            page = context.new_page()
            page.goto(topic_url)
            ext_link = page.locator(f'.content a[href="{external}"]').first
            int_link = page.locator(f'.content a[href="{internal}"]').first
            ok("elonw" in (ext_link.get_attribute("class") or "") and ext_link.get_attribute("title"),
               "an external link in a post is marked, with a tooltip")
            hidden = ext_link.locator(".elonw-sr-only")
            ok(hidden.count() == 1 and hidden.inner_text().strip() == ext_link.get_attribute("title"),
               "the marked link carries the same text for screen readers")
            ok("elonw" not in (int_link.get_attribute("class") or ""), "a link to the board itself is not marked")
            # A script-driven link is left alone, and does not stop later external links (old NotInClass bug)
            page.evaluate("""() => { const a = document.createElement('a'); a.id = 'elonw-ignored';
                a.href = 'https://example.net/'; a.className = 'lightbox'; a.textContent = 'x';
                a.setAttribute('onclick', 'return false'); document.body.appendChild(a); }""")
            pages_before = len(context.pages)
            page.click("#elonw-ignored")
            page.wait_for_timeout(500)
            ok(len(context.pages) == pages_before and page.url.startswith(topic_url),
               "a script-driven external link is left alone")
            try:
                with context.expect_page(timeout=5000) as popup:
                    ext_link.click()
                opened = popup.value.url.startswith(external) and page.url.startswith(topic_url)
                popup.value.close()
            except PlaywrightTimeout:
                opened = False
                page.goto(topic_url)
            ok(opened, "an external link opens in a new window, also after a script-driven link was clicked")
            page.click(f'.content a[href="{internal}"]')
            page.wait_for_load_state()
            ok(len(context.pages) == 1 and page.url.startswith(internal),
               "a link to the board itself opens in the same window")
            check_elonw_public_suffix(b, browser)
        finally:
            browser.close()

    # The UCP setting: off removes the script, and any other value than 0 is stored as 1
    ucp = f"{b.base}/ucp.php?i=ucp_prefs&mode=personal&sid={sid}"
    for value, stored in (("0", "0"), ("-1", "1"), ("1", "1")):
        page = admin.get(ucp, timeout=20).text
        if value == "0":
            ok('name="elonw"' in page, "the UCP shows the setting")
        action, fields = form_fields(page, "ucp")
        # Send back every other setting as the form shows it
        current = {}
        for name, options in re.findall(r'(?s)<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>', page):
            chosen = re.search(r'<option[^>]*value="([^"]*)"[^>]*selected', options)
            if chosen:
                current[name] = chosen.group(1)
        current.update(re.findall(r'<input[^>]*type="text"[^>]*name="([^"]+)"[^>]*value="([^"]*)"', page))
        current.update(re.findall(r'<input[^>]*type="radio"[^>]*name="([^"]+)"[^>]*value="([^"]*)"[^>]*checked', page))
        # phpBB 3.3 selects the timezone with JavaScript, so the page marks none of them
        current["tz"] = b.sql("SELECT user_timezone FROM phpbb_users WHERE user_id = 2")[0][0] or "UTC"
        post_back(admin, b.base, ucp, action, {**fields, **current, "elonw": value, "submit": "Submit"})
        saved = b.sql("SELECT user_elonw FROM phpbb_users WHERE user_id = 2")
        ok(saved and str(saved[0][0]) == stored, f"the UCP stores {value} as {stored}")
        if value == "0":
            ok("elonw.js" not in admin.get(topic_url, timeout=20).text, "turning it off removes the script")


def check_elonw_public_suffix(b: Board, browser) -> None:
    """Classify same-suffix sites using the board's assets and exercise delegated clicks."""
    base = f"http://forum.tutorbrasil.com.br:{b.port}/"
    external = "https://noic.com.br/probe"
    internal = "https://www.tutorbrasil.com.br/probe"
    fixture = f"""<div class="content" id="elonw-probe">
        <a id="elonw-external" href="{external}">External link</a>
        <a id="elonw-internal" href="{internal}">Internal link</a>
        <a id="elonw-forum" class="forum_link" href="{external}">External forum link</a>
        </div>"""

    def local_only(route) -> None:
        """Serve board assets normally and answer other origins without network access."""
        if route.request.url.startswith(base):
            route.continue_()
        else:
            route.fulfill(status=200, content_type="text/html", body="<p>stub</p>")

    context = browser.new_context()
    try:
        context.route("**/*", local_only)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.add_init_script(f"""
            window.elonwProbeOpens = [];
            window.open = (url) => window.elonwProbeOpens.push(url);
            document.addEventListener('DOMContentLoaded', () => {{
                document.body.insertAdjacentHTML('beforeend', {json.dumps(fixture)});
                document.querySelector('#elonw-probe').addEventListener('click', (event) => event.preventDefault());
            }});
        """)
        response = page.goto(base + "index.php", wait_until="load", timeout=30000)
        ok(response and response.ok, "board index loads on the public-suffix fixture host")
        page.locator("#elonw-probe").wait_for()
        page.wait_for_function("() => window.jQuery && window.jQuery.isReady")
        # Run after the extension's jQuery-ready callback has classified the fixture.
        page.evaluate("() => new Promise(resolve => window.jQuery(() => resolve()))")
        ok(page.locator("#elonw-external.elonw").count() == 1, "unrelated .com.br link is marked external")
        ok(page.locator("#elonw-internal.elonw").count() == 0, "same-site subdomain is unmarked")
        page.locator("#elonw-external").click()
        page.locator("#elonw-internal").click()
        ok(page.evaluate("window.elonwProbeOpens") == [external],
           "only the unrelated .com.br site opens a new window")
        page.locator("#elonw-forum").click()
        ok(page.evaluate("window.elonwProbeOpens") == [external, external],
           "an unrelated .com.br forum link opens a new window")
        ok(not errors, "no public-suffix fixture JavaScript errors" + (f": {errors[0]}" if errors else ""))
    finally:
        context.close()


def check_seenotes(b: Board) -> None:
    """Set up a reason, give it to a member with BBCode notes, and check who sees the reason line where."""
    poster = b.sql("SELECT p.post_id, p.topic_id, p.poster_id, u.username FROM phpbb_posts p "
                   "JOIN phpbb_users u ON u.user_id = p.poster_id WHERE p.poster_id NOT IN (1, 2) "
                   "AND p.post_visibility = 1 ORDER BY p.post_id")
    ok(poster, "the board has a post by a member other than the admin")
    if not poster:
        return
    post_id, topic_id, member_id, member_name = poster[0]
    starters = [row[0] for row in b.sql("SELECT reason_title FROM phpbb_seenotes_reasons ORDER BY reason_order")]
    ok(starters[:7] == ["Moderation queue", "Spam watch", "Warez", "Conduct", "Possible returning member",
                        "Staff in contact", "General"], "enabling the extension adds the seven starter reasons")
    admin = requests.Session()
    sid = b.login(admin, acp=True)
    acp = f"{b.base}/adm/index.php?i=-phpbbmodders-seenotes-acp-main_module&sid={sid}"

    # ACP: settings, then a reason; a missing description is refused while required
    page_url = f"{acp}&mode=settings"
    action, fields = form_fields(admin.get(page_url, timeout=20).text, "acp_seenotes_settings")
    post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "seenotes_label": "STAFF NOTE",
              "seenotes_require_description": "1", "seenotes_allow_hard_delete": "1", "submit": "Submit"})
    saved = dict(b.sql("SELECT config_name, config_value FROM phpbb_config WHERE config_name LIKE 'seenotes_%'"))
    ok(saved.get("seenotes_label") == "STAFF NOTE" and saved.get("seenotes_allow_hard_delete") == "1",
       "the ACP settings are saved")
    title = "Queue " + secrets.token_hex(3)
    page_url = f"{acp}&mode=reasons&action=add"
    action, fields = form_fields(admin.get(page_url, timeout=20).text, "acp_seenotes_reason")
    body = post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "reason_title": title,
                     "reason_description": "", "reason_color": "#0055aa", "submit": "Submit"})
    ok("Enter a description" in body and not b.sql("SELECT 1 FROM phpbb_seenotes_reasons WHERE reason_title = ?",
                                                    (title,)), "a reason without the required description is refused")
    action, fields = form_fields(admin.get(page_url, timeout=20).text, "acp_seenotes_reason")
    post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "reason_title": title,
              "reason_description": "Approve first", "reason_color": "#0055aa", "submit": "Submit"})
    reason = b.sql("SELECT reason_id, reason_color FROM phpbb_seenotes_reasons WHERE reason_title = ?", (title,))
    ok(reason and reason[0][1] == "0055AA", "the ACP adds a reason with its color")
    if not reason:
        return
    reason_id = reason[0][0]

    # MCP: give the member the reason, then write a note with a quote
    mcp = (f"{b.base}/mcp.php?i=-phpbbmodders-seenotes-mcp-main_module&mode=notes&u={member_id}&sid={sid}")
    action, fields = form_fields(admin.get(mcp, timeout=20).text, "seenotes-add-entry")
    post_back(admin, b.base, mcp, action, {**fields, "reason_id": str(reason_id), "entry_current": "1"})
    entry = b.sql("SELECT entry_id, entry_current FROM phpbb_seenotes_entries WHERE user_id = ? AND reason_id = ?",
                  (member_id, reason_id))
    ok(entry and str(entry[0][1]) == "1", "the MCP gives the member the reason as current")
    if not entry:
        return
    entry_id = entry[0][0]
    page = admin.get(mcp, timeout=20).text
    ok('id="message"' in page and "bbstyle(" in page, "the note form has the BBCode buttons")
    action, fields = form_fields(page, "postform")
    note = '[quote="admin"]Please stop double posting.[/quote]Sent as a PM.'
    post_back(admin, b.base, mcp, action, {**fields, "entry_id": str(entry_id), "message": note,
              "submit_note": "Save note"})
    stored = b.sql("SELECT note_id, note_text FROM phpbb_seenotes_notes WHERE entry_id = ?", (entry_id,))
    ok(stored and "<QUOTE" in stored[0][1], "the note is stored with its quote parsed")
    if not stored:
        return
    note_id = stored[0][0]
    page = admin.get(mcp, timeout=20).text
    ok("<blockquote" in page and "Please stop double posting." in page, "the MCP shows the note's quote")

    # Edit, then the reason line for staff, and not for guests or members
    edit_url = f"{mcp}&action=edit_note&note_id={note_id}"
    action, fields = form_fields(admin.get(edit_url, timeout=20).text, "postform")
    post_back(admin, b.base, edit_url, action, {**fields, "message": note + " Edited.", "submit_note": "Save note"})
    edited = b.sql("SELECT note_edit_user_name FROM phpbb_seenotes_notes WHERE note_id = ?", (note_id,))
    ok(edited and edited[0][0] == "admin", "editing a note records who edited it")
    pages = {
        "the topic page": f"{b.base}/viewtopic.php?t={topic_id}",
        "the profile": f"{b.base}/memberlist.php?mode=viewprofile&u={member_id}",
        "the MCP post details": f"{b.base}/mcp.php?i=main&mode=post_details&p={post_id}&sid={sid}",
        "the MCP topic view": f"{b.base}/mcp.php?i=main&mode=topic_view&t={topic_id}&sid={sid}",
    }
    for where, url in pages.items():
        html = admin.get(url, timeout=20).text
        ok("STAFF NOTE" in html and title in html and "(1)" in html, f"staff see the reason line on {where}")
    password = "Pw-" + secrets.token_hex(8)
    viewer_name = "seenotes_viewer_" + secrets.token_hex(3)
    viewer_id = b.add_user(viewer_name, password)
    viewer = requests.Session()
    b.login(viewer, viewer_name, password)
    for who, session in (("guests", requests.Session()), ("members", viewer)):
        html = session.get(pages["the topic page"], timeout=20).text + \
            session.get(pages["the profile"], timeout=20).text
        ok(title not in html and "STAFF NOTE" not in html, f"{who} do not see the reason line")
        ok("seenotes-mcp-main_module" not in html, f"{who} get no notes button or profile link")

    # ACP > Manage users shows the same records
    users = f"{b.base}/adm/index.php?i=users&mode=seenotes&u={member_id}&sid={sid}"
    html = admin.get(users, timeout=20).text
    ok(title in html and "Please stop double posting." in html, "ACP Manage users shows the reasons and notes")

    # Delete the note through the confirm box, then log entries
    delete_url = f"{mcp}&action=delete_note&note_id={note_id}"
    action, fields = form_fields(admin.get(delete_url, timeout=20).text, "confirm")
    post_back(admin, b.base, delete_url, action, {**fields, "confirm": "Yes"})
    ok(not b.sql("SELECT 1 FROM phpbb_seenotes_notes WHERE note_id = ?", (note_id,)),
       "deleting a note asks to confirm, then deletes it")
    logged = {row[0] for row in b.sql("SELECT log_operation FROM phpbb_log WHERE log_operation LIKE 'LOG_SEENOTES_%'")}
    ok({"LOG_SEENOTES_ENTRY_ADDED", "LOG_SEENOTES_NOTE_ADDED", "LOG_SEENOTES_NOTE_EDITED",
        "LOG_SEENOTES_NOTE_DELETED", "LOG_SEENOTES_REASON_ADDED"} <= logged, "every change is logged")

    # Deleting a member deletes the records about them
    b.php(f"$e = $phpbb_container->get('phpbbmodders.seenotes.manager')->add_entry({viewer_id}, {reason_id}, true);"
          f"user_delete('remove', {viewer_id});", check=True)
    ok(not b.sql("SELECT 1 FROM phpbb_seenotes_entries WHERE user_id = ?", (viewer_id,)),
       "deleting a member deletes their entries")

    # Hard delete: two screens, the reason's name typed; a wrong name deletes nothing
    page_url = f"{acp}&mode=reasons&action=delete&id={reason_id}"

    def delete_with_name(name: str) -> str:
        """Go through both delete screens, typing a name on the second; return the second screen."""
        action, fields = form_fields(admin.get(page_url, timeout=20).text, "acp_seenotes_delete")
        step2 = post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "submit": "Continue"})
        action, fields = form_fields(step2, "acp_seenotes_delete")
        post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "confirm_name": name, "submit": "Delete"})
        return step2

    ok('name="confirm_name"' in delete_with_name("wrong"), "the second delete screen asks for the reason's name")
    ok(b.sql("SELECT 1 FROM phpbb_seenotes_reasons WHERE reason_id = ?", (reason_id,)),
       "a wrong name deletes nothing")
    delete_with_name(title)
    ok(not b.sql("SELECT 1 FROM phpbb_seenotes_reasons WHERE reason_id = ?", (reason_id,))
       and not b.sql("SELECT 1 FROM phpbb_seenotes_entries WHERE reason_id = ?", (reason_id,)),
       "typing the name deletes the reason with its entries")

    # Without a current reason nothing shows, but staff keep the notes button and profile link,
    # which open the Give a reason form; members and guests get neither
    topic = admin.get(pages["the topic page"], timeout=20).text
    profile = admin.get(pages["the profile"], timeout=20).text
    ok("STAFF NOTE" not in profile, "a member without a current reason shows no reason line")
    to_form = r'href="[^"]*mode=notes&amp;u=%s[^"]*#seenotes-add-entry"' % member_id
    ok(re.search(r'<a %s[^>]*class="button button-icon-only"' % to_form, topic),
       "the notes button next to the member's post opens the Give a reason form")
    ok(re.search(r'<dd><a %s>' % to_form, profile), "the profile's Moderator notes link opens the Give a reason form")


def check_prunenotifications(b: Board) -> None:
    """Prune a dormant member's notifications from the ACP in batches and by cron, and optimize the table."""
    def config(name: str) -> str:
        rows = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = ?", (name,))
        return rows[0][0] if rows else ""

    def notifications(user_id: int) -> int:
        return int(b.sql("SELECT COUNT(notification_id) FROM phpbb_notifications WHERE user_id = ?", (user_id,))[0][0])

    def add_notifications(user_id: int, count: int) -> None:
        b.php("for ($i = 0; $i < %d; $i++) { $db->sql_query('INSERT INTO ' . NOTIFICATIONS_TABLE . ' '"
              " . $db->sql_build_array('INSERT', ['notification_type_id' => 1, 'item_id' => $i + 1,"
              " 'item_parent_id' => 0, 'user_id' => %d, 'notification_read' => 0, 'notification_time' => 1000,"
              " 'notification_data' => ''])); }" % (count, user_id), check=True)

    def logged(operation: str) -> int:
        return int(b.sql("SELECT COUNT(log_id) FROM phpbb_log WHERE log_operation = ?", (operation,))[0][0])

    def follow_refresh(body: str) -> tuple:
        """Follow the ACP's meta refreshes through the prune batches; return (last page, requests)."""
        requests_made = 1
        while requests_made <= 20:
            m = re.search(r'http-equiv="refresh" content="\d+;\s*url=([^"]+)"', body)
            if not m:
                break
            url = m.group(1).replace("&amp;", "&")
            body = admin.get(url if url.startswith("http") else f"{b.base}/adm/" + url.lstrip("./"), timeout=60).text
            requests_made += 1
        return body, requests_made

    admin = requests.Session()
    sid = b.login(admin, acp=True)
    mid = b.sql("SELECT module_id FROM phpbb_modules WHERE module_basename LIKE '%prunenotifications%' "
                "AND module_mode = 'settings'")
    ok(mid, "ACP module is installed")
    if not mid:
        return
    page_url = f"{b.base}/adm/index.php?i={mid[0][0]}&mode=settings&sid={sid}"
    page = admin.get(page_url, timeout=20)
    ok(page.ok and 'id="prunenotifications_settings"' in page.text, "ACP page loads")

    # A member who last visited long ago, and the admin as an active member
    candidates = b.sql("SELECT user_id, user_lastvisit, user_regdate FROM phpbb_users "
                       "WHERE user_type IN (0, 1) AND user_id <> 2 ORDER BY user_id")
    ok(candidates, "the board has a member to make dormant")
    if not candidates:
        return
    dormant, old_lastvisit, old_regdate = int(candidates[0][0]), candidates[0][1], candidates[0][2]
    b.sql("UPDATE phpbb_users SET user_lastvisit = 1000, user_regdate = 1000 WHERE user_id = ?", (dormant,))
    try:
        add_notifications(dormant, 250)
        add_notifications(2, 5)
        admin_before = notifications(2)

        # Settings: two years, batches of 100, optimize after pruning
        action, fields = form_fields(page.text, "prunenotifications_settings")
        body = post_back(admin, f"{b.base}/adm", page_url, action, {
            **fields, "prunenotifications_days": "730", "prunenotifications_batch": "100",
            "prunenotifications_cron_enable": "0", "prunenotifications_auto_optimize": "1", "submit": "Submit"})
        ok("settings saved" in body.lower(), "ACP saves the settings")
        saved = {k: config(f"prunenotifications_{k}") for k in ("days", "batch", "cron_enable", "auto_optimize")}
        ok(saved == {"days": "730", "batch": "100", "cron_enable": "0", "auto_optimize": "1"}, f"settings stored: {saved}")

        # Out-of-range values are refused
        page = admin.get(page_url, timeout=20)
        action, fields = form_fields(page.text, "prunenotifications_settings")
        body = post_back(admin, f"{b.base}/adm", page_url, action, {
            **fields, "prunenotifications_days": "1", "prunenotifications_batch": "100",
            "prunenotifications_cron_enable": "0", "prunenotifications_auto_optimize": "1", "submit": "Submit"})
        ok("must be from" in body and config("prunenotifications_days") == "730", "an out-of-range period is refused")

        page = admin.get(page_url, timeout=20)
        ok(re.search(r"<strong>2\d\d</strong>", page.text), "the page counts the dormant member's notifications")

        # Prune now: confirm, then three batches of up to 100
        action, fields = form_fields(page.text, "prunenotifications_actions")
        body = post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "prune": "Prune now"})
        ok('id="confirm"' in body, "Prune now asks for confirmation")
        action, fields = form_fields(body, "confirm")
        body = post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "confirm": "Yes"})
        body, requests_made = follow_refresh(body)
        ok("form was invalid" not in body.lower(), f"no 'invalid form' error ({requests_made} requests)")
        ok(requests_made >= 3, f"the prune ran in batches ({requests_made} requests)")
        ok(notifications(dormant) == 0, f"the dormant member's notifications are gone ({notifications(dormant)} left)")
        ok(notifications(2) == admin_before, "the active member's notifications are kept")
        ok(logged("LOG_PRUNENOTIFICATIONS_PRUNED") >= 1, "the prune is in the admin log")
        ok(logged("LOG_PRUNENOTIFICATIONS_OPTIMIZED") >= 1 and int(config("prunenotifications_last_optimize")) > 0,
           "the table was optimized after pruning" + ("" if "optimized" in body else f": {page_text(body)[-200:]}"))

        # Optimize now, from its own button
        page = admin.get(page_url, timeout=20)
        action, fields = form_fields(page.text, "prunenotifications_actions")
        body = post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "optimize": "Optimize now"})
        action, fields = form_fields(body, "confirm")
        body = post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "confirm": "Yes"})
        ok("table was optimized" in body, "Optimize now works on this database"
           + ("" if "table was optimized" in body else f": {page_text(body)[-200:]}"))

        # Cron: a full batch, then the rest with one log entry
        add_notifications(dormant, 150)
        b.sql("UPDATE phpbb_config SET config_value = '1' WHERE config_name = 'prunenotifications_cron_enable'")
        task = "cron.task.phpbbmodders.prunenotifications.prune"
        for run in range(2):
            b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name = 'prunenotifications_next_run'")
            b.purge_cache()
            out = b.cli("cron:run", task)
            ok("rror" not in out, f"cron run {run + 1} finished" + ("" if "rror" not in out else f": {out[-200:]}"))
        ok(notifications(dormant) == 0, f"cron deleted the rest ({notifications(dormant)} left)")
        ok(logged("LOG_PRUNENOTIFICATIONS_CRON") == 1, "cron logs once, after the backlog is cleared")
        ok(int(config("prunenotifications_next_run")) > int(b.php("echo time();")) + 3600,
           "cron waits a day once nothing is left")
    finally:
        b.sql("DELETE FROM phpbb_notifications WHERE notification_time = 1000 AND user_id IN (?, 2)", (dormant,))
        b.sql("UPDATE phpbb_users SET user_lastvisit = ?, user_regdate = ? WHERE user_id = ?",
              (old_lastvisit, old_regdate, dormant))
        b.sql("UPDATE phpbb_config SET config_value = '0' WHERE config_name IN "
              "('prunenotifications_cron_enable', 'prunenotifications_auto_optimize')")
        b.purge_cache()


TH_EXT = "thcheck/demo"
TH_LANG_HEAD = ("<?php\nif (!defined('IN_PHPBB'))\n{\n\texit;\n}\n\nif (empty($lang) || !is_array($lang))\n{\n"
                "\t$lang = [];\n}\n\n$lang = array_merge($lang, [\n")


def php_str(text: str) -> str:
    """A PHP single-quoted string literal, so nothing in the text is interpolated."""
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def th_fixture_php(version: str, entries: str) -> str:
    """PHP that (re)creates the thcheck/demo fixture extension at a version, deleting the old folder first
    the way an administrator replaces an extension, and adds a test "sv" language when the board lacks one."""
    composer = json.dumps({"name": TH_EXT, "type": "phpbb-extension", "version": version,
                           "license": "GPL-2.0-only", "authors": [{"name": "feature check"}],
                           "require": {"php": ">=7.2"},
                           "extra": {"display-name": "Translation Check Fixture",
                                     "soft-require": {"phpbb/phpbb": ">=3.3.0"}}})
    lang_file = TH_LANG_HEAD + entries + "]);\n"
    ext_php = "<?php\nnamespace thcheck\\demo;\n\nclass ext extends \\phpbb\\extension\\base\n{\n}\n"
    return (
        "$dir = 'ext/thcheck/demo';"
        "if (is_dir($dir)) { $it = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($dir, FilesystemIterator::SKIP_DOTS), RecursiveIteratorIterator::CHILD_FIRST);"
        " foreach ($it as $f) { $f->isDir() ? rmdir($f) : unlink($f); } rmdir($dir); }"
        "mkdir($dir . '/language/en', 0777, true);"
        f"file_put_contents($dir . '/composer.json', {php_str(composer)});"
        f"file_put_contents($dir . '/ext.php', {php_str(ext_php)});"
        f"file_put_contents($dir . '/language/en/common.php', {php_str(lang_file)});"
        "chmod($dir . '/language', 0777);"
        "if (!is_dir('language/sv')) { $src = 'language/en/'; mkdir('language/sv', 0777);"
        " $it = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($src, FilesystemIterator::SKIP_DOTS), RecursiveIteratorIterator::SELF_FIRST);"
        " foreach ($it as $f) { $t = 'language/sv/' . substr($f->getPathname(), strlen($src)); $f->isDir() ? mkdir($t, 0777, true) : copy($f, $t); }"
        " file_put_contents('language/sv/iso.txt', \"Swedish\\nSvenska (test copy)\\nfeature check\\n\"); }"
        "$r = $db->sql_query(\"SELECT lang_id FROM \" . LANG_TABLE . \" WHERE lang_iso = 'sv'\");"
        "if (!$db->sql_fetchfield('lang_id')) { $db->sql_query('INSERT INTO ' . LANG_TABLE . ' ' . $db->sql_build_array('INSERT',"
        " ['lang_iso' => 'sv', 'lang_dir' => 'sv', 'lang_english_name' => 'Swedish', 'lang_local_name' => 'Svenska (test copy)', 'lang_author' => 'feature check'])); }"
        "echo 'fixture ok';"
    )


def check_translationhelper(b: Board) -> None:
    """phpbbmodders/translationhelper: translate a fixture extension in the ACP (tricky text stays text), then
    replace the extension's folder with a new version as an upgrade does: the saved translation is put back
    from store/, a notice says so, and the string whose English changed shows its old and new English."""
    out = b.php(th_fixture_php("1.0.0", "\t'TH_WELCOME' => 'Welcome, %s!',\n\t'TH_RULES' => 'Read the <b>rules</b>.',\n"
                                        "\t'TH_POSTS' => [1 => '%d post', 2 => '%d posts'],\n"))
    ok("fixture ok" in out, "the fixture extension and test language are set up")
    b.purge_cache()
    admin = requests.Session()
    sid = b.login(admin, acp=True)
    acp = f"{b.base}/adm/index.php?i=-phpbbmodders-translationhelper-acp-main_module&mode=extensions&lang=sv&sid={sid}"

    overview = admin.get(acp, timeout=30).text
    ok("Translation Check Fixture" in overview, "the extensions page lists the fixture extension")

    page_url = f"{acp}&action=edit&ext={TH_EXT}&file=common.php"
    page = admin.get(page_url, timeout=30).text
    action, fields = form_fields(page, "translationhelper_edit")
    keys = {name: html.unescape(value) for name, value in fields.items() if name.startswith("key[")}
    ok(len(keys) == 4, f"the editor shows the four untranslated strings ({len(keys)})")
    texts = {
        '["TH_WELCOME"]': "Välkommen, %s!",
        '["TH_RULES"]': "Läs <b>reglerna</b>. It's \\ <?php echo 'x'; ?>",
        '["TH_POSTS",1]': "%d inlägg",
        '["TH_POSTS",2]': "%d inlägg",
    }
    data = {name: value for name, value in fields.items() if not name.startswith("key[")}
    for name, path_key in keys.items():
        data[name] = path_key
        data["text" + name[3:]] = texts.get(path_key, "")
    data["save"] = "Save translation"
    body = post_back(admin, f"{b.base}/adm", page_url, action, data)
    ok("saved and written to the board" in body, "saving writes the translation to the board")

    read = ("$lang = []; include 'ext/thcheck/demo/language/sv/common.php'; echo json_encode($lang);")
    written = b.php(read).strip().splitlines()
    lang = json.loads(written[-1]) if written else {}
    ok(lang.get("TH_RULES") == texts['["TH_RULES"]'] and lang.get("TH_POSTS", {}).get("2") == "%d inlägg",
       "the written language file gives back exactly what was typed")
    saved = b.php("echo is_file('store/phpbbmodders_translationhelper/translations/thcheck/demo/sv.json') ? 'yes' : 'no';")
    ok(saved.strip().endswith("yes"), "a copy of the translation is saved in store/")

    # Older English versions: a release ZIP, then loose language files, in the one upload field
    versions_url = f"{acp}&action=versions&ext={TH_EXT}"
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w") as archive:
        archive.writestr("demo-0.9.0/composer.json", json.dumps({"name": TH_EXT, "type": "phpbb-extension"}))
        archive.writestr("demo-0.9.0/language/en/common.php", TH_LANG_HEAD + "\t'TH_WELCOME' => 'Hello, %s!',\n]);\n")
    for label, files in (
        ("0.9.0", [("english_files[]", ("demo-0.9.0.zip", zip_buffer.getvalue(), "application/zip"))]),
        ("0.8.0", [("english_files[]", ("common.php", TH_LANG_HEAD + "\t'TH_WELCOME' => 'Hi, %s!',\n]);\n", "text/plain")),
                   ("english_files[]", ("info.php", TH_LANG_HEAD + "\t'TH_INFO' => 'Info',\n]);\n", "text/plain"))]),
    ):
        action, fields = form_fields(admin.get(versions_url, timeout=30).text, "translationhelper_upload")
        time.sleep(1.1)
        body = admin.post(f"{b.base}/adm/" + action.lstrip("./"), data={**fields, "version": label, "upload": "Upload"},
                          files=files, timeout=30).text
        added = b.sql("SELECT COUNT(*) FROM phpbb_translationhelper_snapshots s JOIN phpbb_translationhelper_strings t "
                      "ON t.snapshot_id = s.snapshot_id WHERE s.ext_name = ? AND s.ext_version = ? "
                      "AND s.snapshot_source = 'upload'", (TH_EXT, label))
        expected = 1 if label == "0.9.0" else 2
        ok("were added" in body and added and int(added[0][0]) == expected,
           f"uploading {'a release ZIP' if label == '0.9.0' else 'two language files'} adds version {label}")

    # Upgrade: the folder is replaced by 1.1.0, which changes one English string and has no Swedish files
    b.php(th_fixture_php("1.1.0", "\t'TH_WELCOME' => 'Welcome back, %s!',\n\t'TH_RULES' => 'Read the <b>rules</b>.',\n"
                                  "\t'TH_POSTS' => [1 => '%d post', 2 => '%d posts'],\n\t'TH_NEW' => 'New string',\n"))
    gone = b.php("echo is_file('ext/thcheck/demo/language/sv/common.php') ? 'there' : 'gone';")
    ok(gone.strip().endswith("gone"), "the upgrade removed the Swedish file")
    overview = admin.get(acp, timeout=30).text
    ok("translation put back for Translation Check Fixture" in overview, "the extensions page says it was put back")
    restored = b.php(read).strip().splitlines()
    lang = json.loads(restored[-1]) if restored else {}
    ok(lang.get("TH_WELCOME") == "Välkommen, %s!" and lang.get("TH_NEW") == "New string",
       "the translation is back, with English for the new string")
    page = admin.get(page_url, timeout=30).text
    ok("English changed" in page and "Welcome, %s!" in page and "Welcome back, %s!" in page,
       "the changed string shows its old and new English")
    ok("&lt;b&gt;rules&lt;/b&gt;" in admin.get(page_url + "&filter=all", timeout=30).text,
       "English text is shown escaped, not as HTML")

    # The fixture extension and its saved translation are files, which a database reset does not undo
    b.php("foreach (['ext/thcheck', 'store/phpbbmodders_translationhelper/translations/thcheck'] as $dir) {"
          "if (!is_dir($dir)) { continue; }"
          "$it = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($dir, FilesystemIterator::SKIP_DOTS), RecursiveIteratorIterator::CHILD_FIRST);"
          "foreach ($it as $f) { $f->isDir() ? rmdir($f) : unlink($f); } rmdir($dir); }")


TTT_FIXTURE_PHP = (
    # Titania permissions for the test moderator, given directly so no role has to change
    "$mod = (int) $argv_mod;"
    "$r = $db->sql_query('SELECT auth_option_id FROM ' . ACL_OPTIONS_TABLE . \" WHERE auth_option \" . $db->sql_like_expression('u_titania' . $db->get_any_char()));"
    "$rows = [];"
    "while ($o = $db->sql_fetchrow($r)) { $rows[] = ['user_id' => $mod, 'forum_id' => 0, 'auth_option_id' => (int) $o['auth_option_id'], 'auth_role_id' => 0, 'auth_setting' => 1]; }"
    "$db->sql_freeresult($r);"
    "$db->sql_query('DELETE FROM ' . ACL_USERS_TABLE . ' WHERE user_id = ' . $mod . ' AND forum_id = 0');"
    "$db->sql_multi_insert(ACL_USERS_TABLE, $rows);"
    "$auth->acl_clear_prefetch();"
    # A public forum guests can see and read
    "$readers = $auth->acl_get_list(ANONYMOUS, 'f_read'); $listers = $auth->acl_get_list(ANONYMOUS, 'f_list');"
    "$r = $db->sql_query('SELECT forum_id FROM ' . FORUMS_TABLE . \" WHERE forum_type = \" . FORUM_POST . \" AND forum_password = '' ORDER BY left_id\");"
    "$forum_id = 0;"
    "while ($f = $db->sql_fetchrow($r)) { $id = (int) $f['forum_id'];"
    " if (in_array(ANONYMOUS, $readers[$id]['f_read'] ?? []) && in_array(ANONYMOUS, $listers[$id]['f_list'] ?? [])) { $forum_id = $id; break; } }"
    "$db->sql_freeresult($r);"
    # A category, an approved public contribution, and its author profile. Their TEXT columns have no
    # default, which MySQL and MariaDB refuse, so every one is given.
    "$r = $db->sql_query('SELECT MAX(right_id) AS r FROM customisation_categories'); $right = (int) $db->sql_fetchfield('r'); $db->sql_freeresult($r);"
    "$db->sql_query('INSERT INTO customisation_categories ' . $db->sql_build_array('INSERT', ['parent_id' => 0, 'left_id' => $right + 1, 'right_id' => $right + 2,"
    " 'category_type' => 8, 'category_name' => 'Transfer Check', 'category_name_clean' => 'transfer-check', 'category_desc' => '', 'category_contribs' => 1]));"
    "$category = (int) $db->sql_nextid();"
    "$db->sql_query('INSERT INTO customisation_contribs ' . $db->sql_build_array('INSERT', ['contrib_user_id' => 2, 'contrib_type' => 8,"
    " 'contrib_name' => 'Transfer Check', 'contrib_name_clean' => 'transfer-check', 'contrib_desc' => 'Feature check fixture.',"
    " 'contrib_status' => 2, 'contrib_visible' => 1, 'contrib_categories' => (string) $category, 'contrib_creation_time' => time(), 'contrib_last_update' => time()]));"
    "$contrib = (int) $db->sql_nextid();"
    "$db->sql_query('INSERT INTO customisation_contrib_in_categories ' . $db->sql_build_array('INSERT', ['contrib_id' => $contrib, 'category_id' => $category]));"
    "$r = $db->sql_query('SELECT user_id FROM customisation_authors WHERE user_id = 2');"
    "if (!$db->sql_fetchrow($r)) { $db->sql_query('INSERT INTO customisation_authors ' . $db->sql_build_array('INSERT', ['user_id' => 2, 'author_contribs' => 1, 'author_desc' => ''])); }"
    "$db->sql_freeresult($r);"
    # Two forum topics of three posts each, written as the board admin
    "require_once 'includes/functions_posting.php';"
    "$r = $db->sql_query('SELECT * FROM ' . USERS_TABLE . ' WHERE user_id = 2'); $user->data = array_merge($user->data, $db->sql_fetchrow($r)); $db->sql_freeresult($r);"
    "$auth->acl($user->data);"
    "$topics = [];"
    "foreach (['Transfer check replies', 'Transfer check copy'] as $title) { $topic_id = 0; $posts = [];"
    " foreach (['opening post', 'first reply', 'second reply'] as $i => $text) {"
    "  $message = $title . ': ' . $text; $uid = $bitfield = ''; $flags = 0; generate_text_for_storage($message, $uid, $bitfield, $flags, true, true, true);"
    "  $data = ['forum_id' => $forum_id, 'topic_id' => $topic_id, 'topic_title' => $title, 'icon_id' => 0, 'enable_bbcode' => true, 'enable_smilies' => true,"
    "   'enable_urls' => true, 'enable_sig' => false, 'message' => $message, 'message_md5' => md5($message), 'bbcode_bitfield' => $bitfield, 'bbcode_uid' => $uid,"
    "   'post_edit_locked' => 0, 'force_approved_state' => ITEM_APPROVED, 'enable_indexing' => true, 'notify' => false, 'notify_set' => false, 'post_time' => time() - 100 + $i];"
    "  $poll = []; submit_post($topic_id ? 'reply' : 'post', $title, '', POST_NORMAL, $poll, $data);"
    "  $topic_id = (int) $data['topic_id']; $posts[] = (int) $data['post_id']; }"
    " $topics[] = ['topic' => $topic_id, 'posts' => $posts]; }"
    "echo json_encode(['forum' => $forum_id, 'contrib' => $contrib, 'topics' => $topics]);"
)


def check_titaniatopictransfer(b: Board) -> None:
    """phpbbmodders/titaniatopictransfer: a moderator moves a reply from a forum topic to a new Titania support
    topic through the Quick-mod transfer page, then copies a whole topic and closes the original; guests are
    refused, and a bad selection shows a translated error without changing anything."""
    mod_pw = secrets.token_urlsafe(12)
    mod_id = b.add_user("ttmod", mod_pw)
    b.php(f"group_user_add(4, [{mod_id}]);")  # Global moderators: m_move, m_delete, m_lock
    out = b.php(f"$argv_mod = {mod_id};" + TTT_FIXTURE_PHP).strip().splitlines()
    fixture = json.loads(out[-1]) if out and out[-1].startswith("{") else {}
    ok(fixture.get("forum") and fixture.get("contrib") and len(fixture.get("topics", [])) == 2,
       "a public forum, an approved contribution and two forum topics are set up"
       + ("" if fixture else f": {' '.join(out)[-300:]}"))
    if not fixture:
        return
    b.purge_cache()
    first, second = fixture["topics"]

    mod = requests.Session()
    b.login(mod, "ttmod", mod_pw)
    ok("Transfer to Titania support" in mod.get(f"{b.base}/viewtopic.php?t={first['topic']}", timeout=30).text,
       "the topic's Quick-mod tools offer the transfer")
    page_url = f"{b.base}/" + b.route(f"titania-transfer/{first['topic']}")
    ok(requests.get(page_url, timeout=30).status_code == 403, "guests are refused the transfer page")
    page = mod.get(page_url, timeout=30).text
    ok(all(f'value="{post_id}"' in page for post_id in first["posts"]), "the transfer page lists the topic's posts")

    # A copy needs the whole topic: translated error, nothing changes
    action, fields = form_fields(page, "titania_transfer")
    body = post_back(mod, b.base, page_url, action, {**fields, "posts[]": [first["posts"][2]], "copy_topic": "1",
                                                    "contribution_id": str(fixture["contrib"]), "reason": "x",
                                                    "submit": "1"})
    ok("Copy and close needs every post in the topic to be selected." in body,
       "copying part of a topic shows a translated error")

    # Move one reply to a new support topic
    action, fields = form_fields(mod.get(page_url, timeout=30).text, "titania_transfer")
    time.sleep(1.1)
    moved = mod.post(page_url if not action else f"{b.base}/" + action.lstrip("./"),
                     data={**fields, "posts[]": [first["posts"][2]], "contribution_id": str(fixture["contrib"]),
                           "submit": "1"}, timeout=60)
    ok("/db/" in moved.url and moved.status_code == 200, f"the transfer ends on the Titania support topic ({moved.url})")
    left = b.sql("SELECT post_id FROM phpbb_posts WHERE topic_id = ? ORDER BY post_id", (first["topic"],))
    ok([int(r[0]) for r in left] == first["posts"][:2], "the moved reply is gone from the forum topic")
    copied = b.sql("SELECT COUNT(*) FROM customisation_posts WHERE post_text LIKE ?", ("%Transfer check replies: second reply%",))
    ok(copied and int(copied[0][0]) == 1, "the reply is in Titania")
    logged = b.sql("SELECT COUNT(*) FROM phpbb_log WHERE log_operation = 'LOG_TITANIATOPICTRANSFER' AND topic_id = ?",
                   (first["topic"],))
    ok(logged and int(logged[0][0]) == 1, "the transfer is in the moderator log")

    # Copy a whole topic and close the original with a reason
    page_url = f"{b.base}/" + b.route(f"titania-transfer/{second['topic']}")
    action, fields = form_fields(mod.get(page_url, timeout=30).text, "titania_transfer")
    time.sleep(1.1)
    copy = mod.post(page_url if not action else f"{b.base}/" + action.lstrip("./"),
                    data={**fields, "posts[]": second["posts"], "copy_topic": "1", "reason": "Support belongs in the CDB",
                          "contribution_id": str(fixture["contrib"]), "submit": "1"}, timeout=60)
    ok("/db/" in copy.url, "copy and close ends on the Titania support topic")
    status = b.sql("SELECT topic_status FROM phpbb_topics WHERE topic_id = ?", (second["topic"],))
    ok(status and int(status[0][0]) == 1, "the forum topic is locked")
    kept = b.sql("SELECT post_text FROM phpbb_posts WHERE topic_id = ? ORDER BY post_id", (second["topic"],))
    ok(len(kept) == 4 and "Support belongs in the CDB" in kept[-1][0] and f"{b.base}/" in kept[-1][0] and "/db/" in kept[-1][0],
       "the original posts stay, with a closing reply giving the reason and an absolute link")
    copied = b.sql("SELECT COUNT(*) FROM customisation_posts WHERE post_text LIKE ?", ("%Transfer check copy:%",))
    ok(copied and int(copied[0][0]) == 3, "all three posts are copied to Titania")


def check_ageverification(b: Board) -> None:
    """phpbbmodders/ageverification: board-wide age verification sends guests to the confirmation page and back after they confirm,
    leaves bots, command-line scripts and the login/ACP pages alone, saves a member's answer on their account, asks
    again when the age is raised, skips members with an old enough birthday when set, makes guests log in when
    login is required, asks in a forum and the forums below it and keeps that forum out of search, feeds and
    attachment links, remembers a "too young" answer (for members on their account, on every device, while a
    guest's answer never sticks to an account), adds members' answers to their user notes, deactivates members who
    say they are too young when set (never founders) and asks them again once reactivated, turns away members whose
    birthday is too young, marks its pages noindex, never redirects off the board, saves its ACP settings (an empty
    text too, without a warning), and asks everyone again on request."""
    gate_path = b.route("ageverification")

    def set_config(name: str, value: object) -> None:
        b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (str(value), name))

    def gated(session: requests.Session, path: str, **kwargs) -> bool:
        """Whether a page sends the visitor to the gate."""
        r = session.get(f"{b.base}/{path}", allow_redirects=False, **kwargs)
        return r.status_code in (301, 302, 303) and gate_path in r.headers.get("Location", "")

    def user_notes(user_id: int) -> list:
        """Log entries in a member's user notes, oldest first."""
        return [row[0] for row in b.sql("SELECT log_operation FROM phpbb_log WHERE log_type = 3 AND reportee_id = ? "
                                        "ORDER BY log_id", (user_id,))]

    def leave(session: requests.Session) -> str:
        """Press "I am under ..." on the gate page and return the page shown."""
        page_url = f"{b.base}/{gate_path}"
        action, fields = form_fields(session.get(page_url).text, "ageverification")
        time.sleep(1.1)
        return session.post(page_url, data={**fields, "ageverification_leave": "1"}).text

    def confirm(session: requests.Session, query: str = "", keep_cookie: bool = True) -> requests.Response:
        """Press "I am ... or older" on the gate page and follow the one hop back to it that checks the
        cookie was kept; return the response after that, without following it. keep_cookie=False drops the
        cookie first, like a browser with cookies turned off."""
        page_url = f"{b.base}/{gate_path}{query}"
        action, fields = form_fields(session.get(page_url).text, "ageverification")
        time.sleep(1.1)  # phpBB's minimum time before a form may be submitted
        r = session.post(f"{b.base}/" + action.lstrip("./") if action else page_url,
                         data={**fields, "ageverification_confirm": "1"}, allow_redirects=False)
        if not keep_cookie:
            for cookie in [c for c in session.cookies if c.name.endswith("_ageverification")]:
                session.cookies.clear(cookie.domain, cookie.path, cookie.name)
        location = r.headers.get("Location", "")
        if gate_path in location and "checked=1" in location:
            r = session.get(location, allow_redirects=False)
        return r

    topic = b.sql("SELECT f.forum_id, f.parent_id, MIN(t.topic_id) FROM phpbb_forums f "
                  "JOIN phpbb_topics t ON t.forum_id = f.forum_id WHERE f.parent_id <> 0 "
                  "GROUP BY f.forum_id, f.parent_id, f.left_id ORDER BY f.left_id")
    forum_id, parent_id, topic_id = (int(v) for v in topic[0])

    guest = requests.Session()
    ok(not gated(guest, "index.php"), "nothing is gated until the admin turns it on")
    ok([str(row[0]) for row in b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'ageverification_deactivate'")] == ["0"],
       "deactivating members who are too young is off after installing")

    set_config("ageverification_enabled", 1)
    b.purge_cache()
    r = guest.get(f"{b.base}/viewtopic.php?t={topic_id}", allow_redirects=False)
    location = r.headers.get("Location", "")
    remembered = parse_qs(urlsplit(location).query).get("redirect", [""])[0]
    ok(gate_path in location and remembered == f"viewtopic.php?t={topic_id}",
       "the board-wide gate sends a guest to the gate page, remembering the page they asked for")
    gate_page = guest.get(location).text
    ok('name="ageverification_confirm"' in gate_page and "I am 18 or older" in gate_page and "I am under 18" in gate_page,
       "the gate page shows both buttons")
    ok('<meta name="robots" content="noindex">' in gate_page, "the gate page asks search engines not to index it")
    for path in ("ucp.php?mode=login", "ucp.php?mode=terms", "ucp.php?mode=privacy", "adm/index.php", gate_path,
                 b.route("ageverification/leave")):
        ok(not gated(guest, path), f"{path} is never gated")
    ok("Sorry, you must be 18 or older" in guest.get(f"{b.base}/{b.route('ageverification/leave')}").text,
       "the leave page explains the minimum age")
    bot_agent = b.sql("SELECT bot_agent FROM phpbb_bots WHERE bot_active = 1 ORDER BY bot_id")[0][0]
    ok(not gated(requests.Session(), "index.php", headers={"User-Agent": f"Mozilla/5.0 ({bot_agent})"}),
       "search engine bots never see the gate")

    r = confirm(guest, f"?redirect=viewtopic.php%3Ft%3D{topic_id}")
    ok(f"viewtopic.php?t={topic_id}" in r.headers.get("Location", ""), "confirming goes back to the page asked for")
    ok(any(c.name.endswith("_ageverification") for c in guest.cookies), "confirming sets the gate cookie")
    ok(not gated(guest, f"viewtopic.php?t={topic_id}") and not gated(guest, "index.php"),
       "a guest who confirmed is not asked again")
    location = confirm(requests.Session(), "?redirect=https%3A%2F%2Fexample.com%2F").headers.get("Location", "")
    ok(location.startswith(b.base + "/"), "the gate never redirects off the board")
    r = confirm(requests.Session(), keep_cookie=False)
    ok(r.status_code == 200 and "allow cookies" in r.text, "a guest whose browser refuses the cookie is told why")

    young = requests.Session()
    page_url = f"{b.base}/{gate_path}"
    action, fields = form_fields(young.get(page_url).text, "ageverification")
    time.sleep(1.1)
    page = young.post(page_url, data={**fields, "ageverification_leave": "1"}).text
    ok("Sorry, you must be 18 or older" in page and any(c.name.endswith("_ageverification_no") for c in young.cookies),
       '"I am under 18" shows the too young page and remembers the answer')
    page = young.get(page_url).text
    ok("Sorry, you must be 18 or older" in page and 'name="ageverification_confirm"' not in page
       and "Back to the age confirmation" not in page, "a visitor who said they are too young cannot try again")

    out = b.php("echo 'cli-ok';")  # b.php sets up a user, which runs the extension's check
    ok("cli-ok" in out, "command-line scripts are never sent to the confirmation page")

    member_pw = secrets.token_urlsafe(12)
    member_id = b.add_user("agmember", member_pw)
    member = requests.Session()
    b.login(member, "agmember", member_pw)
    ok(gated(member, "index.php"), "a member who never confirmed sees the gate")
    confirm(member)
    stored = b.sql("SELECT user_ageverification FROM phpbb_users WHERE user_id = ?", (member_id,))
    ok(int(stored[0][0]) == 18, "a member's confirmation is saved on their account")
    ok(user_notes(member_id) == ["LOG_AGEVERIFICATION_CONFIRMED"], "a member's confirmation is added to their user notes")
    other_device = requests.Session()
    b.login(other_device, "agmember", member_pw)
    ok(not gated(other_device, "index.php"), "the member is not asked again on another device")
    set_config("ageverification_min_age", 21)
    b.purge_cache()
    ok(gated(other_device, "index.php") and gated(guest, "index.php"), "raising the minimum age asks everyone again")
    set_config("ageverification_min_age", 18)
    b.purge_cache()

    refuser_pw = secrets.token_urlsafe(12)
    refuser_id = b.add_user("agrefuser", refuser_pw)
    refuser, refuser_phone = requests.Session(), requests.Session()
    b.login(refuser, "agrefuser", refuser_pw)
    b.login(refuser_phone, "agrefuser", refuser_pw)
    page = leave(refuser)
    saved = b.sql("SELECT user_ageverification_no, user_type FROM phpbb_users WHERE user_id = ?", (refuser_id,))[0]
    version = int(b.sql("SELECT config_value FROM phpbb_config WHERE config_name = 'ageverification_version'")[0][0])
    ok("Sorry, you must be 18 or older" in page and "has been deactivated" not in page
       and int(saved[0]) == version and int(saved[1]) == 0,
       'a member\'s "I am under 18" is saved on their account, without deactivating it while that is off')
    page = refuser_phone.get(f"{b.base}/{gate_path}").text
    ok("Sorry, you must be 18 or older" in page and 'name="ageverification_confirm"' not in page,
       'the member\'s "no" follows them to another device')
    ok(user_notes(refuser_id) == ["LOG_AGEVERIFICATION_REFUSED"], 'a member\'s "no" is added to their user notes')

    shared_pw = secrets.token_urlsafe(12)
    shared_id = b.add_user("agshared", shared_pw)
    b.login(young, "agshared", shared_pw)  # the browser that said "no" as a guest
    page = young.get(f"{b.base}/{gate_path}").text
    ok('name="ageverification_confirm"' in page
       and int(b.sql("SELECT user_ageverification_no FROM phpbb_users WHERE user_id = ?", (shared_id,))[0][0]) == 0,
       'a guest\'s "no" does not stick to the account that logs in afterwards')

    set_config("ageverification_deactivate", 1)
    b.purge_cache()
    deact_pw = secrets.token_urlsafe(12)
    deact_id = b.add_user("agdeact", deact_pw)
    deact = requests.Session()
    b.login(deact, "agdeact", deact_pw)
    page = leave(deact)
    row = b.sql("SELECT user_type, user_inactive_reason FROM phpbb_users WHERE user_id = ?", (deact_id,))[0]
    sessions = int(b.sql("SELECT COUNT(*) FROM phpbb_sessions WHERE session_user_id = ?", (deact_id,))[0][0])
    ok("has been deactivated" in page and int(row[0]) == 1 and int(row[1]) == 3 and sessions == 0,
       'when set, a member\'s "no" deactivates their account and logs them out')
    ok(user_notes(deact_id) == ["LOG_AGEVERIFICATION_REFUSED", "LOG_AGEVERIFICATION_DEACTIVATED"],
       "the deactivation is added to the member's user notes")
    founder = requests.Session()
    b.login(founder)  # the board admin, a founder
    founder_id = int(b.sql("SELECT user_id FROM phpbb_users WHERE username_clean = ?", (b.admin_user.lower(),))[0][0])
    page = leave(founder)
    ok("has been deactivated" not in page
       and int(b.sql("SELECT user_type FROM phpbb_users WHERE user_id = ?", (founder_id,))[0][0]) == 3,
       "a founder is never deactivated")
    b.sql("UPDATE phpbb_users SET user_ageverification_no = 0 WHERE user_id = ?", (founder_id,))
    set_config("ageverification_deactivate", 0)
    b.purge_cache()

    admin = requests.Session()
    sid = b.login(admin, acp=True)
    user_url = f"{b.base}/adm/index.php?i=users&mode=overview&u={deact_id}&sid={sid}"
    action, fields = form_fields(admin.get(user_url).text, "user_quick_tools")
    post_back(admin, f"{b.base}/adm", user_url, action, {**fields, "action": "active", "update": "Submit"})
    row = b.sql("SELECT user_type, user_ageverification_no FROM phpbb_users WHERE user_id = ?", (deact_id,))[0]
    ok(int(row[0]) == 0 and int(row[1]) == 0, "reactivating the member in the ACP forgets their \"no\"")
    deact = requests.Session()
    b.login(deact, "agdeact", deact_pw)
    ok('name="ageverification_confirm"' in deact.get(f"{b.base}/{gate_path}").text,
       "the reactivated member is asked again")
    notes = admin.get(f"{b.base}/adm/index.php?i=users&mode=feedback&u={deact_id}&sid={sid}").text
    ok("Age Verification: answered being under 18" in notes and "account deactivated after answering" in notes
       and "LOG_AGEVERIFICATION" not in notes, "the ACP user notes show the member's answers")
    b.sql("UPDATE phpbb_users SET user_ageverification = 99 WHERE user_id = ?", (founder_id,))
    notes = admin.get(f"{b.base}/mcp.php?i=notes&mode=user_notes&u={refuser_id}").text
    ok("Age Verification: answered being under 18" in notes and "LOG_AGEVERIFICATION" not in notes,
       "the MCP user notes show the member's answers")

    bday_pw = secrets.token_urlsafe(12)
    bday_id = b.add_user("agbirthday", bday_pw)
    b.sql("UPDATE phpbb_users SET user_birthday = ' 1- 1-1990' WHERE user_id = ?", (bday_id,))
    bday = requests.Session()
    b.login(bday, "agbirthday", bday_pw)
    b.purge_cache()
    ok(gated(bday, "index.php"), "a member with a birthday is still asked while the birthday setting is off")
    set_config("ageverification_birthday_skip", 1)
    b.purge_cache()
    ok(not gated(bday, "index.php"), "a member whose birthday shows they are old enough skips the gate when set")
    young_pw = secrets.token_urlsafe(12)
    young_id = b.add_user("agyoung", young_pw)
    b.sql("UPDATE phpbb_users SET user_birthday = ' 1- 1-2015', user_ageverification = 18 WHERE user_id = ?", (young_id,))
    young_member = requests.Session()
    b.login(young_member, "agyoung", young_pw)
    page = young_member.get(f"{b.base}/index.php").text
    ok("Sorry, you must be 18 or older" in page and 'name="ageverification_confirm"' not in page,
       "a member whose birthday says too young gets the too young page, even after confirming before")
    set_config("ageverification_birthday_skip", 0)

    set_config("ageverification_require_login", 1)
    b.purge_cache()
    confirmed_guest = guest
    ok(gated(confirmed_guest, "index.php"), "when login is required, a guest's earlier confirmation no longer counts")
    page = requests.get(f"{b.base}/{gate_path}").text
    ok('name="ageverification_confirm"' not in page and "mode=login" in page and "mode=register" in page,
       "when login is required, guests get Log in and Register instead of the confirm button")
    lone = requests.Session()
    page_url = f"{b.base}/{gate_path}"
    lone.get(page_url)
    time.sleep(1.1)
    lone.post(page_url, data={"ageverification_confirm": "1"})
    ok(not any(c.name.endswith("_ageverification") for c in lone.cookies), "a guest cannot confirm when login is required")
    ok(not gated(requests.Session(), "ucp.php?mode=register"), "registering is reachable when login is required")
    newbie_pw = secrets.token_urlsafe(12)
    newbie_id = b.add_user("agnewbie", newbie_pw)
    newbie = requests.Session()
    b.login(newbie, "agnewbie", newbie_pw)
    ok(gated(newbie, "index.php"), "a member who never confirmed is asked when login is required")
    confirm(newbie)
    ok(int(b.sql("SELECT user_ageverification FROM phpbb_users WHERE user_id = ?", (newbie_id,))[0][0]) == 18
       and not gated(newbie, "index.php"), "the member confirms once and is remembered")
    set_config("ageverification_require_login", 0)
    b.purge_cache()

    set_config("ageverification_enabled", 0)
    b.sql("UPDATE phpbb_forums SET forum_ageverification = 1 WHERE forum_id = ?", (parent_id,))
    b.purge_cache()
    other = b.sql("SELECT f.forum_id FROM phpbb_forums f, phpbb_forums p WHERE p.forum_id = ? AND f.forum_type = 1 "
                  "AND (f.left_id < p.left_id OR f.left_id > p.right_id) ORDER BY f.left_id", (parent_id,))
    visitor = requests.Session()
    ok(gated(visitor, f"viewforum.php?f={forum_id}"), "a forum below a gated forum is gated")
    ok(gated(visitor, f"viewtopic.php?t={topic_id}"), "topics in it are gated")
    ok(gated(visitor, f"posting.php?mode=reply&t={topic_id}"), "replying in it is gated")
    ok(not gated(visitor, "index.php"), "the board index is not gated when only forums are")
    if other:
        ok(not gated(visitor, f"viewforum.php?f={int(other[0][0])}"), "forums outside the gated one are not gated")

    confirmed = requests.Session()
    confirm(confirmed)
    poster = int(b.sql("SELECT topic_poster FROM phpbb_topics WHERE topic_id = ?", (topic_id,))[0][0])
    search = f"search.php?author_id={poster}&sr=topics"
    topic_link = re.compile(rf"[?&;]t={topic_id}\b")
    ok(not topic_link.search(visitor.get(f"{b.base}/{search}").text)
       and topic_link.search(confirmed.get(f"{b.base}/{search}").text),
       "search results leave out the gated forum until the visitor confirms")
    feed = b.route(f"feed/forum/{forum_id}")
    ok("<entry>" not in visitor.get(f"{b.base}/{feed}").text and "<entry>" in confirmed.get(f"{b.base}/{feed}").text,
       "the gated forum's feed is empty until the visitor confirms")
    first_post = int(b.sql("SELECT topic_first_post_id FROM phpbb_topics WHERE topic_id = ?", (topic_id,))[0][0])
    png = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    if getattr(b, "version", "").startswith("4."):
        # phpBB 4.0 serves only files its storage system tracks
        b.php("$f = fopen('php://memory', 'r+'); fwrite($f, base64_decode('" + png + "')); rewind($f);"
              "$phpbb_container->get('storage.attachment')->write('agv_probe', $f);")
    else:
        b.php("file_put_contents('files/agv_probe', base64_decode('" + png + "'));")
    b.sql("INSERT INTO phpbb_attachments (post_msg_id, topic_id, in_message, poster_id, is_orphan, physical_filename, "
          "real_filename, download_count, attach_comment, extension, mimetype, filesize, filetime, thumbnail) "
          "VALUES (?, ?, 0, ?, 0, 'agv_probe', 'probe.png', 0, '', 'png', 'image/png', 68, 0, 0)",
          (first_post, topic_id, poster))
    b.sql("UPDATE phpbb_posts SET post_attachment = 1 WHERE post_id = ?", (first_post,))
    b.sql("UPDATE phpbb_topics SET topic_attachment = 1 WHERE topic_id = ?", (topic_id,))
    attach_id = int(b.sql("SELECT attach_id FROM phpbb_attachments WHERE physical_filename = 'agv_probe'")[0][0])
    attach = b.route(f"download/attachment/{attach_id}") if b.route("x").startswith("index.php") \
        else f"download/file.php?id={attach_id}"
    ok(gated(visitor, attach), "an attachment in the gated forum, opened directly, asks first")
    r = confirmed.get(f"{b.base}/{attach}", allow_redirects=False)
    ok(r.status_code == 200 and r.content.startswith(b"\x89PNG"), "the attachment opens after confirming")
    b.sql("UPDATE phpbb_forums SET forum_ageverification = 0 WHERE forum_id = ?", (parent_id,))

    page_url = f"{b.base}/adm/index.php?i=-phpbbmodders-ageverification-acp-main_module&mode=settings&sid={sid}"
    settings = admin.get(page_url).text
    ok('id="ageverification_min_age"' in settings and 'id="ageverification_deactivate"' in settings, "the ACP settings page loads")
    action, fields = form_fields(settings, "acp_ageverification")
    data = {**fields, "ageverification_enabled": "1", "ageverification_min_age": "19", "ageverification_guest_time": "12",
            "ageverification_guest_unit": "h", "ageverification_require_login": "0",
            "ageverification_birthday_skip": "0", "ageverification_deactivate": "1", "ageverification_text": "[b]Adults only[/b]",
            "ageverification_exit_url": "https://example.com/", "submit": "Submit"}
    post_back(admin, f"{b.base}/adm", page_url, action, data)
    saved = dict(b.sql("SELECT config_name, config_value FROM phpbb_config WHERE config_name IN "
                       "('ageverification_enabled', 'ageverification_min_age', 'ageverification_guest_time', "
                       "'ageverification_guest_unit', 'ageverification_exit_url', 'ageverification_deactivate')"))
    ok(saved == {"ageverification_enabled": "1", "ageverification_min_age": "19", "ageverification_guest_time": "12",
                 "ageverification_guest_unit": "h", "ageverification_exit_url": "https://example.com/",
                 "ageverification_deactivate": "1"},
       "the ACP saves the settings")
    b.purge_cache()
    leaver = requests.Session()
    gate_page = leaver.get(f"{b.base}/{gate_path}").text
    ok("<strong" in gate_page and "Adults only" in gate_page and "I am 19 or older" in gate_page,
       "the gate page shows the saved text and age")
    action, fields = form_fields(gate_page, "ageverification")
    time.sleep(1.1)
    r = leaver.post(f"{b.base}/{gate_path}", data={**fields, "ageverification_leave": "1"}, allow_redirects=False)
    ok(r.headers.get("Location") == "https://example.com/", '"I am under 19" leads to the saved exit address')
    action, fields = form_fields(admin.get(page_url).text, "acp_ageverification")
    error = post_back(admin, f"{b.base}/adm", page_url, action, {**data, "ageverification_min_age": "0"})
    ok("minimum age must be" in error and b.sql("SELECT config_value FROM phpbb_config WHERE config_name = "
                                                 "'ageverification_min_age'")[0][0] == "19",
       "the ACP refuses a minimum age of 0")
    # An empty text reaches phpBB's message parser with no characters, whose
    # "too few characters" string lives in the posting language file
    action, fields = form_fields(admin.get(page_url).text, "acp_ageverification")
    page = post_back(admin, f"{b.base}/adm", page_url, action, {**data, "ageverification_text": ""})
    stored = b.sql("SELECT config_value FROM phpbb_config_text WHERE config_name = 'ageverification_text'")
    ok("TOO_FEW_CHARS" not in page and "PHP Warning" not in page and stored and stored[0][0] == "",
       "the ACP saves an empty text without a warning")
    action, fields = form_fields(admin.get(page_url).text, "acp_ageverification")
    post_back(admin, f"{b.base}/adm", page_url, action, data)
    forum_page = admin.get(f"{b.base}/adm/index.php?i=acp_forums&mode=manage&action=edit&f={forum_id}&sid={sid}").text
    ok('id="forum_ageverification"' in forum_page, "Manage forums shows the forum's age gate setting")

    before = requests.Session()
    confirm(before)
    ok(not gated(before, "index.php"), "a guest who confirmed passes before everyone is asked again")
    action, fields = form_fields(admin.get(page_url).text, "acp_ageverification")
    box = post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "ageverification_reset": "Ask everyone again"})
    action, fields = form_fields(box, "confirm")
    done = post_back(admin, f"{b.base}/adm", page_url, action, {**fields, "confirm": "Yes"})
    b.purge_cache()
    saved = b.sql("SELECT COUNT(*) FROM phpbb_users WHERE user_ageverification <> 0")[0][0]
    ok("asked to confirm their age again" in done and int(saved) == 0, "Ask everyone again forgets members' answers")
    ok('name="ageverification_confirm"' in refuser_phone.get(f"{b.base}/{gate_path}").text,
       "Ask everyone again forgets members' \"no\" answers too")
    ok(gated(before, "index.php"), "Ask everyone again makes guests' earlier answers stop counting")
    set_config("ageverification_enabled", 0)
    set_config("ageverification_deactivate", 0)
    b.purge_cache()


def check_viewcountexempt(b: Board) -> None:
    """phpbbmodders/viewcountexempt: whose topic views, shown images and file downloads are counted, for a guest,
    a member, the topic's author and an admin: with everything off, with each setting on, and with the user
    permission. Also a topic started by a guest, the ACP settings page (a forged form is refused) and the log entry.

    Posts its own topic with an image and a ZIP file through the posting form, so the files are stored the way
    each phpBB branch does it. Leaves the topic and two members on the board; restores the settings.
    """
    modules = dict(b.sql("SELECT module_mode, module_id FROM phpbb_modules "
                         "WHERE module_basename LIKE '%viewcountexempt%' AND module_mode <> ''"))
    ok("settings" in modules, "ACP settings module is installed")
    if "settings" not in modules:
        return

    names = ("viewcountexempt_authors", "viewcountexempt_admins")

    def config() -> tuple:
        rows = dict(b.sql("SELECT config_name, config_value FROM phpbb_config WHERE config_name IN (?, ?)", names))
        return tuple(str(rows.get(name)) for name in names)

    def set_config(authors: int, admins: int) -> None:
        for name, value in zip(names, (authors, admins)):
            b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (str(value), name))
        b.purge_cache()

    ok(config() == ("0", "0"), "both settings are off after installing")
    option = int(b.sql("SELECT auth_option_id FROM phpbb_acl_options WHERE auth_option = 'u_viewcountexempt'")[0][0])
    given = sum(int(b.sql(f"SELECT COUNT(*) AS total FROM {table} WHERE auth_option_id = ?", (option,))[0][0])
                for table in ("phpbb_acl_users", "phpbb_acl_groups", "phpbb_acl_roles_data"))
    ok(given == 0, "no user, group or role has the permission after installing")

    admin = requests.Session()
    sid = b.login(admin, acp=True)
    admin_id = int(b.sql("SELECT user_id FROM phpbb_users WHERE username = ?", (b.admin_user,))[0][0])
    sessions = {"guest": requests.Session(), "admin": admin}
    ids = {"admin": admin_id}
    for role in ("member", "author"):
        password, name = secrets.token_urlsafe(12), f"vce{role}{secrets.token_hex(3)}"
        ids[role] = b.add_user(name, password)
        sessions[role] = requests.Session()
        b.login(sessions[role], name, password)

    # A topic with an image, shown in the post, and a ZIP file, offered for download
    forum = int(b.sql("SELECT forum_id FROM phpbb_topics WHERE topic_id = "
                      "(SELECT topic_id FROM phpbb_posts WHERE post_id = 1)")[0][0])
    post_url = f"{b.base}/posting.php?mode=post&f={forum}"
    title = f"View count probe {secrets.token_hex(3)}"
    image = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
                          "0000000d49444154789c6360f8cfc0f01f0005000201ff4e1d6a0000000049454e44ae426082")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("probe.txt", "probe")
    zipped = archive.getvalue()  # phpBB allows .zip by default, but not .txt
    page = admin.get(post_url).text
    for filename, content, mime in (("probe.png", image, "image/png"), ("probe.zip", zipped, "application/zip")):
        fields = {k: html.unescape(v) for k, v in re.findall(
            r'<input[^>]*type="hidden"[^>]*name="((?:attachment_data|form_token|creation_time|topic_cur_post_id|'
            r'lastclick)[^"]*)"[^>]*value="([^"]*)"', page)}
        time.sleep(1.1)
        page = admin.post(post_url, data={**fields, "subject": title, "message": "Probe post", "attach_sig": "",
                                          "add_file": "Add the file"},
                          files={"fileupload": (filename, content, mime)}).text
    fields = {k: html.unescape(v) for k, v in re.findall(
        r'<input[^>]*type="hidden"[^>]*name="((?:attachment_data|form_token|creation_time|topic_cur_post_id|'
        r'lastclick)[^"]*)"[^>]*value="([^"]*)"', page)}
    time.sleep(1.1)
    admin.post(post_url, data={**fields, "subject": title, "message": "Probe post", "post": "Submit"})
    row = b.sql("SELECT topic_id FROM phpbb_topics WHERE topic_title = ?", (title,))
    ok(row, "a topic can be posted")
    if not row:
        return
    topic = int(row[0][0])
    files = {str(name): int(attach) for attach, name in
             b.sql("SELECT attach_id, real_filename FROM phpbb_attachments WHERE topic_id = ?", (topic,))}
    ok(set(files) == {"probe.png", "probe.zip"}, "with an image and a ZIP file attached")
    if set(files) != {"probe.png", "probe.zip"}:
        return
    b.sql("UPDATE phpbb_topics SET topic_poster = ? WHERE topic_id = ?", (ids["author"], topic))
    topic_url = f"{b.base}/viewtopic.php?t={topic}"

    def counts() -> tuple:
        views = int(b.sql("SELECT topic_views FROM phpbb_topics WHERE topic_id = ?", (topic,))[0][0])
        seen = dict(b.sql("SELECT attach_id, download_count FROM phpbb_attachments WHERE topic_id = ?", (topic,)))
        seen = {int(k): int(v) for k, v in seen.items()}
        return views, seen[files["probe.png"]], seen[files["probe.zip"]]

    def visit(role: str) -> tuple:
        """View the topic, then download the ZIP file; return how much (views, image, file) went up."""
        before = counts()
        page = sessions[role].get(topic_url, timeout=30)
        links = [html.unescape(u) for u in re.findall(r'href="([^"]*download/[^"]*)"', page.text)]
        link = next((u for u in links if f"id={files['probe.zip']}" in u or "probe.zip" in u), "")
        got = sessions[role].get(requests.compat.urljoin(topic_url, link), timeout=30) if link else None
        if page.status_code != 200 or got is None or got.status_code != 200 or got.content != zipped:
            ok(False, f"the {role} can open the topic and download the file unchanged")
        after = counts()
        return tuple(new - old for new, old in zip(after, before))

    def expect(exempt: set, label: str) -> None:
        for role in ("guest", "member", "author", "admin"):
            moved = visit(role)
            want = (0, 0, 0) if role in exempt else (1, 1, 1)
            ok(moved == want, f"{label}: the {role}'s view, image and download "
                              + ("don't count" if role in exempt else "count")
                              + ("" if moved == want else f" (went up by {moved})"))

    def permission(user_id: int, setting: int) -> None:
        b.sql("DELETE FROM phpbb_acl_users WHERE user_id = ? AND auth_option_id = ?", (user_id, option))
        if setting:
            b.sql("INSERT INTO phpbb_acl_users (user_id, forum_id, auth_option_id, auth_role_id, auth_setting) "
                  "VALUES (?, 0, ?, 0, ?)", (user_id, option, setting))
        b.sql("UPDATE phpbb_users SET user_permissions = '' WHERE user_id = ?", (user_id,))

    settings_url = f"{b.base}/adm/index.php?i={modules['settings']}&sid={sid}"

    def save(fields: dict, authors: str, admins: str) -> str:
        return post_back(admin, f"{b.base}/adm", settings_url, "", {
            **fields, "viewcountexempt_authors": authors, "viewcountexempt_admins": admins, "submit": "Submit"})

    try:
        expect(set(), "all off")

        page = admin.get(settings_url, timeout=20).text
        ok('name="viewcountexempt_authors"' in page and "{{" not in page, "ACP settings page loads")
        save({}, "1", "1")
        ok(config() == ("0", "0"), "a settings form without its token is refused")
        _, fields = form_fields(page, "acp_viewcountexempt")
        body = save(fields, "1", "0")
        ok("View Count Exempt settings saved." in body and config() == ("1", "0"), "ACP saves the authors setting")
        logged = b.sql("SELECT COUNT(*) AS total FROM phpbb_log WHERE log_operation = 'LOG_VIEWCOUNTEXEMPT_SETTINGS'")
        ok(int(logged[0][0]) >= 1, "the change is in the admin log")
        expect({"author"}, "authors setting on")

        b.sql("UPDATE phpbb_topics SET topic_poster = 1 WHERE topic_id = ?", (topic,))
        ok(visit("guest") == (1, 1, 1), "authors setting on: guests count in a topic a guest started")
        b.sql("UPDATE phpbb_topics SET topic_poster = ? WHERE topic_id = ?", (ids["author"], topic))

        _, fields = form_fields(admin.get(settings_url, timeout=20).text, "acp_viewcountexempt")
        save(fields, "0", "1")
        ok(config() == ("0", "1"), "ACP saves the admins setting")
        expect({"admin"}, "admins setting on")
        set_config(1, 1)
        expect({"author", "admin"}, "both settings on")

        set_config(0, 0)
        permission(ids["member"], 1)
        expect({"member"}, "permission given to the member")
        permission(ids["member"], 0)
        ok(visit("member") == (1, 1, 1), "the member counts again once the permission is taken away")
    finally:
        permission(ids["member"], 0)
        set_config(0, 0)


def check_whois(b: Board) -> None:
    """phpbbmodders/whois: the Who is online Whois link opens the extension's lookup, in the in-page overlay
    or as a popup; admins get the registry IANA points to, a summary and the Tor row, members get 403, an
    ended session gets a message; the ACP settings page validates and saves (overlay, map, cache times).

    Needs network access: the lookup really asks IANA and ARIN about 8.8.8.8 (Google's public DNS),
    ip-api.com for its location and check.torproject.org for the exit list; only stable facts are checked
    (registry, ASN, host name), not the record's wording. The VPN check is not run (it needs a real
    ipapi.is key). Restores the settings afterwards.
    """
    modules = dict(b.sql("SELECT module_mode, module_id FROM phpbb_modules "
                         "WHERE module_basename LIKE '%whois%' AND module_mode <> ''"))
    ok("settings" in modules, "ACP settings module is installed")

    def config(name: str) -> str:
        rows = b.sql("SELECT config_value FROM phpbb_config WHERE config_name = ?", (name,))
        return str(rows[0][0]) if rows else ""

    def set_config(name: str, value: object) -> None:
        b.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = ?", (str(value), name))

    names = ("whois_lookup_overlay", "whois_lookup_map", "whois_lookup_cache_ttl", "whois_lookup_tor_ttl",
             "whois_lookup_security", "whois_lookup_ipapi_key")
    start = {name: config(name) for name in names}

    member_pw = secrets.token_urlsafe(12)
    member_name = f"whoismember{secrets.token_hex(3)}"  # unique, so the check can rerun on a seed board
    b.add_user(member_name, member_pw)
    member = requests.Session()
    member_sid = b.login(member, member_name, member_pw)
    b.sql("UPDATE phpbb_sessions SET session_ip = '8.8.8.8' WHERE session_id = ?", (member_sid,))
    admin = requests.Session()
    sid = b.login(admin, acp=True)
    route = f"{b.route('whois')}/{member_sid}"

    try:
        online = admin.get(f"{b.base}/viewonline.php").text
        ok(route in html.unescape(online), "the Who is online Whois link points to the extension's route")
        ok("whois_overlay.js" in online and 'id="whois-lookup-overlay"' in online,
           "the in-page overlay is loaded on Who is online (default on)")
        ok("whois_overlay.js" not in member.get(f"{b.base}/viewonline.php").text,
           "members, who see no IP links, don't get the overlay")

        started = time.time()
        popup = admin.get(f"{b.base}/{route}", timeout=60)
        first = time.time() - started
        ok(popup.status_code == 200 and 'class="whois-lookup-line"' in popup.text, "an admin gets the Whois popup")
        ok("whois_lookup.css" in popup.text, "the popup loads the stylesheet that wraps long lines")
        ok("<strong>whois.arin.net</strong>" in popup.text, "the lookup asks ARIN, the registry IANA names for 8.8.8.8")
        ok("Summary" in popup.text and "dns.google" in popup.text, "the summary shows the host name")
        ok("AS15169" in popup.text, "the summary shows the ASN (from ip-api.com when ARIN's record has none)")
        ok(re.search(r"Tor exit node:</dt>\s*<dd>No</dd>", popup.text), "the Tor row says No for 8.8.8.8")
        ok("Location" in popup.text and "View on map" in popup.text, "the popup shows the location box")
        ok("whois-lookup-map" not in popup.text, "no embedded map by default")
        ok("phpbbmoddersWhoisLookupClose" in popup.text, "the Close window link also closes the overlay")
        started = time.time()
        again = admin.get(f"{b.base}/{route}", timeout=60)
        ok(again.status_code == 200 and "dns.google" in again.text and time.time() - started < max(first, 1.0),
           "a repeat lookup comes from the cache and is quicker")

        ok(member.get(f"{b.base}/{route}").status_code == 403, "a member gets 403 from the popup")
        ended = admin.get(f"{b.base}/{b.route('whois')}/{'0' * 32}")
        ok(ended.status_code == 200 and "This session has ended" in ended.text, "an ended session gets a message, not an error")

        if "settings" in modules:
            settings_url = f"{b.base}/adm/index.php?i={modules['settings']}&sid={sid}"
            page = admin.get(settings_url, timeout=20).text
            ok('name="whois_lookup_cache_ttl"' in page and 'name="whois_lookup_ipapi_key"' in page, "ACP settings page loads")
            _, fields = form_fields(page, "acp_whois_lookup")
            base = {**fields, "whois_lookup_overlay": "0", "whois_lookup_map": "1", "whois_lookup_cache_ttl": "15",
                    "whois_lookup_tor_ttl": "60", "whois_lookup_security": "0", "whois_lookup_ipapi_key": "",
                    "submit": "Submit"}
            body = post_back(admin, f"{b.base}/adm", settings_url, "", {**base, "whois_lookup_tor_ttl": "1"})
            ok("between 5 and 1440 minutes" in body and config("whois_lookup_tor_ttl") == start["whois_lookup_tor_ttl"],
               "a Tor list time below 5 minutes is refused and nothing is saved")
            page = admin.get(settings_url, timeout=20).text
            _, fields = form_fields(page, "acp_whois_lookup")
            body = post_back(admin, f"{b.base}/adm", settings_url, "", {**base, **fields, "whois_lookup_security": "1"})
            ok("Enter an ipapi.is API key" in body and config("whois_lookup_security") == "0",
               "the VPN check can't be turned on without an API key")
            page = admin.get(settings_url, timeout=20).text
            _, fields = form_fields(page, "acp_whois_lookup")
            body = post_back(admin, f"{b.base}/adm", settings_url, "", {**base, **fields})
            ok("Whois Lookup settings saved." in body and config("whois_lookup_overlay") == "0"
               and config("whois_lookup_map") == "1" and config("whois_lookup_cache_ttl") == "15",
               "ACP saves the overlay, map and cache settings")
            b.purge_cache()
            online = admin.get(f"{b.base}/viewonline.php").text
            ok(route in html.unescape(online) and "whois_overlay.js" not in online,
               "with the overlay off, the link opens the popup window as before")
            popup = admin.get(f"{b.base}/{route}", timeout=60).text
            ok('class="whois-lookup-map"' in popup and "google.com/maps?q=" in popup, "with the map on, the popup embeds it")
    finally:
        for name, value in start.items():
            set_config(name, value)
        b.purge_cache()

CHECKS = {
    "phpbbmodders/annualstar": check_annualstar,
    "phpbbmodders/ageverification": check_ageverification,
    "phpbbmodders/knowledgebase": check_knowledgebase,
    "phpbbmodders/translationhelper": check_translationhelper,
    "phpbbmodders/titaniatopictransfer": check_titaniatopictransfer,
    "phpbbmodders/prunenotifications": check_prunenotifications,
    "phpbbmodders/feedlinks": check_feedlinks,
    "phpbbmodders/restorejumpbox": check_restorejumpbox,
    "phpbbmodders/topicclaim": check_topicclaim,
    "phpbbmodders/seenotes": check_seenotes,
    "phpbbmodders/autodbbackup": check_autodbbackup,
    "phpbbmodders/elonw": check_elonw,
    "phpbbmodders/genders": check_genders,
    "phpbbmodders/nationalflags": check_nationalflags,
    "rmcgirr83/activity24hours": check_activity24hours,
    "rmcgirr83/topicdescription": check_topicdescription,
    "phpbbmodders/topicdescription": check_topicdescription,
    "phpbbmodders/contactadmin": check_contactadmin,
    "phpbbmodders/useridviewtopic": check_useridviewtopic,
    "phpbbmodders/wiki": check_wiki,
    "phpbbmodders/banlist": check_banlist,
    "phpbbmodders/bannerrotator": check_bannerrotator,
    "phpbbmodders/groupwarn": check_groupwarn,
    "phpbbmodders/documentation": check_documentation,
    "phpbbmodders/separatebots": check_separatebots,
    "phpbbmodders/posteripinviewtopic": check_posteripinviewtopic,
    "phpbbmodders/printallposts": check_printallposts,
    "phpbbmodders/lastpostmobile": check_lastpostmobile,
    "phpbbmodders/addbottop": check_addbottop,
    "phpbbmodders/quickmodtop": check_quickmodtop,
    "phpbbmodders/reassignthumbs": check_reassignthumbs,
    "rmcgirr83/removeextension": check_removeextension,
    "phpbbstudio/tlink": check_tlink,
    "phpbbmodders/honeypot": check_honeypot,
    "phpbbmodders/adduser": check_adduser,
    "phpbbmodders/stopforumspam": check_stopforumspam,
    "phpbbmodders/sfscompanion": check_sfscompanion,
    "phpbbmodders/viewcountexempt": check_viewcountexempt,
    "phpbbmodders/whois": check_whois,
}


def run_seed_board(args: argparse.Namespace) -> int:
    """Run the feature checks, then a disable/purge/enable round trip, on a seed-forum board."""
    board = SeedBoard(args.seed_board, args.port, args.seed_forum)
    print(f"== board {board.root} (phpBB {board.version}, {board_database(board)})")
    for spec in args.repos:
        repo = Path(spec.partition("@")[0]).expanduser().resolve()
        ext = json.loads((repo / "composer.json").read_text())["name"]
        print(f"== {ext} ({repo.name}, as mounted on the board)")
        active = board.sql("SELECT ext_active FROM phpbb_ext WHERE ext_name = ?", (ext,))
        if not active or str(active[0][0]) != "1":
            ok(False, f"{ext} is not enabled on the board; enable it with seed-forum")
            continue
        if ext in CHECKS:
            # A writable directory outside the board, made before the server starts so
            # seed-forum's board-php.py mounts it into an MSSQL board's containers too
            outside = board.root.with_name(board.root.name + ".outside")
            outside.mkdir(mode=0o700, exist_ok=True)
            try:
                with board.serve():
                    CHECKS[ext](board)
            finally:
                shutil.rmtree(outside, ignore_errors=True)
            errors = board.php_errors()
            ok(not errors, "no PHP errors logged" + (f": {errors[0][:200]}" if errors else ""))
        else:
            print("  [skip] no feature check for this extension")
        # The extension's migrations, reverted and run again on this database
        for step in ("disable", "purge", "enable"):
            out = board.cli(f"extension:{step}", ext)
            ok("Successfully" in out, f"extension:{step}" + ("" if "Successfully" in out else f": {out.strip()[-200:]}"))
        active = board.sql("SELECT ext_active FROM phpbb_ext WHERE ext_name = ?", (ext,))
        ok(active and str(active[0][0]) == "1", "enabled again after the round trip")

    failed = [label for good, label in results if not good]
    print(f"== {len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


def board_database(board: SeedBoard) -> str:
    """Name the database a seed-forum board runs on."""
    state = board.root / ".seed-forum-database.json"
    return json.loads(state.read_text())["engine"] if state.is_file() else "sqlite"


def main() -> int:
    ap = argparse.ArgumentParser(description="Exercise phpbbmodders extensions' main features on a local test board.",
                                 epilog="Extensions with checks: " + ", ".join(sorted(CHECKS))
                                        + ". Exit status: 0 all passed, 1 a check failed, 2 bad arguments.")
    ap.add_argument("repos", nargs="+", metavar="REPO[@REF]",
                    help="extension git checkout, optionally with a git ref to install (default ref: HEAD)")
    ap.add_argument("-w", "--with", dest="needed", action="append", default=[], metavar="PATH[@REF]",
                    help="git checkout of an extension that a tested extension requires (default ref: HEAD); "
                         "installed and enabled first, only for the extensions whose composer.json requires it; "
                         "repeat for several, in the order they must be enabled")
    ap.add_argument("-b", "--board-dir",
                    help="board directory created by setup-board.sh (default: $PHPBB_TEST_BOARD)")
    ap.add_argument("-p", "--port", type=int, default=8083,
                    help="port for the temporary web server (default: 8083); with --seed-board, the board's "
                         "own server_port, so its generated links work")
    ap.add_argument("-s", "--seed-board", metavar="BOARD_ROOT",
                    help="run against an installed seed-forum board instead (any database seed-forum supports): "
                         "the extensions must already be enabled there; nothing is installed or reset, and after "
                         "the checks each extension is disabled, purged and enabled again through phpBB's CLI")
    ap.add_argument("--seed-forum", metavar="DIR", default=str(Path(__file__).resolve().parents[2] / "seed-forum"),
                    help="seed-forum checkout used with --seed-board (default: seed-forum next to this repository)")
    args = ap.parse_args()

    if args.seed_board:
        if args.needed:
            ap.error("--with can't be combined with --seed-board; enable required extensions with seed-forum")
        return run_seed_board(args)

    try:
        targets = [parse_spec(spec) for spec in args.repos]
        needed = [(ext_name(r, ref), r, ref) for r, ref in (parse_spec(spec) for spec in args.needed)]
    except ValueError as e:
        ap.error(str(e))
    board = Board(args.board_dir, args.port)

    for repo, ref in targets:
        requires = required_packages(repo, ref)
        deps = [(r, dep_ref) for name, r, dep_ref in needed if name in requires]
        for package in requires:
            if package not in {name for name, _, _ in needed}:
                print(f"  [note] {repo.name} requires {package}; if it is a phpBB extension, add --with PATH")
        ext, target, out = board.install_ext(repo, ref, deps)
        print(f"== {ext} ({repo.name} @ {ref})")
        try:
            if ext not in CHECKS:
                print("  [skip] no feature check for this extension")
                continue
            if "Successfully" not in out:
                ok(False, f"enable: {out.strip()[-200:]}")
                continue
            with board.serve():
                CHECKS[ext](board)
            errors = board.php_errors()
            ok(not errors, "no PHP errors logged" + (f": {errors[0][:200]}" if errors else ""))
        finally:
            board.remove_ext(target)

    failed = [label for good, label in results if not good]
    print(f"== {len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

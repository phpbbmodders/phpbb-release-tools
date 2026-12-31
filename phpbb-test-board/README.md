# phpbb-test-board

Tools for testing phpBB extensions and styles on a local phpBB 3.3 board, and for taking their documentation screenshots.

They build a board on SQLite and run an extension on it with PHP error logging on. This catches problems that validation and syntax checks miss, such as pages that crash at runtime, forms that can never submit, or an extension that can't be enabled on a fresh board.

**For local testing only.** Never expose the board to a network: its admin account and test users exist only for testing.

## Requirements

- `git`, `php` (with the `sqlite3` extension), `composer`, `curl`, `jq` and `openssl`
- Python 3 with `venv`
- ImageMagick's `convert`, for the reassignthumbs feature check
- Docker, for `php-lint.sh` and `enable-on-php.sh`
- Orca, Xvfb and D-Bus (`orca`, `xvfb` and `dbus` packages), for `page_orca.py`

The Python scripts create their own virtualenv (`.venv` in this folder) on first run and install `requirements.txt` into it; nothing needs installing or activating by hand. `screenshots.py` also downloads Playwright's Chromium on its first run.

## Quick start

```bash
phpbb-test-board/setup-board.sh -d ~/phpbb-test-board
export PHPBB_TEST_BOARD=~/phpbb-test-board
phpbb-test-board/smoke_test.py path/to/extension --ref origin/main
phpbb-test-board/feature_checks.py path/to/extension@origin/main
```

Instead of setting `PHPBB_TEST_BOARD`, each script also takes `--board-dir DIR`. Every script has `--help`.

## The scripts

### `setup-board.sh`: build the board

```bash
phpbb-test-board/setup-board.sh -d DIR [-v VERSION] [-f]
```

Installs the current stable phpBB 3.3 release, or `--version`, with no extensions enabled. It writes:

| File | What it is |
|---|---|
| `DIR/phpbb/` | the board |
| `DIR/board.sqlite3` | its database |
| `DIR/board.clean.sqlite3` | a copy of the fresh database, so every run starts from the same state |
| `DIR/board.env` | the board's paths and the generated admin password (mode 600; the password is never printed) |

`--force` replaces an existing board in `DIR`.

### `run-unit-tests.sh`: the extension's PHPUnit tests

```bash
phpbb-test-board/run-unit-tests.sh path/to/extension [-b 3.3.x|master] [-f PATTERN] [-- PHPUNIT_ARGS...]
```

Runs the extension's `phpunit.xml.dist` the way [phpbb-extensions/test-framework](https://github.com/phpbb-extensions/test-framework) does in CI: inside a phpBB checkout, with phpBB's own PHPUnit and `tests/bootstrap.php`. It needs no board.
- **The checkout** is set up on first use in `~/.cache/phpbb-release-tools/phpbb-BRANCH` (or `--env DIR`, or `PHPBB_UNIT_ENV`): a shallow clone of phpBB, its Composer dependencies, and on PHP 8 with phpBB 3.3.x the switch to PHPUnit 9 that phpBB's own CI makes, since 3.3.x ships PHPUnit 7.5. Composer 2.9 and later refuse the symfony/yaml releases that switch pins, for their security advisories, so the script turns that block off for this local checkout only. `--update` pulls it and reinstalls.
- **The extension** is copied in afresh on every run (`rsync --delete`, without `.git`), into `phpBB/ext/` under its `composer.json` name, so a test never runs against an old copy.
- **A `tests/functional` folder** must exist, even an empty one (`tests/functional/.gitkeep`). The test framework runs with phpBB's own configuration, which lists it, and its PostgreSQL, MySQL, MSSQL and Windows jobs stop without it; the script refuses to run without it so that shows up before CI.
- `-f PATTERN` runs only the matching tests; anything after `--` goes to PHPUnit, for example `-- --testdox` or, on `master`, `-- --display-skipped`.

Exit status: PHPUnit's, 1 for a setup failure, 2 for bad arguments. Needs `git`, `php`, `composer`, `rsync` and `jq`.

### `php-lint.sh`: syntax check on other PHP versions

```bash
phpbb-test-board/php-lint.sh path/to/extension [-p 7.4,8.4] [--strict]
```

Runs `php -l` on every PHP file under each PHP version (default 7.4 and 8.4), in a throwaway container from the official `php:VERSION-cli` image, so an extension can be checked against its minimum PHP without that PHP installed. The folder is mounted read-only, the container has no network and is removed afterwards; `vendor/`, `node_modules/` and `.git/` are skipped. Compile-time deprecation notices, such as implicitly nullable parameters on PHP 8.4, are shown, and fail the run only with `--strict`. It needs no board.

Exit status: 0 when every file passes on every version, 1 when a file fails or Docker fails, 2 for bad arguments. The first run of a version pulls its image.

### `enable-on-php.sh`: enable on another PHP version

```bash
phpbb-test-board/enable-on-php.sh [-p 8.1] [--disable] BOARD_ROOT path/to/extension...
```

Enables each extension on a SQLite board built with [seed-forum](https://github.com/phpbbmodders/seed-forum) (`database: sqlite`, no extensions), running phpBB's `extension:enable` in a throwaway `php:VERSION-cli` container. That command calls `is_enableable()` and then runs the migrations, so it shows whether an extension installs on that PHP, or the refusal message when it should not (for example one version below its minimum). The board is mounted read-write at its own path, because `config.php` names the database by its absolute path; each extension is mounted read-only under `ext/` from its `composer.json` name, so nothing is copied into the board. Extensions that fail are retried once after the others, for ones that need another extension. `--disable` disables and purges them again afterwards. The board's `cache/production` is emptied first, because a container compiled by a newer PHP (such as the host's) can't be read by an older one.

Exit status: 0 when every extension enabled, 1 when one failed or Docker fails, 2 for bad arguments. Needs Docker and `jq`.

### `run-epv.sh`: EPV the way CI fails on it

```bash
phpbb-test-board/run-epv.sh path/to/extension [-b 3.3.x|master] [-u]
```

Runs EPV (phpBB's Extension Pre Validator) as the phpbbmodders reusable workflow (`phpbbmodders/.github`, `epv.yml`) does in CI, and fails the same way: on every Fatal or Error finding the extension does not list in `.github/epv-allowed.txt`. EPV itself exits 0 on Error findings, so running it by hand misses what fails CI. Allowed findings that no longer occur are listed so they can be removed. It needs no board.
- **The checkout** is set up on first use in `~/.cache/phpbb-release-tools/epv-BRANCH` (or `--env DIR`, or `PHPBB_EPV_ENV`): a shallow clone of phpBB with EPV installed through phpBB's own `composer.phar` (`dev-master`, or `dev-epv-phpbb4` for `master`, as CI does). `--update` pulls it and reinstalls EPV.
- **The extension** is copied in afresh on every run, as the only extension under `phpBB/ext/`, and EPV is pointed at that folder, as CI does.

Exit status: 0 when nothing would fail CI, 1 when a finding would or setup fails, 2 for bad arguments. Needs `git`, `php`, `rsync` and `jq`.

### `smoke_test.py`: does the extension break anything?

```bash
phpbb-test-board/smoke_test.py path/to/extension [--ref REF]
```

Installs the extension from git and loads, as a guest and as the admin:
- the main board pages;
- the extension's routes;
- its ACP, MCP and UCP modules in every mode;
- its page under ACP > Manage extensions, where phpBB reads `composer.json` (the extension's display name must show there);
- its cron tasks.

It then disables the extension, deletes its data and enables it again. It reports any server error, empty page, phpBB debug notice or PHP error-log entry.

### `feature_checks.py`: does the extension's main feature work?

```bash
phpbb-test-board/feature_checks.py path/to/extension[@REF] [more extensions...]
```

Exercises the main feature of each phpbbmodders extension that has a check. One example: a moderator can't warn a user in a group that isn't ticked. `--help` lists the extensions with checks. To add one, write a `check_<name>()` function and add it to the `CHECKS` table, keyed by the extension's composer name.

**On another database:** `--seed-board BOARD_ROOT --port PORT` runs the same checks against a board that [seed-forum](https://github.com/phpbbmodders/seed-forum) built, on whichever database it uses: SQLite, MySQL, MariaDB, PostgreSQL or MSSQL. The extensions must already be enabled there, and `--port` is the board's own `server_port`. Nothing is installed or reset. After its check, each extension is disabled, purged and enabled again through phpBB's CLI, which runs its migrations backwards and forwards on that database. SQL and PHP go through seed-forum's `bin/board-sql.php` and `bin/board-php.py`; `--seed-forum DIR` points at the checkout (default: `seed-forum` next to this repository). A check should build route URLs with `b.route("path")`, which gives `app.php/path` on phpBB 3.3 and `index.php/path` on 4.0, and compare numbers from `b.sql()` as strings, since most database drivers return them that way.

### `db-matrix.sh`: every phpBB branch and database

```bash
phpbb-test-board/db-matrix.sh path/to/extension [-b 3.3,master] [-d sqlite,mysql,mariadb,postgres,mssql]
```

For each phpBB branch and database, builds a seed-forum board with the extension enabled (bind-mounted from the checkout as it is on disk), runs `feature_checks.py --seed-board` against it, and stops that board's database container. It prints a line per board and a summary. Boards and logs go in `--work-dir` (default `~/.local/share/phpbb-release-tools/db-matrix`) and are rebuilt on every run. The work dir must not have `cache` or `template.` in its path: phpBB's error handler hides PHP notices and warnings from files whose path contains either, so the checks would miss them; ports start at `--base-port` (default 8130). Oracle isn't covered: phpBB is dropping it.

An extension that needs another extension enabled first goes after it on the command line. phpbbmodders/titaniatopictransfer needs Titania (phpbb/customisation-db), on phpBB 4.0 only, with a Titania checkout that runs there: `db-matrix.sh -b master path/to/customisation-db path/to/titaniatopictransfer`. Titania has no check of its own, so only its disable/purge/enable round trip runs; the transfer check sets up its own contribution, forum topics and moderator.

phpbbmodders/contactadmin's check also shows the guest contact form with [Sortables CAPTCHA](https://github.com/Derky/Sortables-CAPTCHA-Plugin) when that extension is enabled too: `db-matrix.sh path/to/contactadmin path/to/Sortables-CAPTCHA-Plugin`. Sortables CAPTCHA includes its stylesheet by a bare file name, which catches a contact page that includes the CAPTCHA template with Twig's `include` instead of phpBB's `INCLUDE`. The check adds a Sortables question for the board and removes it afterwards. It is skipped on SQLite, where Sortables CAPTCHA fails on its own SQL (`RAND()`).

The contactadmin check also opens its ACP settings page and its Details page with phpBB's GZip compression on, reads them without decompressing, and checks each one is valid gzip with the whole page inside. phpBB only starts compressing an ACP page after the module has run, so a PHP error while the page is sent shows in the browser as "Content encoding error" instead of an error message.

To try the transfer by hand, keep such a board with `--keep` and add demo data with `titania_demo.py -b BOARD_DIR`: four extension contributions in Titania and an "Extension support" forum with support topics about them, still in the forum, plus Titania's permissions for the admin login. Serve the board with seed-forum's `bin/board-php.py BOARD_DIR -S 127.0.0.1:PORT -t BOARD_DIR`.

To test against a phpBB core change that isn't merged yet, `-P N` (`--phpbb-pull-request`) builds the `master` boards from open phpbb/phpbb pull request N instead of the `master` branch, through seed-forum's `board.phpbb_pull_request`. Those boards get their own folders (`master-prN-<database>`). For example, phpbbmodders/restorejumpbox only does anything once phpbb/phpbb#6927 removes core's jumpbox: `db-matrix.sh -b master -P 6927 path/to/restorejumpbox`.

The MSSQL container accepts Microsoft's SQL Server Developer licence; leave `mssql` out of `-d` if that hasn't been agreed. Needs Docker and a seed-forum checkout with `board.database` support.

Exit status: 0 when every board passed, 1 when one failed, 2 for bad arguments.

### `screenshots.py`: documentation screenshots

```bash
phpbb-test-board/screenshots.py path/to/project[@REF] -o path/to/project/docs/images [--seed SCRIPT]
```

Saves PNG screenshots of an extension's or style's pages with [Playwright](https://playwright.dev/python/) and Chromium. The board is named "Example board" and uses English.
- **Extensions** are shown in prosilver, with their board and ACP pages.
- **Styles** are recognised by their `style.cfg`. The style is installed and made every user's style.

`--help` lists the projects with screenshots. To add one, write a `shots_<name>()` function and add it to the `SHOTS` table, keyed by the extension's composer name or the style's name from `style.cfg`.

**Options:**
- `--seed SCRIPT` runs a PHP script that fills the board with forums, topics and users first, as `php SCRIPT BOARD_ROOT`. Use it for styles and for any pages that need real content; a fresh board has one forum and one post. [seed-forum](https://github.com/phpbbmodders/seed-forum)'s `bin/seed-standard-fixtures.php` works well.
- `--build DIR` is for phpbbmodders/documentation only: the phpbbdocs-hugo build to serve.
- `--seed-board BOARD_ROOT` (`-S`) takes an extension's screenshots on an installed [seed-forum](https://github.com/phpbbmodders/seed-forum) board instead, with the extension already enabled on it. Use it for phpBB 4.0-only extensions, or for a board built from an open phpbb/phpbb pull request: `db-matrix.sh -k` builds such a board and keeps it, with the extension mounted. The board is not reset; only its name and description are changed for the screenshots and put back afterwards. Pass the board's own port with `--port`; `--seed` and `--with` don't apply, since seed-forum seeds the board and enables what it needs.

`phpbbmodders/contactadmin` saves the three documentation gallery shots (ACP settings, guest form, member form) with private-message delivery and no captcha, plus three for its 10/18/2026 update gallery. The last of those sends a guest message through the form and shows the topic the contact bot posts.

`phpbbmodders/autodbbackup` saves its ACP settings set to daily gzip backups keeping seven, then runs the backup cron twice and saves phpBB's ACP Restore page listing the two backups, which it deletes afterwards.

`phpbbmodders/elonw` rewrites the first post of the busiest topic to hold an external link and a link to the board itself, then saves that post, showing the new-window icon on the external link only, and the UCP setting. Use `--seed` with seed-forum's standard fixtures.

`phpbbmodders/genders` gives every member a gender and saves the UCP selector, a topic, a profile and the ACP settings with the defaults, then the same topic, profile and settings with gender text before the icon, the phpBB 3.0 MOD prosilver icon set and gender in the main profile details. Use `--seed` with seed-forum's standard fixtures.

`phpbbmodders/knowledgebase` makes its own categories, articles (live, waiting for review, with a revision, and a draft) and forum questions, so a board search for `backup` shows its block; `--seed` with seed-forum's standard fixtures adds members to write them. The approval queue shows one new article with a team and one without, and the list of all articles shows one that is switched off, so every button is in a picture. Its two ACP pages are taken in full, so a new setting is not cut off. The last two shots switch on the introduction above the index, with the default text the extension stores on install, and show it on the index and in the ACP configuration; it is switched off again afterwards.

`phpbbmodders/newspage` replaces the board's welcome topic with four example news topics, the last one opening with a picture the script draws (and deletes afterwards), and makes that forum the news forum. It saves the news page with the first image above the text and without poster information or post buttons, one news item as the admin, the ACP settings (in full), the news page on a phone and filtered by forum, then the news page with poster information and post buttons on, shortened to 120 characters, and without the filters.

`phpbbmodders/copylinks` clicks a topic title, a post subject and an FAQ question and shows each one's icon turned into a tick, with the copy to the clipboard stubbed, since headless Chromium may not write to it. It also saves the ACP settings. Use `--seed` with seed-forum's standard fixtures for a topic with replies.

`phpbbmodders/seenotes` needs `--seed` with seed-forum's standard fixtures; it then runs seed-forum's `bin/seed-seenotes-fixtures.php` from the same folder, which gives the members reasons, notes and warnings. Reasons show only to staff, so every shot is taken as the admin: a post's mini-profile with the reason, a profile with the reason and the Moderator notes link, a post by a member without a reason with the notes button, the MCP post details notice, MCP → Moderator notes, ACP → Manage users → Moderator notes, and the ACP reasons and settings pages (in full).

`phpbbmodders/translationhelper` needs `--seed` with seed-forum's standard fixtures; it then runs seed-forum's `bin/seed-translationhelper-fixtures.php` (a test Swedish language and the `seedforum/translatable` fixture extension), saves a partial translation through the extension, and runs `bin/translationhelper-upgrade-fixture.php` to replace the fixture with 1.1.0. It saves the extensions page with the "put back" notice, the editor with a string whose English changed, the Older English versions page and the settings, all in full. The fixture files are removed again afterwards.

`phpbbmodders/prunenotifications` needs `--seed` with seed-forum's standard fixtures. It makes three members dormant, with last visits two to five years ago and 1,840 unread notifications between them, gives the admin 12, then saves the ACP page with the counts and settings (in full), the Prune now confirmation, and the message after every batch has run and the table has been optimized.

`phpbbmodders/topicclaim` needs `--seed` with seed-forum's standard fixtures, for its `forum_moderator` user. That user claims the busiest topic with a note, and the admin claims another topic in the same forum. Claims show only to moderators, so every shot is taken as the admin: the forum's topic list, the claim notice on the topic page, the claim page (with take over, transfer and release), MCP → Claimed topics and the ACP settings.

`phpbbmodders/ageverification` turns on asking on the whole board and saves, as a guest, the age confirmation page (on a computer and a phone), the same page with login required, and the "too young" page as a visitor who said no sees it (the cookie that remembers the answer is set first, so there is no link back). As the admin it saves the ACP settings (in full) and the forum setting in Manage forums, with asking on the whole board turned off and that forum switched on. Use `--seed` with seed-forum's standard fixtures.

`phpbbmodders/annualstar` gives the busiest topic's first four posters 23, 12, 7 and 2 years of membership, one in each colour tier, and saves their posts' author details side by side in the default one-numbered-star style, in the one-star-per-year style, and with that style limited to 10 stars, then a profile and the ACP settings. Use `--seed` with seed-forum's standard fixtures.

`phpbbmodders/printallposts` sets the board to two posts per page, so the busiest topic spans two pages, then saves the **Topic tools** menu open on it and the **Print all** page showing every post, both as a guest. Use `--seed` with seed-forum's standard fixtures.

`phpbbmodders/lastpostmobile` saves, as a guest, the board index's first seeded category on a phone and at a small tablet's width (650px) and a forum's subforum list on a phone, each with the last post line under every forum, and the same category on a desktop, where the line stays hidden. Each shot fails if the line or prosilver's Last post column is shown when it shouldn't be. Use `--seed` with seed-forum's standard fixtures, or `--seed-board` for phpBB 4.0.

`phpbbmodders/quickmodtop` saves, as the admin, the busiest topic's top action bar with the Quick-mod tools button after Topic tools, and that dropdown open on a desktop and on a phone. Use `--seed` with seed-forum's standard fixtures, or `--seed-board` for phpBB 4.0.

`phpbbmodders/addbottop` saves, as the admin, the top of ACP → System → Spiders/Robots with the extra **Add bot** button, the whole page with both buttons, and the page on a phone. It needs no `--seed`.

`phpbbmodders/viewcountexempt` turns on both settings and saves, as the admin, the ACP settings page and the Misc tab of the Registered users group's permissions, with the extension's permission in it. It needs no `--seed`.

`phpbbmodders/posteripinviewtopic` gives the busiest topic's posts the IP address 8.8.8.8 (seeded posts come from 127.0.0.1, which the extension hides) and saves, as the admin, the address in a post's profile column and its lookup popup. The lookup is real: the board asks ip-api.com, so the run needs internet access. Use `--seed` with seed-forum's standard fixtures.

`phpbbmodders/restorejumpbox` needs `--seed-board` with a board built from phpbb/phpbb#6927, since the extension does nothing while core still has its own jumpbox, and seed-forum's standard fixtures. It saves, as a guest, the **Jump to** list open at the bottom of General Discussion (with the nested Member Projects, and without the Staff Room guests can't see), on a topic page and on a phone, and the extension's fieldset in ACP → General → Load settings. The board `db-matrix.sh` keeps is on port 8130:

```bash
phpbb-test-board/db-matrix.sh -b master -d sqlite -P 6927 -k path/to/restorejumpbox
phpbb-test-board/screenshots.py path/to/restorejumpbox -o path/to/restorejumpbox/docs/images/screenshots \
  --seed-board ~/.local/share/phpbb-release-tools/db-matrix/boards/master-pr6927-sqlite --port 8130
```

For example, ProMinoDeux's screenshots:

```bash
phpbb-test-board/screenshots.py path/to/ProMinoDeux -o path/to/ProMinoDeux/docs/images \
  --seed path/to/seed-forum/bin/seed-standard-fixtures.php
```

### `rename_upgrade.py`: upgrading from an old vendor name

```bash
phpbb-test-board/rename_upgrade.py path/to/extension@OLD_REF path/to/extension[@REF] [--setting NAME=VALUE]
```

For an extension that moved to a new composer name and PHP namespace, for example `rmcgirr83/stopforumspam` to `phpbbmodders/stopforumspam`. phpBB records migrations by class name, so without help it treats the renamed extension as new and runs every migration again, which resets its settings. The renamed version's `ext.php` has to move the old records over first; this script checks that it does.

It installs the old version, then upgrades the way an admin would: the new version must refuse to enable while the old one is enabled, then the old one is disabled, the new one enabled and the old files deleted. It then checks that:
- the migration history moved to the new name and kept its original timestamps, so nothing ran again;
- no migration name or dependency, ACP module, notification type or setting name still uses the old name;
- no ACP module was installed twice (the new version may add modules of its own), and the old extension's record is gone;
- every setting the old version added is still there, and `--setting` (changed before the upgrade) kept its value;
- the board index, a topic and the extension's ACP pages load with no PHP errors.

An old version that stored nothing, with no migrations, modules or settings, is fine: only its extension record has to go.

For example, Stop Forum Spam from its last `rmcgirr83` release:

```bash
phpbb-test-board/rename_upgrade.py path/to/stopforumspam@0af40a1 path/to/stopforumspam \
  --setting sfs_api_key=UPGRADE-TEST
```

### `acp_extension.py`: enable or disable through the ACP

```bash
phpbb-test-board/acp_extension.py enable|disable vendor/name [--url http://localhost:8161]
```

Does what an administrator does on **Customise > Manage extensions**, on a board that is already being served (a seed-forum board's nginx site, for example): logs in, re-authenticates for the ACP, confirms Enable or Disable, then follows each "in progress" refresh phpBB sends while it runs the extension's steps and migrations in time-limited chunks, until phpBB reports success or an error. It prints one line per request and a summary with the number of requests and the time taken.

Use it for an extension that cannot be enabled from phpBB's command line (kinerity/knowledgebase reads the current user's name in a migration), and to time the web path of a long migration. It logs in as seed-forum's public fixture admin unless you pass `--user` and put the password in `PHPBB_ADMIN_PASSWORD`. The session id goes in every URL, because Python's cookie jar does not send cookies set for a bare `localhost` back.

### `template_a11y.py`: labels on icon-only links and buttons

```bash
phpbb-test-board/template_a11y.py path/to/project [more projects...]
```

Scans an extension's or style's templates (`styles/`, `adm/style/`, or a style's `template/`) for links and buttons that show only an icon. Each needs a `title` for the tooltip and screen-reader text, a `<span class="sr-only">` inside it or an `aria-label`, both from a language string:

```html
<a href="{U_CHECK}" title="{L_CHECK}"><i class="icon fa-search fa-fw" aria-hidden="true"></i><span class="sr-only">{L_CHECK}</span></a>
```

In ACP templates (`adm/style/`) use `aria-label` instead of the span: the ACP style has no `sr-only` class, so the text would show. A `title` on the icon itself, phpBB's ACP pattern, counts as the tooltip, and a link around an image with alt text passes. Problems are printed as `FILE:LINE: message`, and the exit status is 1 if there are any. It needs no board and only Python's standard library.

### `page_tour.py`: open every page and look at it

```bash
phpbb-test-board/page_tour.py vendor/name -s path/to/seeded-board -p PORT -o DIR [-i] ['LABEL=URL' ...]
```

Opens every page the extension can touch, in Chromium at a desktop and a phone width, and saves a picture of each. The board is an installed [seed-forum](https://github.com/phpbbmodders/seed-forum) board with the extension enabled, such as one kept by `db-matrix.sh --keep`. The pages are:
- phpBB's own pages that extensions often change, as a guest, as a new member and as the admin;
- the extension's routes that need no parameters, and its ACP, MCP and UCP modules in every mode;
- pages you add as `LABEL=URL`, such as a route with parameters or an ACP edit form. A URL with `{sid}` opens as the admin with the ACP unlocked, any other as a guest and as a member.

It reports server errors, debug notices, PHP log entries, broken or stretched images, JavaScript errors, files that don't load or come from another site, language keys or template code shown as text, repeated ids, and sideways scrolling on the phone. When one of phpBB's own pages has a problem, the script disables the extension and opens the page again: a problem that is still there is listed as phpBB's own and doesn't fail the run. A page with a file that didn't load is opened a second time first, because a busy computer can cause that too.

The run ends with a list of things to check by hand, which don't fail it: routes that need parameters, routes that answer 400, 401, 403, 404 or 405, modules phpBB hides because of their own conditions, and pages that redirect to another site, which the script never follows. Give routes a working address as `LABEL=URL`.

Then it finds the yes/no, checkbox and list settings on the extension's ACP pages. It saves each settings form with one choice changed and reads which setting changed in phpBB's config table, so the field and the setting can have different names. Forms without a field named like a setting are not saved, since they may add or delete things. It reloads the board pages and routes with every choice, all on, all off, and each one on alone. `-t`/`--setting NAME=VALUE,VALUE` adds values for a setting with a text field. `-l`/`--setting-shots LABEL` also saves a picture of that page with each choice.

With `-i`/`--odd-input` it also sends bad values to the extension's routes, modules and ACP text fields: empty, negative, very large, very long and HTML.

```bash
phpbb-test-board/page_tour.py phpbbmodders/nationalflags -s ~/boards/33-sqlite -p 8130 -o ~/tour-33 -i -l profile \
  -t flags_num_display=1,100 'one flag=app.php/flags/US'
```

**Open `index.html` in the output folder and look at every picture.** The script can't tell whether a page looks right. The [release checklist](../docs/release-checklist.md) has the whole process.

Settings are put back and the temporary member is deleted afterwards. The script submits real forms, above all with `--odd-input`, and can leave data behind, so use a disposable board and rebuild it afterwards. A run takes about five to fifteen minutes, depending on how many settings the extension has and how busy the computer is. The exit status is 1 if there is any problem.

### `page_a11y.py`: automated accessibility checks on a running board

```bash
phpbb-test-board/page_a11y.py -s path/to/seeded-board -p PORT [-a] [-k] 'LABEL=URL' [more pages...]
```

Opens each page in Chromium at a desktop and a phone width and runs [axe-core](https://github.com/dequelabs/axe-core) with its WCAG 2.0, 2.1 and 2.2 A and AA rules, plus a reflow check: at the phone width the page must not scroll sideways. `URL` is relative to the board root. With `-a`/`--admin` the pages open as the board admin with the ACP unlocked, and `{sid}` in a URL becomes the admin's session id:

```bash
phpbb-test-board/page_a11y.py -s ~/repos/seeded-board/adduser-33 -p 8120 -a -k \
  'Add User=adm/index.php?i=-phpbbmodders-adduser-acp-adduser_module&mode=main&sid={sid}'
```

With `-k`/`--keys` it also presses Tab through the page's main content and lists every stop with its accessible name; a stop whose look does not change on focus (no outline, shadow, border, background or text change) fails. axe "incomplete" results are listed for review by hand and do not fail the run.

The pinned axe-core release is downloaded from the npm registry on first use, checked against its published sha512 hash, and kept in `~/.cache/phpbb-release-tools/`. `-s` takes a seed-forum board; `-b` a board from `setup-board.sh`. Violations in phpBB's own layout (ACP footer contrast, the phone menu) show up on every page; judge an extension by the elements it adds. An automated scan does not replace testing with a screen reader. The exit status is 1 if there is any violation.

### `page_orca.py`: what the Orca screen reader says on a running board

```bash
phpbb-test-board/page_orca.py -s path/to/seeded-board -p PORT [-a] [-f SELECTOR] [-t N] [-y TEXT] [-e PHRASE]... 'LABEL=URL' [more pages...]
```

Runs the installed [Orca](https://orca.gnome.org/) screen reader and Chromium in a private virtual display and D-Bus session, so neither touches your desktop, your own screen reader or its settings. Orca runs with its audio off and writes everything it would say to its debug log. On each page the script focuses `-f`/`--focus`, presses Tab `-t`/`--tabs` times, types `-y`/`--type`, then presses Tab once more so Orca writes anything it still holds (often a live-region update). It prints what Orca said after each step. Every `-e`/`--expect` phrase must appear in what Orca said on each page, or the run fails:

```bash
phpbb-test-board/page_orca.py -s ~/repos/seeded-board/td-33 -p 8130 -a -f '#subject' -t 1 -y 'Tom & Jerry' \
  -e 'Topic description: entry' -e 'Characters left' 'New topic=posting.php?mode=post&f=2&sid={sid}'
```

Before the pages it checks a small control page, and stops if Orca doesn't name its field, so a broken setup isn't mistaken for a silent page. It turns off Orca's "read page upon load", whose read-through would move focus away from the steps. `-l`/`--log` keeps Orca's full debug log; otherwise it is deleted, since it can hold board and member text.

It needs the `orca`, `xvfb` and `dbus` packages (`sudo apt install dbus orca xvfb` on Debian or Ubuntu). It was written against Orca 50; `_orca_runner.py` also handles the older Orca launcher. This is generated speech with the audio off, not a listening test, and it covers Orca on Linux only, not NVDA, JAWS or VoiceOver. The exit status is 1 if a phrase is missing, the control page or a page fails, or PHP logs an error.

## Extensions that need another extension

Pass the other extension's checkout with `--with`. Repeat it for several, in the order they must be enabled:

```bash
phpbb-test-board/smoke_test.py path/to/sfscompanion --with path/to/stopforumspam
```

- **Install order:** `--with` extensions are installed and enabled first and stay enabled. Only the extension under test goes through `smoke_test.py`'s disable and delete-data round trip.
- **In `feature_checks.py`:** a `--with` extension is installed only for the extensions whose `composer.json` requires it.
- **Missing packages:** if `composer.json` requires a package you didn't supply, the scripts print a note naming it.

## How a run works

1. **Clean start:** the board's database is restored from `board.clean.sqlite3`.
2. **Install:** the extension or style is copied from the given git ref, so uncommitted changes aren't tested.
3. **Serve:** PHP's built-in server serves the board on port 8083 (`--port`) with opcache off and PHP errors logged to `DIR/php-errors.log`.
4. **Restore:** afterwards, the extension or style is removed and the database restored again.

Files written outside the extension's own directory, for example under `store/`, are not reset automatically. `screenshots.py` removes the documentation build it copies there afterwards; `feature_checks.py` empties that build directory before its documentation check.

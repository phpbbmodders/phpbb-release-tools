# Release checklist for extensions

What to check before an extension's release pull request is opened for review. Do it before asking for the review, not while the reviewer is waiting.

This is the phpbbmodders process. It comes on top of the phpBB Extensions Team's validation, which reads the code and doesn't run it. The steps here run the extension.

Test the ZIP file, not the checkout: build it with `git-extensions.sh --create`, extract it, and use the extracted folder in every step below. If anything is committed afterwards, build a new ZIP and repeat the checks.

## 1. Read and scan

- [ ] Validate the extracted ZIP with the validation checklist, every file and every style it ships. Fix the information notes as well as the blocking ones, or write down why one stays.
- [ ] `run-epv.sh` passes for `3.3.x` and, if the extension supports phpBB 4.0, `master`.
- [ ] `php-lint.sh --strict` passes on every PHP version the extension supports.
- [ ] The phpBB code sniffer and the extension's own tests pass.
- [ ] `template_a11y.py` finds nothing.
- [ ] The parts of the coding guidelines the sniffer doesn't cover are right: PHP braces on their own line, JavaScript braces on the same line and JavaScript names in `camelCase`, tabs, and a line break at the end of every file, text files included.
- [ ] Templates are written in Twig, the way phpBB 3.2 and later expect it. EPV and the sniffer don't check this, so run the three searches below. They should find nothing:
  - No old phpBB syntax in any template, included files too: no `<!-- IF -->`, `<!-- BEGIN -->` or `<!-- DEFINE -->`, and no `{L_NAME}`, `{VARIABLE}` or `{block.NAME}`. Code copied from prosilver often still has it.
  - No `loops.` in front of a block name. Write `{% if quickmod|length %}`, not `{% if loops.quickmod|length %}`.
  - Text and its colon are joined in one tag: `{{ lang('LAST_POST') ~ lang('COLON') }}`, not `{{ lang('LAST_POST') }}{{ lang('COLON') }}`. This one is a matter of style and doesn't block a release.

  ```bash
  grep -rnsE '<!-- [A-Z]+|(^|[^{])\{\$?[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*\}([^}]|$)' --include='*.html' styles adm
  grep -rnsE '\bloops\.' --include='*.html' --include='*.twig' styles adm
  grep -rnsE "\}\}\{\{ *lang\('COLON'\)" --include='*.html' --include='*.twig' styles adm
  ```
- [ ] Every phpBB function, constant, class, service and event it uses exists in the oldest phpBB version it allows and in each branch it supports. Search phpBB's code for each one. A function that phpBB 4.0 removed only fails when its page is opened.

## 2. Run it on every database

- [ ] `db-matrix.sh --keep` passes on SQLite, MySQL, MariaDB, PostgreSQL and MSSQL, for each phpBB branch it supports.

`--keep` leaves the boards in place for the next step.

## 3. Open every page

Run `page_tour.py` once for each phpBB branch, with `--odd-input`:

```bash
phpbb-test-board/page_tour.py vendor/name -s BOARD_ROOT -p PORT -o ~/tour-33 --odd-input \
  'one item=app.php/route/1' 'acp add=adm/index.php?i=-vendor-name-acp-main_module&mode=manage&action=add&sid={sid}'
```

First give the board something to show: fill in the extension's data for several members, and turn on what it works with, such as avatars. An empty page hides most faults.

- [ ] Every page is in the tour. The script finds the extension's modules and simple routes, and ends with a list of what it could not check. Go through that list, and add routes with parameters, ACP add, edit and delete pages, and later pages of a long list.
- [ ] The script reports no problem. Faults listed as phpBB's own were there without the extension.
- [ ] **Someone has looked at every picture in `index.html`**, desktop and phone. Look for things that overlap or are cut off, missing styling, empty boxes, missing colons, wrong plurals and text that makes no sense. The script can't see these.
- [ ] The settings the script found are all of the extension's yes/no and list settings.
- [ ] Settings that change how a page looks were looked at with every choice: `--setting-shots topic --setting-shots profile`.

## 4. Try to break it

`page_tour.py --odd-input` does part of this. Do the rest by hand, for what the extension has:

- [ ] Each setting on and off, as a guest and as a member. The script reloads the pages, but check that the setting does what its text says: something hidden from guests is hidden on every page, by its direct address too.
- [ ] What each kind of user is shown: guest, member, moderator and admin. Read the pages as each of them and look for anything that user may not know about, such as the title of an unapproved, deleted or private item, a name, a count or a link. Look in lists, search results, feeds and notifications too. The script can't tell that a page says too much.
- [ ] A member who has no data yet, and one whose data points to something that was deleted.
- [ ] A file the extension expects is missing from the server.
- [ ] Names an admin types: empty, only spaces, a duplicate in other letter case, `0`, accents, HTML, and a word that is also a phpBB language key, such as `Flags` or `Datetime`.
- [ ] Uploads: no file, a text or PHP file renamed to an image, two file endings, a file that is too large.
- [ ] Every form and link that changes something, as a user without the permission and without the form's token.
- [ ] Scripts on the page: change every list and button in the browser, with the setting that makes the field required both on and off.

## 5. Install, update and remove

- [ ] Update from the version that is on phpBB.com now, not only from the last development build, with real data in place. `rename_upgrade.py` does this for a change of vendor name.
- [ ] Update with the extension's folder read-only. An extension must not write to its own folder.
- [ ] Go back to the old version and forward again. If that can't work, the release notes say so.
- [ ] Disable the extension and delete its data. Nothing of it is left: tables, columns, settings, modules, permissions, notification types, scheduled tasks and uploaded files.
- [ ] Enable it again after that.

## 6. Before the pull request

- [ ] The version is the same in `composer.json`, the changelog, the README and wherever else it is written.
- [ ] The PHP and phpBB versions on its phpBB.com page match `composer.json`.
- [ ] Screenshots show the new version.
- [ ] The pull request says what was run on the final ZIP, what was found and fixed, and what was not tested.

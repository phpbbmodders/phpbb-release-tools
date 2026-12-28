#!/usr/bin/bash
# Option-handling tests for the phpbb-test-board tools: help output, exit
# status for bad arguments, and the error for a missing board. Does not build
# a board or contact phpBB, and run-unit-tests.sh, run-epv.sh and php-lint.sh are only given bad arguments;
# the Python scripts' first run creates their virtualenv
# (phpbb-test-board/.venv), which needs network access once.
# Usage: tests/test-phpbb-test-board.sh
# Exit status: 0 if every test passes, 1 otherwise.

set -uo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tools="$root/phpbb-test-board"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

failures=0

# Record the result of one test: check "<name>" <command...>
check() {
  local name="$1"
  shift
  if "$@"; then
    echo "ok   - $name"
  else
    echo "FAIL - $name"
    failures=$((failures + 1))
  fi
}

# Run a command, discard its output, and succeed if it exits with $1.
exits_with() {
  local want="$1"
  shift
  "$@" >/dev/null 2>&1
  [ "$?" -eq "$want" ]
}

# Succeed if the command's combined output contains $1, whatever its exit
# status (captured first, so pipefail doesn't turn a non-zero exit into a miss).
output_has() {
  local text="$1" out
  shift
  out="$("$@" 2>&1)"
  grep -qF -- "$text" <<<"$out"
}

# setup-board.sh
check "setup-board.sh --help exits 0" exits_with 0 "$tools/setup-board.sh" --help
check "setup-board.sh --help shows usage" output_has "Usage: setup-board.sh" "$tools/setup-board.sh" --help
check "setup-board.sh without --dir exits 2" exits_with 2 "$tools/setup-board.sh"
check "setup-board.sh unknown option exits 2" exits_with 2 "$tools/setup-board.sh" --bogus
check "setup-board.sh bad --version exits 2" exits_with 2 "$tools/setup-board.sh" -d "$tmp/board" -v 4.0.0

# smoke_test.py, feature_checks.py and screenshots.py
for script in smoke_test.py feature_checks.py screenshots.py; do
  check "$script --help exits 0" exits_with 0 "$tools/$script" --help
  check "$script without arguments exits 2" exits_with 2 "$tools/$script"
  check "$script with a non-git directory exits 2" exits_with 2 "$tools/$script" "$tmp" -b "$tmp"
done

mkdir -p "$tmp/repo"
git -C "$tmp/repo" init -q
check "smoke_test.py without a board reports how to create one" \
  output_has "setup-board.sh" env -u PHPBB_TEST_BOARD "$tools/smoke_test.py" "$tmp/repo"
check "smoke_test.py without a board exits 1" \
  exits_with 1 env -u PHPBB_TEST_BOARD "$tools/smoke_test.py" "$tmp/repo"
check "feature_checks.py with a missing board.env exits 1" \
  exits_with 1 "$tools/feature_checks.py" "$tmp/repo" -b "$tmp/no-board"
check "feature_checks.py --help lists the extensions with checks" \
  output_has "phpbbmodders/groupwarn" "$tools/feature_checks.py" --help
check "screenshots.py --help lists the extensions with screenshots" \
  output_has "phpbbmodders/documentation" "$tools/screenshots.py" --help
check "screenshots.py without --out exits 2" exits_with 2 "$tools/screenshots.py" "$tmp/repo"
check "screenshots.py --help describes --seed" output_has "--seed SCRIPT" "$tools/screenshots.py" --help
check "screenshots.py --help lists styles with screenshots" output_has "ProMinoDeux" "$tools/screenshots.py" --help
check "screenshots.py --help lists the Knowledge Base" output_has "phpbbmodders/knowledgebase" "$tools/screenshots.py" --help
check "screenshots.py with a missing --seed script exits 2" \
  exits_with 2 "$tools/screenshots.py" "$tmp/repo" -o "$tmp/out" --seed "$tmp/no-such-seed.php"
for script in smoke_test.py feature_checks.py screenshots.py; do
  check "$script --help describes --with" output_has "--with PATH[@REF]" "$tools/$script" --help
  check "$script --with a non-git directory exits 2" \
    exits_with 2 "$tools/$script" "$tmp/repo" --with "$tmp" -b "$tmp"
done

# page_a11y.py: arguments are checked before any board is touched
check "page_a11y.py --help exits 0" exits_with 0 "$tools/page_a11y.py" --help
check "page_a11y.py --help describes --keys" output_has "--keys" "$tools/page_a11y.py" --help
check "page_a11y.py without arguments exits 2" exits_with 2 "$tools/page_a11y.py"
check "page_a11y.py with a page lacking LABEL= exits 2" exits_with 2 "$tools/page_a11y.py" index.php
check "page_a11y.py with a missing seed-forum board exits 1" \
  exits_with 1 "$tools/page_a11y.py" -s "$tmp/no-board" "Index=index.php"

# page_tour.py: arguments, the output folder and the board are checked before a browser starts
mkdir -p "$tmp/not-a-tour"
echo "<p>something else</p>" >"$tmp/not-a-tour/index.html"
check "page_tour.py --help exits 0" exits_with 0 "$tools/page_tour.py" --help
check "page_tour.py --help describes --odd-input" output_has "--odd-input" "$tools/page_tour.py" --help
check "page_tour.py without arguments exits 2" exits_with 2 "$tools/page_tour.py"
check "page_tour.py with a bad extension name exits 2" \
  exits_with 2 "$tools/page_tour.py" not-an-extension -s "$tmp" -o "$tmp/tour"
check "page_tour.py with a page lacking LABEL= exits 2" \
  exits_with 2 "$tools/page_tour.py" vendor/name index.php -s "$tmp" -o "$tmp/tour"
check "page_tour.py with a --setting lacking a value exits 2" \
  exits_with 2 "$tools/page_tour.py" vendor/name -s "$tmp" -o "$tmp/tour" -t name
check "page_tour.py refuses an output folder it did not make" \
  output_has "not an earlier tour" "$tools/page_tour.py" vendor/name -s "$tmp" -o "$tmp/not-a-tour"
check "page_tour.py with a missing seed-forum board exits 1" \
  exits_with 1 "$tools/page_tour.py" vendor/name -s "$tmp/no-board" -o "$tmp/tour"

# page_orca.py: arguments and the board are checked before Orca or a private session starts
check "page_orca.py --help exits 0" exits_with 0 "$tools/page_orca.py" --help
check "page_orca.py --help describes --expect" output_has "--expect" "$tools/page_orca.py" --help
check "page_orca.py without arguments exits 2" exits_with 2 "$tools/page_orca.py"
check "page_orca.py with a page lacking LABEL= exits 2" exits_with 2 "$tools/page_orca.py" index.php
check "page_orca.py with a negative --tabs exits 2" exits_with 2 "$tools/page_orca.py" -t -1 "Index=index.php"
check "page_orca.py with a missing seed-forum board exits 1" \
  exits_with 1 "$tools/page_orca.py" -s "$tmp/no-board" "Index=index.php"

# acp_extension.py: arguments are checked before any board is contacted
check "acp_extension.py --help exits 0" exits_with 0 "$tools/acp_extension.py" --help
check "acp_extension.py --help describes --url" output_has "--url" "$tools/acp_extension.py" --help
check "acp_extension.py without arguments exits 2" exits_with 2 "$tools/acp_extension.py"
check "acp_extension.py with an unknown action exits 2" exits_with 2 "$tools/acp_extension.py" purge vendor/name
check "acp_extension.py with a bad extension name exits 2" exits_with 2 "$tools/acp_extension.py" enable not-an-extension
check "acp_extension.py --user without PHPBB_ADMIN_PASSWORD exits 2" \
  exits_with 2 env -u PHPBB_ADMIN_PASSWORD "$tools/acp_extension.py" enable vendor/name --user someone
check "acp_extension.py with no board at --url exits 1" \
  exits_with 1 "$tools/acp_extension.py" enable vendor/name --url http://127.0.0.1:9

# rename_upgrade.py: arguments are checked before any board is touched
renamed="$tmp/renamed-ext"
git init -q "$renamed"
printf '{"name": "vendor/example", "type": "phpbb-extension"}\n' >"$renamed/composer.json"
git -C "$renamed" add composer.json
git -C "$renamed" -c user.name=test -c user.email=test@example.com commit -qm "test extension"
check "rename_upgrade.py --help exits 0" exits_with 0 "$tools/rename_upgrade.py" --help
check "rename_upgrade.py --help describes --setting" output_has "--setting NAME=VALUE" "$tools/rename_upgrade.py" --help
check "rename_upgrade.py without arguments exits 2" exits_with 2 "$tools/rename_upgrade.py"
check "rename_upgrade.py with a non-git directory exits 2" \
  exits_with 2 "$tools/rename_upgrade.py" "$tmp" "$renamed" -b "$tmp"
check "rename_upgrade.py with the same name twice exits 2" \
  exits_with 2 "$tools/rename_upgrade.py" "$renamed" "$renamed" -b "$tmp"
check "rename_upgrade.py with the same name twice says why" \
  output_has "tests a change of name" "$tools/rename_upgrade.py" "$renamed" "$renamed" -b "$tmp"
check "rename_upgrade.py --with a non-git directory exits 2" \
  exits_with 2 "$tools/rename_upgrade.py" "$renamed" "$renamed" --with "$tmp" -b "$tmp"

# feature_checks.py --seed-board: runs against a seed-forum board; no board is built here
check "feature_checks.py --help describes --seed-board" \
  output_has "--seed-board BOARD_ROOT" "$tools/feature_checks.py" --help
check "feature_checks.py --seed-board without an installed board exits 1" \
  exits_with 1 "$tools/feature_checks.py" "$tmp/repo" --seed-board "$tmp/no-board"
check "feature_checks.py --seed-board with --with exits 2" \
  exits_with 2 "$tools/feature_checks.py" "$tmp/repo" --seed-board "$tmp" --with "$tmp/repo"

# screenshots.py --seed-board: arguments and a missing board only; no board is built here
jumpbox="$tmp/jumpbox-ext"
git init -q "$jumpbox"
printf '{"name": "phpbbmodders/restorejumpbox", "type": "phpbb-extension"}\n' >"$jumpbox/composer.json"
git -C "$jumpbox" add composer.json
git -C "$jumpbox" -c user.name=test -c user.email=test@example.com commit -qm "test extension"
check "screenshots.py --help describes --seed-board" \
  output_has "--seed-board BOARD_ROOT" "$tools/screenshots.py" --help
check "screenshots.py --help lists Restore Jumpbox" \
  output_has "phpbbmodders/restorejumpbox" "$tools/screenshots.py" --help
check "screenshots.py --seed-board with --with exits 2" \
  exits_with 2 "$tools/screenshots.py" "$jumpbox" -o "$tmp/out" --seed-board "$tmp" --with "$renamed"
check "screenshots.py --seed-board with --seed exits 2" \
  exits_with 2 "$tools/screenshots.py" "$jumpbox" -o "$tmp/out" --seed-board "$tmp" --seed "$jumpbox/composer.json"
check "screenshots.py --seed-board without an installed board exits 1" \
  exits_with 1 "$tools/screenshots.py" "$jumpbox" -o "$tmp/out" --seed-board "$tmp/no-board"

# db-matrix.sh: option handling only; no board or container is started
check "db-matrix.sh without arguments shows help and exits 0" exits_with 0 "$tools/db-matrix.sh"
check "db-matrix.sh --help shows usage" output_has "Usage: db-matrix.sh" "$tools/db-matrix.sh" --help
check "db-matrix.sh with an unknown option exits 2" exits_with 2 "$tools/db-matrix.sh" --nope "$tmp"
check "db-matrix.sh without board.database support in seed-forum exits 2" \
  exits_with 2 "$tools/db-matrix.sh" --seed-forum "$tmp" "$tmp/repo"
check "db-matrix.sh with a non-numeric --base-port exits 2" \
  exits_with 2 "$tools/db-matrix.sh" --base-port abc "$tmp/repo"

# template_a11y.py: icon-only links and buttons need a tooltip and screen-reader text
a11y="$tmp/a11y-ext/styles/prosilver/template/event"
mkdir -p "$a11y" "$tmp/a11y-good/styles/all/template"
printf '%s\n' \
  '<a href="{U_A}" title="{L_A}"><i class="icon fa-search fa-fw" aria-hidden="true"></i></a>' \
  '<a href="{U_B}"><i class="icon fa-eye fa-fw" aria-hidden="true"></i></a>' >"$a11y/bad.html"
printf '%s\n' \
  '<a href="{U_A}" title="{L_A}"><i class="icon fa-search fa-fw" aria-hidden="true"></i><span class="sr-only">{L_A}</span></a>' \
  '<button title="{{ lang('"'"'GO'"'"') }}" aria-label="{{ lang('"'"'GO'"'"') }}"><i class="icon fa-check"></i></button>' \
  '<a href="{U_C}"><i class="icon fa-eye fa-fw" aria-hidden="true"></i> {L_VISIBLE}</a>' \
  '<a href="{U_D}"><i class="icon acp-icon fa-arrow-up" title="{L_UP}"></i><span class="sr-only">{L_UP}</span></a>' \
  '<a href="{U_E}"><img src="banner.png" alt="{BANNER}"></a>' >"$tmp/a11y-good/styles/all/template/good.html"
check "template_a11y.py --help exits 0" exits_with 0 "$tools/template_a11y.py" --help
check "template_a11y.py without arguments exits 2" exits_with 2 "$tools/template_a11y.py"
check "template_a11y.py with a missing directory exits 2" exits_with 2 "$tools/template_a11y.py" "$tmp/no-such-dir"
check "template_a11y.py accepts labelled controls" exits_with 0 "$tools/template_a11y.py" "$tmp/a11y-good"
check "template_a11y.py exits 1 on unlabelled icons" exits_with 1 "$tools/template_a11y.py" "$tmp/a11y-ext"
check "template_a11y.py reports a missing screen-reader text" \
  output_has "bad.html:1: icon-only <a> without screen-reader text" "$tools/template_a11y.py" "$tmp/a11y-ext"
check "template_a11y.py reports a missing tooltip" \
  output_has "bad.html:2: icon-only <a> without a title (tooltip)" "$tools/template_a11y.py" "$tmp/a11y-ext"

# run-unit-tests.sh: option handling only; no phpBB checkout is cloned or run
mkdir -p "$tmp/ext-no-phpunit" "$tmp/ext-bad-name"
echo '{"name": "vendor/ext"}' >"$tmp/ext-no-phpunit/composer.json"
echo '{"name": "Not A Name"}' >"$tmp/ext-bad-name/composer.json"
touch "$tmp/ext-bad-name/phpunit.xml.dist"
mkdir -p "$tmp/ext-bad-name/tests/functional" "$tmp/ext-no-functional"
echo '{"name": "vendor/ext"}' >"$tmp/ext-no-functional/composer.json"
touch "$tmp/ext-no-functional/phpunit.xml.dist"
check "run-unit-tests.sh without arguments shows help and exits 0" \
  exits_with 0 "$tools/run-unit-tests.sh"
check "run-unit-tests.sh --help shows usage" output_has "Usage: run-unit-tests.sh" "$tools/run-unit-tests.sh" --help
check "run-unit-tests.sh with an unknown option exits 2" exits_with 2 "$tools/run-unit-tests.sh" --nope "$tmp"
check "run-unit-tests.sh with an unknown branch exits 2" \
  exits_with 2 "$tools/run-unit-tests.sh" -b 3.2.x "$tmp/ext-no-phpunit"
check "run-unit-tests.sh with a missing directory exits 2" exits_with 2 "$tools/run-unit-tests.sh" "$tmp/no-such-dir"
check "run-unit-tests.sh without phpunit.xml.dist exits 2" \
  exits_with 2 "$tools/run-unit-tests.sh" "$tmp/ext-no-phpunit"
check "run-unit-tests.sh without tests/functional exits 2" \
  exits_with 2 "$tools/run-unit-tests.sh" "$tmp/ext-no-functional"
check "run-unit-tests.sh says how to add tests/functional" \
  output_has "mkdir -p tests/functional" "$tools/run-unit-tests.sh" "$tmp/ext-no-functional"
check "run-unit-tests.sh with two directories exits 2" \
  exits_with 2 "$tools/run-unit-tests.sh" "$tmp/ext-no-phpunit" "$tmp/ext-bad-name"
check "run-unit-tests.sh rejects a composer name that is not vendor/name" \
  output_has "composer.json has no valid vendor/name" "$tools/run-unit-tests.sh" -e "$tmp/no-env" "$tmp/ext-bad-name"

# run-epv.sh: option handling only; no phpBB checkout is cloned or run
check "run-epv.sh without arguments shows help and exits 0" exits_with 0 "$tools/run-epv.sh"
check "run-epv.sh --help shows usage" output_has "Usage: run-epv.sh" "$tools/run-epv.sh" --help
check "run-epv.sh with an unknown option exits 2" exits_with 2 "$tools/run-epv.sh" --nope "$tmp"
check "run-epv.sh with an unknown branch exits 2" exits_with 2 "$tools/run-epv.sh" -b 3.2.x "$tmp/ext-no-phpunit"
check "run-epv.sh with a missing directory exits 2" exits_with 2 "$tools/run-epv.sh" "$tmp/no-such-dir"
check "run-epv.sh with two directories exits 2" \
  exits_with 2 "$tools/run-epv.sh" "$tmp/ext-no-phpunit" "$tmp/ext-bad-name"
check "run-epv.sh rejects a composer name that is not vendor/name" \
  output_has "composer.json has no valid vendor/name" "$tools/run-epv.sh" -e "$tmp/no-env" "$tmp/ext-bad-name"

# php-lint.sh: option handling only; every case exits before Docker is used
check "php-lint.sh without arguments shows help and exits 0" exits_with 0 "$tools/php-lint.sh"
check "php-lint.sh --help shows usage" output_has "Usage: php-lint.sh" "$tools/php-lint.sh" --help
check "php-lint.sh with an unknown option exits 2" exits_with 2 "$tools/php-lint.sh" --nope "$tmp"
check "php-lint.sh with a missing directory exits 2" exits_with 2 "$tools/php-lint.sh" "$tmp/no-such-dir"
check "php-lint.sh with two directories exits 2" exits_with 2 "$tools/php-lint.sh" "$tmp" "$tmp"
check "php-lint.sh with --php and no value exits 2" exits_with 2 "$tools/php-lint.sh" "$tmp" --php
check "php-lint.sh rejects a version that is not MAJOR.MINOR" \
  output_has "bad PHP version: '7'" "$tools/php-lint.sh" -p 7 "$tmp"
check "php-lint.sh rejects an image-like version" exits_with 2 "$tools/php-lint.sh" -p "7.4-cli;id" "$tmp"

if [ "$failures" -eq 0 ]; then
  echo "All tests passed."
else
  echo "$failures test(s) failed."
  exit 1
fi

"""
Shared helpers for the phpBB test board scripts.

The board is created by setup-board.sh, which writes DIR/board.env. The
scripts find it through --board-dir or the PHPBB_TEST_BOARD environment
variable. Everything here works on a local development board only.
"""
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

import requests


class Board:
    """A local phpBB test board described by DIR/board.env."""

    def __init__(self, board_dir: Optional[str], port: int = 8083) -> None:
        base = board_dir or os.environ.get("PHPBB_TEST_BOARD")
        if not base:
            raise SystemExit("error: no board: pass --board-dir or set PHPBB_TEST_BOARD (see setup-board.sh)")
        env_file = Path(base).expanduser().resolve() / "board.env"
        if not env_file.is_file():
            raise SystemExit(f"error: {env_file} not found; create the board with setup-board.sh first")
        env = dict(line.split("=", 1) for line in env_file.read_text().splitlines() if "=" in line)
        self.root = Path(env["PHPBB_BOARD"])
        self.db = Path(env["PHPBB_DB"])
        self.clean_db = Path(env["PHPBB_CLEAN_DB"])
        self.admin_user = env["PHPBB_ADMIN_USER"]
        self.admin_password = env["PHPBB_ADMIN_PASSWORD"]
        self.port = port
        self.base = f"http://localhost:{port}"
        self.php_log = Path(base).expanduser().resolve() / "php-errors.log"
        self.installed: list = []

    # -- board state -------------------------------------------------------

    def cli(self, *args: str) -> str:
        """Run phpBB's CLI and return its combined output."""
        r = subprocess.run(["php", "-d", "opcache.enable_cli=0", "bin/phpbbcli.php", *args],
                           cwd=self.root, capture_output=True, text=True)
        return r.stdout + r.stderr

    def purge_cache(self) -> None:
        """Delete the board's compiled cache."""
        for p in (self.root / "cache/production").glob("*"):
            if p.is_file():
                p.unlink()
            else:
                shutil.rmtree(p, ignore_errors=True)

    def sql(self, query: str, args: tuple = ()) -> list:
        """Run one SQL statement on the board's SQLite database."""
        con = sqlite3.connect(self.db)
        try:
            rows = con.execute(query, args).fetchall()
            con.commit()
            return rows
        finally:
            con.close()

    def php(self, code: str, check: bool = False) -> str:
        """Run PHP inside the board (common.php and functions_user.php loaded); return its output.

        With check=True a failing script (non-zero exit, such as a fatal
        error) raises RuntimeError instead of being ignored.
        """
        boot = ("define('IN_PHPBB',1);$phpbb_root_path='./';$phpEx='php';require 'common.php';"
                "require 'includes/functions_user.php';$user->session_begin();$auth->acl($user->data);$user->setup();")
        r = subprocess.run(["php", "-d", "opcache.enable_cli=0", "-r", boot + code],
                           cwd=self.root, capture_output=True, text=True)
        if check and r.returncode != 0:
            raise RuntimeError(f"PHP failed: {(r.stderr or r.stdout).strip()[-300:]}")
        return r.stdout

    def reset(self) -> None:
        """Restore the clean database and cache."""
        shutil.copy(self.clean_db, self.db)
        self.purge_cache()

    # -- extensions --------------------------------------------------------

    def install_ext(self, repo: Path, ref: str, needed: Sequence[tuple] = (),
                    before_enable: Callable = None) -> tuple:
        """Copy an extension from git into a clean board and enable it.

        needed lists (repo, ref) pairs of other extensions to copy and enable
        first, in order, for an extension that requires them. Returns
        (extension name, installed path, output of the enable command); when
        a needed extension fails to enable, the output says which one and the
        extension itself is not enabled. before_enable(board), when given, runs
        after the reset and just before the extension is enabled, for settings
        its ext.php checks before it can be enabled. The caller decides what a
        failed enable means.
        """
        self.reset()
        self.installed = []
        for dep_repo, dep_ref in needed:
            dep, _ = self._copy_ext(dep_repo, dep_ref)
            out = self.cli("extension:enable", dep)
            self.purge_cache()
            if "Successfully" not in out:
                name = ext_name(repo, ref)
                return name, self.root / "ext" / name, f"needed extension {dep} could not be enabled: {out.strip()}"
        ext, target = self._copy_ext(repo, ref)
        if before_enable:
            before_enable(self)
        out = self.cli("extension:enable", ext)
        self.purge_cache()
        return ext, target, out

    def _copy_ext(self, repo: Path, ref: str) -> tuple:
        """Copy an extension's files from git into ext/; return (name, path)."""
        vendor, name = ext_name(repo, ref).split("/")
        target = self.root / "ext" / vendor / name
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        self.installed.append(target)
        tar = subprocess.run(["git", "-C", str(repo), "archive", ref], capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(target)], input=tar, check=True)
        self.purge_cache()
        return f"{vendor}/{name}", target

    def remove_ext(self, target: Path) -> None:
        """Remove the installed extensions' files and restore the clean board.

        target is the path install_ext() returned; any needed extensions it
        installed alongside are removed too.
        """
        for path in {target, *self.installed}:
            shutil.rmtree(path, ignore_errors=True)
            parent = path.parent
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        self.installed = []
        self.reset()

    # -- styles ------------------------------------------------------------

    def install_style(self, repo: Path, ref: str) -> tuple:
        """Copy a style from git into a clean board, install it and make it every user's style.

        The style goes in styles/<name in lowercase letters and digits>/ and
        is registered directly in the database, the way ACP » Customise »
        Styles » Install does, which is only acceptable on a disposable test
        board. Returns (style name, installed path); remove it with
        remove_style().
        """
        self.reset()
        cfg = style_cfg(repo, ref)
        name = cfg["name"]
        directory = re.sub(r"[^a-z0-9]", "", name.lower())
        target = self.root / "styles" / directory
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        tar = subprocess.run(["git", "-C", str(repo), "archive", ref], capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(target)], input=tar, check=True)

        parent_id, parent_tree, bitfield = 0, "", ""
        if cfg.get("parent") and cfg["parent"] != name:
            rows = self.sql("SELECT style_id, style_path, style_parent_tree, bbcode_bitfield FROM phpbb_styles "
                            "WHERE style_name = ?", (cfg["parent"],))
            if not rows:
                raise RuntimeError(f"parent style {cfg['parent']} is not installed on the board")
            parent_id, parent_path, grandparents, bitfield = rows[0]
            parent_tree = f"{grandparents}/{parent_path}" if grandparents else parent_path
        self.sql("INSERT INTO phpbb_styles (style_name, style_copyright, style_active, style_path, bbcode_bitfield, "
                 "style_parent_id, style_parent_tree) VALUES (?, ?, 1, ?, ?, ?, ?)",
                 (name, cfg.get("copyright", ""), directory, bitfield or "kNg=", parent_id, parent_tree))
        style_id = self.sql("SELECT style_id FROM phpbb_styles WHERE style_path = ?", (directory,))[0][0]
        self.sql("UPDATE phpbb_config SET config_value = ? WHERE config_name = 'default_style'", (str(style_id),))
        self.sql("UPDATE phpbb_users SET user_style = ?", (style_id,))
        self.purge_cache()
        return name, target

    def remove_style(self, target: Path) -> None:
        """Remove a style installed by install_style() and restore the clean board."""
        shutil.rmtree(target, ignore_errors=True)
        self.reset()

    # -- web server and sessions -------------------------------------------

    @contextmanager
    def serve(self) -> Iterator[None]:
        """Serve the board with PHP's built-in server and error logging on."""
        self.php_log.write_text("")
        server = subprocess.Popen(["php", "-d", "opcache.enable=0", "-d", "log_errors=1",
                                   "-d", f"error_log={self.php_log}", "-S", f"localhost:{self.port}",
                                   "-t", str(self.root)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            # Wait for the server with a static file, so the check runs no
            # phpBB code (a first page load can have side effects, such as an
            # extension's deferred setup running before a test has prepared).
            for _ in range(50):
                try:
                    requests.head(f"{self.base}/images/index.htm", timeout=2)
                    break
                except requests.ConnectionError:
                    time.sleep(0.1)
            yield
        finally:
            server.terminate()
            server.wait()

    def php_errors(self) -> list:
        """Distinct PHP error-log entries from the last serve()."""
        log = self.php_log.read_text() if self.php_log.exists() else ""
        return sorted({re.sub(r"^\[[^\]]+\] ", "", line) for line in log.splitlines() if "PHP " in line})

    def login(self, session: requests.Session, username: Optional[str] = None,
              password: Optional[str] = None, acp: bool = False) -> str:
        """Log a session in (the board admin by default); return its session id.

        With acp=True the session is also marked as ACP-authenticated directly
        in the database, which is only acceptable on a disposable test board.
        """
        username = username or self.admin_user
        password = password or self.admin_password
        page = session.get(f"{self.base}/ucp.php?mode=login").text
        time.sleep(1.1)  # phpBB rejects forms submitted faster than its minimum form time
        fields = dict(re.findall(r'name="(form_token|creation_time|sid)" value="([^"]*)"', page))
        session.post(f"{self.base}/ucp.php?mode=login",
                     data={"username": username, "password": password, "login": "Login",
                           "redirect": "./index.php", **fields})
        sid = next((c.value for c in session.cookies if c.name.endswith("_sid")), "")
        if acp:
            self.sql("UPDATE phpbb_sessions SET session_admin = 1 WHERE session_id = ?", (sid,))
        return sid

    def add_user(self, name: str, password: str) -> int:
        """Create an active registered user; return its user_id."""
        out = self.php("$h=$phpbb_container->get('passwords.manager')->hash(" + json.dumps(password) + ");"
                       "echo user_add(['username'=>" + json.dumps(name) + ",'user_password'=>$h,"
                       "'user_email'=>" + json.dumps(f"{name}@example.com") + ",'group_id'=>2,"
                       "'user_type'=>USER_NORMAL,'user_regdate'=>time()]);")
        return int(out.strip().splitlines()[-1])

    def route(self, path: str) -> str:
        """Return the board-relative URL of an extension route (app.php/PATH on phpBB 3.3)."""
        return f"app.php/{path}"


class SeedBoard(Board):
    """An installed seed-forum board, on any database seed-forum supports.

    seed-forum builds and seeds the board, with its extensions enabled; this
    only drives it. PHP, SQL and phpBB's CLI run through seed-forum's
    bin/board-php.py (host PHP, or a driver container for MSSQL) and
    bin/board-sql.php (phpBB's own database layer), so the same checks work on
    SQLite, MySQL, MariaDB, PostgreSQL and MSSQL. The admin login is
    seed-forum's fixture admin. Nothing is installed or reset here: rebuild the
    board with seed-forum between runs that change it.
    """

    ADMIN_USER = "admin"
    ADMIN_PASSWORD = "KbTest1234!"

    def __init__(self, root: str, port: int, seed_forum: str) -> None:
        self.root = Path(root).expanduser().resolve()
        if not (self.root / "config.php").is_file():
            raise SystemExit(f"error: no installed board at {self.root}; build it with seed-forum first")
        self.seed_forum = Path(seed_forum).expanduser().resolve()
        if not (self.seed_forum / "bin/board-php.py").is_file():
            raise SystemExit(f"error: {self.seed_forum} has no bin/board-php.py; pass a seed-forum checkout "
                             "with board.database support")
        self.admin_user = self.ADMIN_USER
        self.admin_password = self.ADMIN_PASSWORD
        self.port = port
        self.base = f"http://localhost:{port}"
        # Inside the board, so a driver container can write it too.
        self.php_log = self.root / ".seed-forum-php-errors.log"
        self.installed = []
        constants = (self.root / "includes/constants.php").read_text()
        version = re.search(r"define\('PHPBB_VERSION', '([^']+)'\)", constants)
        self.version = version.group(1) if version else ""

    def _php(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        """Run PHP for this board through seed-forum's board-php.py."""
        r = subprocess.run(["python3", str(self.seed_forum / "bin/board-php.py"), str(self.root), *args],
                           cwd=self.root, capture_output=True, text=True, timeout=600)
        if check and r.returncode != 0:
            raise RuntimeError(f"PHP failed: {(r.stderr or r.stdout).strip()[-400:]}")
        return r

    def cli(self, *args: str) -> str:
        """Run phpBB's CLI and return its combined output."""
        r = self._php("bin/phpbbcli.php", *args, "--no-interaction", check=False)
        return r.stdout + r.stderr

    def purge_cache(self) -> None:
        """Purge the board's cache through phpBB's CLI."""
        out = self.cli("cache:purge")
        if "Purged" not in out and "purged" not in out:
            raise RuntimeError(f"cache purge failed: {out.strip()[-300:]}")

    def sql(self, query: str, args: tuple = ()) -> list:
        """Run one SQL statement through phpBB's database layer; return rows as tuples.

        Values come back as phpBB's driver returns them, which on most
        databases means strings, so compare numbers as strings.
        """
        r = self._php(str(self.seed_forum / "bin/board-sql.php"), str(self.root), query, json.dumps(list(args)))
        result = json.loads(r.stdout.strip().splitlines()[-1])
        return [tuple(row) for row in result] if isinstance(result, list) else []

    def php(self, code: str, check: bool = False) -> str:
        """Run PHP inside the board (common.php and functions_user.php loaded); return its output."""
        boot = ("define('IN_PHPBB',1);$phpbb_root_path='./';$phpEx='php';require 'common.php';"
                "require 'includes/functions_user.php';$user->session_begin();$auth->acl($user->data);$user->setup();")
        return self._php("-r", boot + code, check=check).stdout

    def reset(self) -> None:
        """Not available: rebuild a seed-forum board with seed-forum --reset."""
        raise RuntimeError("a seed-forum board is rebuilt with seed-forum --reset, not by feature checks")

    @contextmanager
    def serve(self) -> Iterator[None]:
        """Serve the board on its own port, with PHP error logging on.

        Refuses to start when something already answers on the port, so the
        checks never run against a leftover server for another board.
        """
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", self.port)) == 0:
                raise RuntimeError(f"port {self.port} is already in use; stop whatever serves it first")
        self.php_log.write_text("")
        server = subprocess.Popen(["python3", str(self.seed_forum / "bin/board-php.py"), str(self.root),
                                   "-d", "opcache.enable=0", "-d", "log_errors=1",
                                   "-d", f"error_log={self.php_log}", "-S", f"127.0.0.1:{self.port}",
                                   "-t", str(self.root)],
                                  cwd=self.root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(300):
                try:
                    requests.head(f"{self.base}/images/index.htm", timeout=2)
                    break
                except requests.ConnectionError:
                    time.sleep(0.1)
            yield
        finally:
            server.terminate()
            try:
                server.wait(timeout=20)
            except subprocess.TimeoutExpired:
                server.kill()

    def route(self, path: str) -> str:
        """Return the board-relative URL of an extension route (index.php/PATH on phpBB 4.0)."""
        return f"index.php/{path}" if self.version.startswith("4.") else f"app.php/{path}"


# Composer packages that are never phpBB extensions.
NOT_EXTENSIONS = re.compile(r"^(php|ext-.*|lib-.*|composer/.*|phpbb/phpbb)$")


def ext_name(repo: Path, ref: str) -> str:
    """Return the composer name (vendor/name) of an extension at a git ref."""
    return composer_json(repo, ref)["name"]


def composer_json(repo: Path, ref: str) -> dict:
    """Read composer.json from an extension checkout at a git ref."""
    out = subprocess.run(["git", "-C", str(repo), "show", f"{ref}:composer.json"],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def required_packages(repo: Path, ref: str) -> list:
    """Composer packages an extension requires that may be phpBB extensions.

    Composer can't tell a phpBB extension from a PHP library by name, so the
    caller should treat the result as "possibly needed", not a hard list.
    """
    require = composer_json(repo, ref).get("require", {})
    return sorted(name for name in require if not NOT_EXTENSIONS.match(name))


def is_style(repo: Path, ref: str) -> bool:
    """Whether a checkout at a git ref is a phpBB style (style.cfg at its root)."""
    return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{ref}:style.cfg"],
                          capture_output=True).returncode == 0


def style_cfg(repo: Path, ref: str) -> dict:
    """Read a style's style.cfg (name = value lines) at a git ref."""
    out = subprocess.run(["git", "-C", str(repo), "show", f"{ref}:style.cfg"],
                         capture_output=True, text=True, check=True).stdout
    cfg = {}
    for line in out.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            cfg[key.strip()] = value.strip()
    return cfg


def parse_spec(spec: str) -> tuple:
    """Split "PATH[@REF]" into (resolved path, ref); ref defaults to HEAD.

    Raises ValueError if PATH is not a git checkout.
    """
    path, _, ref = spec.partition("@")
    repo = Path(path).expanduser().resolve()
    if not (repo / ".git").exists():
        raise ValueError(f"{repo} is not a git checkout")
    return repo, ref or "HEAD"

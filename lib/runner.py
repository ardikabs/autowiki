from datetime import datetime, timezone
import fcntl
import hashlib
import importlib
import importlib.metadata
import json
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import TextIO
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit

import yaml
from mkdocs.commands.build import build
from mkdocs.config import load_config

CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", "/etc/wiki.yaml"))
LANDING_PAGE_TEMPLATE = Path(__file__).resolve().parent.parent / "site" / "index.html"
NAV_SCRIPT_TEMPLATE = Path(__file__).resolve().parent.parent / "site" / "autowiki-nav.js"
NOT_FOUND_PAGE_TEMPLATE = Path(__file__).resolve().parent.parent / "site" / "404.html"
FAVICON_TEMPLATE = Path(__file__).resolve().parent.parent / "site" / "favicon.svg"
__version__ = os.environ.get("AUTOWIKI_VERSION", "dev")
__commit__ = os.environ.get("AUTOWIKI_COMMIT", "")
__build_time__ = os.environ.get("AUTOWIKI_BUILD_TIME", "unknown")
DEFAULT_POLL_INTERVAL_SECONDS = 60
SYS_INFO_REFRESH_INTERVAL_SECONDS = 10
CONFIG_RELOAD_CHECK_INTERVAL_SECONDS = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("wiki-runner")

# Ensure MkDocs internal build logs are visible and bubble up
mkdocs_logger = logging.getLogger("mkdocs")
mkdocs_logger.setLevel(logging.INFO)

# Shutdown is owned by the manager process. Workers are separate processes so
# the manager can stop them reliably when they time out or receive SIGTERM.
stop_event = threading.Event()
last_built: dict[str, str] = {}
# Names still waiting to be checked in the current sweep over all repositories.
# A sweep drains in batches of at most max_workers as slots free up, so every
# entry is visited before the next sweep starts.
_sweep_pending: list[str] = []

# Default build timeout in seconds (10 minutes)
DEFAULT_BUILD_TIMEOUT_SECONDS = 600

# Default max concurrent builds
DEFAULT_MAX_CONCURRENT_BUILDS = 4

# One or more path segments. ".", "..", empty segments, and trailing slashes
# are rejected so pathlib cannot collapse them into a different directory.
_REPOSITORY_NAME = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*"
)

_HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
VALID_DEFAULT_THEMES = frozenset({"light", "dark", "system"})
ASSET_ALLOWED_SUFFIXES = frozenset({
    ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico",
})

LOGO_CACHE_REL_DIR = Path("_cache") / "logos"
LOGO_CACHE_URL_PREFIX = "/_cache/logos"
SYS_INFO_REL_PATH = Path("_sys") / "info"
MAX_REMOTE_LOGO_BYTES = 2 * 1024 * 1024  # 2 MiB
REMOTE_LOGO_TIMEOUT_SECONDS = 10
_CACHED_LOGO_FILENAME = re.compile(r"^[0-9a-f]{16}\.[a-z0-9]+$")
LOGO_CONTENT_TYPE_EXTS: dict[str, str] = {
    "image/svg+xml": ".svg",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/avif": ".avif",
    "image/x-icon": ".ico",
    "image/vnd.microsoft.icon": ".ico",
}
_GENERIC_LOGO_CONTENT_TYPES = frozenset({
    "",
    "application/octet-stream",
    "binary/octet-stream",
    "text/plain",
    "application/xml",
    "text/xml",
})
_portal_config_lock = threading.Lock()
_logo_sync_lock = threading.Lock()
_logo_sync_thread: threading.Thread | None = None
_logo_sync_pending: tuple[int, dict, Path] | None = None
_config_generation = 0

DEFAULT_PORTAL_CONFIG: dict[str, object] = {
    "name": "autowiki",
    "prefix": "auto",
    "suffix": "wiki",
    "logo_url": "",
    "logo_mark": "a",
    "theme_color": "#315fce",
    "background_color": "#f5f3ed",
    "dark_background_color": "#161816",
    "ink_color": "#22251f",
    "card_color": "#fffefa",
    "default_theme": "light",
    "tagline": "Your engineering wiki, automatically built from Git.",
    "tagline_accent": "automatically built from Git.",
    "description": (
        "One home for your team's documentation. autowiki keeps it current "
        "from the repositories you already work in, so the knowledge is ready "
        "when you need it."
    ),
    "top_note": "GIT-SOURCED · ALWAYS REBUILDING",
    "footer_text": "Source of truth: your Git repositories.",
    "footer_meta": "",
    "docs_title": "Documentation library",
    "services_title": "Services",
    "open_services_in_new_tab": True,
}

VALID_BUILD_MODES = frozenset({"auto", "mkdocs", "static"})

STATIC_ALLOWED_SUFFIXES = frozenset({
    ".html", ".htm", ".css", ".js", ".mjs", ".json", ".xml",
    ".txt", ".md", ".svg", ".png", ".jpg", ".jpeg", ".gif",
    ".webp", ".avif", ".ico", ".woff", ".woff2", ".ttf",
    ".eot", ".otf", ".pdf", ".map", ".webmanifest",
})


def resolve_build_mode(repo: dict) -> str:
    """Return the build mode for a repository entry (default 'auto')."""
    mode = repo.get("mode", "auto")
    if mode is None:
        return "auto"
    if not isinstance(mode, str) or mode not in VALID_BUILD_MODES:
        raise ValueError(f"Invalid build mode: {mode!r}")
    return mode


def find_mkdocs_config(docs_path: Path) -> Path | None:
    """Return the MkDocs config file for docs_path, or None if absent."""
    if docs_path.is_file():
        return docs_path
    if not docs_path.is_dir():
        return None
    for candidate in ("mkdocs.yml", "mkdocs.yaml"):
        config = docs_path / candidate
        if config.is_file():
            return config
    return None


def inject_nav_script(html_path: Path, nav_script_path: str) -> bool:
    """Inject the portal nav script into one HTML file. Returns True if changed."""
    try:
        text = html_path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        logger.warning("Skipping nav injection for %s (unreadable)", html_path)
        return False
    tag = f'<script src="{nav_script_path}" defer></script>'
    if nav_script_path in text:
        return False
    match = list(re.finditer(r"</body\s*>", text, re.IGNORECASE))
    if match:
        pos = match[-1].start()
        text = text[:pos] + tag + text[pos:]
    else:
        text = text + tag
    try:
        html_path.write_text(text, encoding="utf-8")
    except OSError:
        logger.warning("Skipping nav injection for %s (unwritable)", html_path)
        return False
    return True


def publish_static_directory(
    name: str,
    docs_path: Path,
    output_dir: Path,
    base_url: str,
) -> int:
    """Copy a pre-built static directory into output_dir. Returns file count."""
    if not docs_path.is_dir():
        raise ValueError(f"Static docs path for {name} must be a directory: {docs_path}")
    docs_resolved = docs_path.resolve()
    parsed_base = urlsplit(base_url)
    base_path = parsed_base.path.rstrip("/")
    nav_script_path = f"{base_path}/autowiki-nav.js" if base_path else "/autowiki-nav.js"

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    safe = name.replace("/", "_")
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".tmp-{safe}-", dir=str(output_dir.parent)))
    count = 0
    try:
        for current_root, dirnames, filenames in os.walk(docs_resolved, followlinks=True):

            kept_dirs: list[str] = []
            for entry in list(dirnames):
                if entry.startswith(".") or entry == "__pycache__":
                    continue
                full = Path(current_root) / entry
                if full.is_symlink():
                    try:
                        resolved = full.resolve()
                    except OSError:
                        logger.debug("Skipping symlinked dir %s (unresolvable)", full)
                        continue
                    if not resolved.is_relative_to(docs_resolved):
                        logger.debug("Skipping symlinked dir %s (escapes docs root)", full)
                        continue
                    if not resolved.is_dir():
                        logger.debug("Skipping symlinked dir %s (not a directory)", full)
                        continue
                kept_dirs.append(entry)

            dirnames[:] = kept_dirs
            for filename in filenames:
                if filename.startswith("."):
                    continue
                src = Path(current_root) / filename
                if src.suffix.lower() not in STATIC_ALLOWED_SUFFIXES:
                    continue
                if src.is_symlink():
                    try:
                        resolved = src.resolve()
                    except OSError:
                        logger.debug("Skipping symlink %s (unresolvable)", src)
                        continue
                    if not resolved.is_relative_to(docs_resolved) or not resolved.is_file():
                        logger.debug("Skipping symlink %s (escapes docs root or not a file)", src)
                        continue
                    copy_from = resolved
                else:
                    if not src.is_file():
                        continue
                    copy_from = src
                try:
                    rel = (Path(current_root) / filename).relative_to(docs_resolved)
                except ValueError:
                    continue
                dest = tmp_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(copy_from, dest)
                try:
                    dest.chmod(0o644)
                except OSError:
                    pass
                if dest.suffix.lower() in (".html", ".htm"):
                    inject_nav_script(dest, nav_script_path)
                count += 1

        for current_root, dirnames, _filenames in os.walk(tmp_dir):
            for entry in dirnames:
                try:
                    (Path(current_root) / entry).chmod(0o755)
                except OSError:
                    pass

        try:
            tmp_dir.chmod(0o755)
        except OSError:
            pass
        if count == 0:
            logger.warning("Static directory for %s is empty after filtering: %s", name, docs_path)
        if not (tmp_dir / "index.html").is_file():
            logger.warning("Static directory for %s has no index.html; it will be hidden from the catalog", name)
        else:
            logger.info("Published static site for %s from %s (%d files)", name, docs_path, count)
        if output_dir.exists() or output_dir.is_symlink():
            if output_dir.is_symlink() or output_dir.is_file():
                output_dir.unlink()
            else:
                shutil.rmtree(output_dir)
        os.replace(tmp_dir, output_dir)
        return count
    except ValueError:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError(f"Static publish failed for {name}: {exc}") from exc


def handle_shutdown(signum, _frame):
    signame = signal.Signals(signum).name
    logger.info("Received %s; stopping repository workers...", signame)
    stop_event.set()


def is_stop_requested() -> bool:
    return stop_event.is_set()


def git(checkout_dir: Path, *args: str) -> str:
    """Run Git without logging its arguments, which could contain credentials."""
    # Auto maintenance detaches from the worker and outlives it; checkouts are
    # shallow and re-fetched each poll, so it buys nothing.
    result = subprocess.run(
        ["git", "-c", "maintenance.auto=false", "-C", str(checkout_dir), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        # Avoid logging raw stderr: it may contain a credential-bearing URL.
        raise RuntimeError(f"Git command failed with exit code {result.returncode}")
    return result.stdout.strip()


def canonical_repository_identity(remote: str) -> str:
    """Normalize common HTTPS/SSH Git URL forms into a lock identity."""
    value = remote.strip()
    if "://" in value:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        path = parsed.path.lstrip("/")
        if parsed.port is not None:
            is_default_port = (
                parsed.scheme.lower() == "https" and parsed.port == 443
            ) or (parsed.scheme.lower() == "ssh" and parsed.port == 22)
            if not is_default_port:
                host = f"{host}:{parsed.port}"
    elif "@" in value:
        host_part, path = value.split("@", 1)[1].split(":", 1)
        host = host_part.split(":", 1)[0]
    elif ":" in value:
        host, path = value.split(":", 1)
    else:
        host, path = "", value

    path = path.rstrip("/")
    if path.lower().endswith(".git"):
        path = path[:-4]
    return f"{host.lower()}/{path}"


def canonical_repository_name(name: object) -> str:
    """Return a relative repository name that cannot collapse to another path."""
    if not isinstance(name, str) or _REPOSITORY_NAME.fullmatch(name) is None:
        raise ValueError(f"Invalid repository name: {name!r}")
    return name


def contained_directory(root: Path, name: str) -> Path:
    """Resolve name under root and reject symlink escapes."""
    root_resolved = root.resolve()
    resolved = (root / name).resolve()
    if resolved == root_resolved or not resolved.is_relative_to(root_resolved):
        raise ValueError(f"Repository path escapes its root: {name!r}")
    return resolved


def assert_no_nested_repository_names(names: list[str]) -> None:
    """Reject a repository whose directory contains another repository."""
    ordered = sorted(names)
    for parent, child in zip(ordered, ordered[1:]):
        if child.startswith(parent + "/"):
            raise ValueError(
                f"Repository name {child!r} is nested inside {parent!r}"
            )


def assert_no_git_ancestor(root: Path, checkout: Path) -> None:
    """Refuse to init a checkout inside a Git worktree already on disk."""
    root_resolved = root.resolve()
    current = checkout.parent
    while current.resolve().is_relative_to(root_resolved) and current.resolve() != root_resolved:
        if (current / ".git").exists():
            raise RuntimeError(
                f"{checkout} is inside an existing Git checkout at {current}"
            )
        if current == current.parent:
            return
        current = current.parent


def acquire_repository_locks(
    repo: dict,
    lock_dir: Path,
    repo_dir: Path,
) -> list[TextIO] | None:
    """Acquire nonblocking locks for both checkout name and normalized remote."""
    lock_dir.mkdir(parents=True, exist_ok=True)
    identity = canonical_repository_identity(repo["git"])
    checkout_identity = str((repo_dir / repo["name"]).resolve())
    keys = sorted({f"remote:{identity}", f"checkout:{checkout_identity}"})
    handles = []
    try:
        for key in keys:
            filename = hashlib.sha256(key.encode("utf-8")).hexdigest() + ".lock"
            handle = (lock_dir / filename).open("a")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                raise
            handles.append(handle)
        return handles
    except BlockingIOError:
        release_repository_locks(handles)
        return None
    except Exception:
        release_repository_locks(handles)
        raise


def release_repository_locks(handles: list[TextIO] | None) -> None:
    """Release file-lock handles acquired for a worker."""
    if handles is None:
        return
    for handle in reversed(handles):
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def terminate_process_group(
    proc: subprocess.Popen,
    grace_seconds: float = 10,
) -> None:
    """Terminate a worker and its child processes, then reap it."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        if proc.poll() is not None:
            return

    try:
        proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        logger.warning("Worker pid=%s ignored SIGTERM; escalating to SIGKILL", proc.pid)

    # Kill group members even if the worker exited first; children may still run.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # On platforms without usable process-group signaling, kill the worker.
        if proc.poll() is None:
            proc.kill()
    proc.wait()


def sync_repository(repo: dict, repo_dir: Path) -> tuple[Path, str]:
    """Sync repository and return (checkout_dir, revision)."""
    name = canonical_repository_name(repo["name"])
    checkout_dir = contained_directory(repo_dir, name)
    assert_no_git_ancestor(repo_dir, checkout_dir)

    if not checkout_dir.exists():
        checkout_dir.mkdir(parents=True)
        git(checkout_dir, "init", "--quiet")
    elif not (checkout_dir / ".git").exists():
        if any(checkout_dir.iterdir()):
            raise RuntimeError(
                f"{checkout_dir} exists but is not an empty Git checkout"
            )
        git(checkout_dir, "init", "--quiet")

    remote = subprocess.run(
        ["git", "-C", str(checkout_dir), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        check=False,
    )

    if remote.returncode == 0:
        git(checkout_dir, "remote", "set-url", "origin", repo["git"])
    else:
        git(checkout_dir, "remote", "add", "origin", repo["git"])

    # Check for stop signal before fetch
    if is_stop_requested():
        raise InterruptedError("Shutdown requested during sync")

    # Fetch only the configured ref and its tip commit.
    git(
        checkout_dir,
        "fetch",
        "--depth=1",
        "--force",
        "--no-tags",
        "origin",
        repo["revision"],
    )
    revision = git(checkout_dir, "rev-parse", "FETCH_HEAD^{commit}")
    return checkout_dir, revision


def install_requirements(requirements_file: Path, lock_dir: Path) -> None:
    """Install pip requirements under a cross-process lock."""
    logger.info("Installing requirements from %s", requirements_file)
    import fcntl

    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / "pip-install.lock"
    with lock_path.open("w") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-cache-dir",
                "-r",
                str(requirements_file),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        if proc.stdout:
            for line in proc.stdout:
                cleaned = line.rstrip("\r\n")
                if cleaned:
                    logger.info("[pip] %s", cleaned)

        returncode = proc.wait()
        if returncode != 0:
            logger.error(
                "pip install failed for %s (exit code %s)",
                requirements_file,
                returncode,
            )
            raise RuntimeError(
                f"Failed to install dependencies from {requirements_file}"
            )
    importlib.invalidate_caches()
    logger.info("Successfully installed requirements from %s", requirements_file)


def build_repository(
    repo: dict,
    checkout_dir: Path,
    revision: str,
    base_url: str,
    site_dir: Path,
    lock_dir: Path,
) -> None:
    """Build MkDocs documentation with stop signal checking."""
    name = canonical_repository_name(repo["name"])
    output_dir = contained_directory(site_dir, name)

    # Reset tracked changes and remove untracked/ignored checkout contents,
    # so the working tree matches the fetched commit.
    git(checkout_dir, "checkout", "--force", "--detach", revision)
    git(checkout_dir, "clean", "-fdx")

    docs_path = (checkout_dir / repo["docs"]).resolve()
    checkout_root = checkout_dir.resolve()

    if not docs_path.is_relative_to(checkout_root):
        raise ValueError(f"Docs path for {name} must be inside its checkout")

    mode = resolve_build_mode(repo)
    if mode == "static":
        if docs_path.is_file():
            raise ValueError(f"Static docs path for {name} must be a directory: {docs_path}")
        if not docs_path.is_dir():
            raise FileNotFoundError(f"Missing docs directory in: {docs_path}")
        publish_static_directory(name, docs_path, output_dir, base_url)
        return

    mkdocs_config = find_mkdocs_config(docs_path)
    if mkdocs_config is not None:
        pass  # MkDocs path below (mkdocs mode, or auto + config found)
    elif mode == "mkdocs":
        raise FileNotFoundError(f"Missing MkDocs config in: {docs_path}")
    else:
        # auto with no config -> static path
        if not docs_path.is_dir():
            raise FileNotFoundError(f"Missing docs directory in: {docs_path}")

        publish_static_directory(name, docs_path, output_dir, base_url)
        return

    # Check for requirements.txt in docs directory (e.g. website/requirements.txt) or repo root
    req_candidates = [
        (docs_path if docs_path.is_dir() else docs_path.parent) / "requirements.txt",
        checkout_dir / "requirements.txt",
    ]

    for req_file in req_candidates:
        if req_file.is_file():
            install_requirements(req_file, lock_dir)
            break

    logger.info("Loading MkDocs configuration from %s", mkdocs_config)
    try:
        config = load_config(
            config_file=str(mkdocs_config),
            site_url=f"{base_url.rstrip('/')}/{name}/",
            site_dir=str(output_dir),
        )
    except Exception as exc:
        raise RuntimeError(
            f"Failed to load MkDocs configuration for {name}: {exc}"
        ) from exc

    # Inject autowiki navigation script so users can navigate back to the portal
    parsed_base = urlsplit(base_url)
    base_path = parsed_base.path.rstrip("/")
    nav_script_path = f"{base_path}/autowiki-nav.js" if base_path else "/autowiki-nav.js"
    extra_js = config.setdefault("extra_javascript", [])
    if nav_script_path not in extra_js:
        extra_js.append(nav_script_path)

    logger.info("Building documentation for %s into %s", name, output_dir)
    try:
        build(config)
    except Exception as exc:
        raise RuntimeError(
            f"MkDocs build failed for {name} at revision {revision}: {exc}"
        ) from exc

def build_worker(payload: dict) -> int:
    """Sync/build one repo under the lock inherited from the manager."""
    repo = payload["repo"]
    name = repo["name"]
    try:
        checkout_dir, revision = sync_repository(repo, Path(payload["repo_dir"]))
        if revision == payload.get("last_built"):
            logger.info("%s already built at %s", name, revision)
            Path(payload["result_path"]).write_text(
                json.dumps({"revision": revision, "built": False}),
                encoding="utf-8",
            )
            return 0

        build_repository(
            repo=repo,
            checkout_dir=checkout_dir,
            revision=revision,
            base_url=payload["base_url"],
            site_dir=Path(payload["site_dir"]),
            lock_dir=Path(payload["lock_dir"]),
        )
        Path(payload["result_path"]).write_text(
            json.dumps({"revision": revision, "built": True}),
            encoding="utf-8",
        )
        return 0
    except Exception:
        logger.exception("Sync/build failed for %s", name)
        return 1


def launch_worker(repo: dict, repo_dir: Path, site_dir: Path, base_url: str,
                  last_revision: str | None,
                  lock_dir: Path,
                  lock_handles: list[TextIO]) -> tuple[subprocess.Popen, Path]:
    """Launch an isolated process; a process group lets timeout kill child tools too."""
    result_fd, result_name = tempfile.mkstemp(prefix="autowiki-result-")
    os.close(result_fd)
    result_path = Path(result_name)
    result_path.unlink()
    payload = {
        "repo": repo,
        "repo_dir": str(repo_dir),
        "site_dir": str(site_dir),
        "base_url": base_url,
        "lock_dir": str(lock_dir),
        "last_built": last_revision,
        "result_path": str(result_path),
    }
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--worker"],
        stdin=subprocess.PIPE,
        text=True,
        start_new_session=True,
        pass_fds=tuple(handle.fileno() for handle in lock_handles),
    )
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(payload))
        proc.stdin.close()
    except Exception:
        terminate_process_group(proc)
        release_repository_locks(lock_handles)
        result_path.unlink(missing_ok=True)
        raise
    # Keep the manager's descriptors open too: this keeps the lock held until
    # the manager has observed/reaped the worker, even if the worker is killed.
    return proc, result_path


def stream_process_output(pipe, prefix: str) -> None:
    """Continuously read lines from a pipe and log them."""
    try:
        with pipe:
            for line in iter(pipe.readline, ""):
                cleaned = line.rstrip("\r\n")
                if cleaned:
                    logger.info("[%s] %s", prefix, cleaned)
    except Exception:
        logger.exception("Error reading output from %s", prefix)


def start_nginx() -> subprocess.Popen:
    t_proc = subprocess.run(
        ["nginx", "-t"],
        capture_output=True,
        text=True,
        check=False,
    )
    t_output = (t_proc.stdout + "\n" + t_proc.stderr).strip()
    for line in t_output.splitlines():
        cleaned = line.strip()
        if cleaned:
            logger.info("[nginx -t] %s", cleaned)

    if t_proc.returncode != 0:
        raise RuntimeError(
            f"Nginx configuration test failed (status {t_proc.returncode})"
        )

    proc = subprocess.Popen(
        ["nginx", "-g", "daemon off;"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    if proc.stdout:
        reader_thread = threading.Thread(
            target=stream_process_output,
            args=(proc.stdout, "nginx"),
            daemon=True,
        )
        reader_thread.start()

    # Detect an immediate startup failure.
    time.sleep(0.2)
    if proc.poll() is not None:
        raise RuntimeError(f"Nginx exited during startup (status {proc.returncode})")

    logger.info("Nginx started (pid=%s)", proc.pid)
    return proc


def stop_nginx(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return

    logger.info("Requesting graceful Nginx shutdown (pid=%s)", proc.pid)
    proc.send_signal(signal.SIGQUIT)

    try:
        proc.wait(timeout=30)
        logger.info("Nginx stopped gracefully")
    except subprocess.TimeoutExpired:
        logger.warning("Nginx did not stop within 30s; sending SIGTERM")
        proc.terminate()
        try:
            proc.wait(timeout=10)
            logger.info("Nginx stopped after SIGTERM")
        except subprocess.TimeoutExpired:
            logger.error("Nginx did not stop; sending SIGKILL")
            proc.kill()
            proc.wait()
            logger.info("Nginx killed with SIGKILL")


def deduplicate_repositories(repositories: list[dict]) -> list[dict]:
    """
    Deduplicate repositories by canonical name, keeping the first occurrence.
    Logs a warning when duplicates are found.
    """
    seen_names: set[str] = set()
    unique_repos: list[dict] = []

    for repo in repositories:
        raw_name = repo.get("name")
        if not raw_name:
            logger.warning("Skipping repository without a name")
            continue
        try:
            name = canonical_repository_name(raw_name)
        except ValueError:
            logger.warning("Skipping repository with invalid name %r", raw_name)
            continue

        if not isinstance(repo.get("git"), str) or not repo["git"].strip():
            logger.warning("Skipping repository %s without a Git remote", name)
            continue
        if not isinstance(repo.get("revision"), str) or not repo["revision"].strip():
            logger.warning("Skipping repository %s without a revision", name)
            continue
        mode = repo.get("mode", "auto")
        if mode is None:
            mode = "auto"
        if not isinstance(mode, str) or mode not in VALID_BUILD_MODES:
            logger.warning("Skipping repository %s with invalid mode %r", name, repo.get("mode"))
            continue
        if name in seen_names:
            logger.warning(
                "Duplicate repository name '%s' found, skipping. "
                "First occurrence wins.", name
            )
            continue
        seen_names.add(name)
        unique_repos.append({**repo, "name": name})

    if len(unique_repos) != len(repositories):
        logger.warning(
            "Skipped %d invalid or duplicate repository entries",
            len(repositories) - len(unique_repos),
        )

    return unique_repos


def deduplicate_repository_sources(repositories: list[dict]) -> list[dict]:
    """Keep the first configured name for each normalized Git remote."""
    seen_sources: set[str] = set()
    unique_repos: list[dict] = []
    for repo in repositories:
        identity = canonical_repository_identity(repo["git"])
        if identity in seen_sources:
            logger.warning(
                "Repository %s uses a remote already registered; first entry wins",
                repo["name"],
            )
            continue
        seen_sources.add(identity)
        unique_repos.append(repo)
    if len(unique_repos) != len(repositories):
        logger.warning(
            "Skipped %d duplicate repository source entries",
            len(repositories) - len(unique_repos),
        )
    return unique_repos


def build_catalog(repositories: list[dict], site_dir: Path) -> list[dict[str, str]]:
    """Build landing-page entries only for documentation sites already published."""
    catalog = []
    for repo in repositories:
        name = repo["name"]
        index_path = site_dir / name / "index.html"
        if not index_path.is_file() or index_path.resolve() == (site_dir / "index.html").resolve():
            continue
        catalog.append(
            {
                "name": name,
                "label": repo.get("label") or name,
                "url": f"/{name}/",
                "description": repo.get("description")
                or f"Documentation maintained from {name}.",
            }
        )
    return catalog


def install_landing_page(site_dir: Path) -> None:
    """Install static portal pages and navigation assets into site_dir."""
    site_dir.mkdir(parents=True, exist_ok=True)
    landing_page = site_dir / "index.html"
    if not landing_page.exists() and LANDING_PAGE_TEMPLATE.is_file():
        shutil.copyfile(LANDING_PAGE_TEMPLATE, landing_page)

    not_found_page = site_dir / "404.html"
    if (
        not not_found_page.exists()
        and not not_found_page.is_symlink()
        and NOT_FOUND_PAGE_TEMPLATE.is_file()
    ):
        shutil.copyfile(NOT_FOUND_PAGE_TEMPLATE, not_found_page)

    favicon = site_dir / "favicon.svg"
    if not favicon.exists() and not favicon.is_symlink() and FAVICON_TEMPLATE.is_file():
        shutil.copyfile(FAVICON_TEMPLATE, favicon)

    nav_script = site_dir / "autowiki-nav.js"
    if NAV_SCRIPT_TEMPLATE.is_file():
        shutil.copyfile(NAV_SCRIPT_TEMPLATE, nav_script)


def _clean_text(value: object, fallback: str = "") -> str:
    if isinstance(value, str):
        return value.strip()
    return fallback


def _is_safe_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate:
        return False
    if candidate.startswith("/") and not candidate.startswith("//"):
        return True
    parsed = urlsplit(candidate)
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _clean_color(value: object, fallback: str) -> str:
    if isinstance(value, str):
        candidate = value.strip()
        if _HEX_COLOR.fullmatch(candidate):
            return candidate.lower()
        if candidate:
            logger.warning("Ignoring invalid hex color %r; using %s", value, fallback)
    return fallback


def _is_remote_logo_caching_enabled(settings: dict) -> bool:
    raw = settings.get("portal")
    portal_settings = raw if isinstance(raw, dict) else {}
    enabled = portal_settings.get("cache_remote_logos")
    if isinstance(enabled, bool):
        return enabled
    return True


def _redact_url_for_log(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.username is None and parsed.password is None:
        return url
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, ""))


def _remote_logo_key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def _logo_cache_dir(site_dir: Path) -> Path:
    return site_dir / LOGO_CACHE_REL_DIR


def _read_logo_cache_meta(cache_dir: Path, key: str) -> dict | None:
    meta_path = cache_dir / f".{key}.json"
    if not meta_path.is_file() or meta_path.is_symlink():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    filename = data.get("filename")
    if not isinstance(filename, str) or _CACHED_LOGO_FILENAME.fullmatch(filename) is None:
        return None
    return data


def _write_logo_cache_meta(cache_dir: Path, key: str, meta: dict) -> None:
    meta_path = cache_dir / f".{key}.json"
    fd, tmp_name = tempfile.mkstemp(prefix=f".tmp-meta-{key}-", dir=str(cache_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(meta, handle, indent=2)
        os.replace(tmp_path, meta_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _lookup_cached_remote_logo(url: str, site_dir: Path) -> str | None:
    cache_dir = _logo_cache_dir(site_dir)
    key = _remote_logo_key(url)
    meta = _read_logo_cache_meta(cache_dir, key)
    if meta is None or meta.get("url") != url:
        return None
    filename = meta["filename"]
    cached_file = cache_dir / filename
    if not cached_file.is_file() or cached_file.is_symlink():
        return None
    return f"{LOGO_CACHE_URL_PREFIX}/{filename}"


def _looks_like_html(data: bytes) -> bool:
    head = data[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if head.startswith((b"<!doctype html", b"<html")):
        return True
    html_pos = head.find(b"<html")
    svg_pos = head.find(b"<svg")
    return html_pos != -1 and (svg_pos == -1 or html_pos < svg_pos)


def _sniff_image_extension(data: bytes) -> str | None:
    if not data:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and (
        b"avif" in data[8:32] or b"avis" in data[8:32]
    ):
        return ".avif"
    if data.startswith((b"\x00\x00\x01\x00", b"\x00\x00\x02\x00")):
        return ".ico"
    if not _looks_like_html(data):
        text_head = data[:4096].decode("utf-8", errors="ignore").lstrip("\ufeff \t\r\n").lower()
        if "<svg" in text_head and text_head.startswith(("<svg", "<?xml", "<!--", "<!doctype svg")):
            return ".svg"
    return None


def _detect_logo_extension(content_type: str, data: bytes) -> str | None:
    if not data or _looks_like_html(data):
        return None
    mime = content_type.split(";", 1)[0].strip().lower()
    sniffed = _sniff_image_extension(data)
    if mime in LOGO_CONTENT_TYPE_EXTS:
        declared = LOGO_CONTENT_TYPE_EXTS[mime]
        if declared == ".svg":
            return ".svg" if sniffed == ".svg" else None
        return sniffed or declared
    if mime in _GENERIC_LOGO_CONTENT_TYPES:
        return sniffed
    return None


class _SafeLogoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise urllib.error.URLError(
                f"Refusing redirect to unsafe URL: {_redact_url_for_log(newurl)!r}"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _ensure_logo_cache_dir(site_dir: Path) -> Path:
    cache_root = site_dir / LOGO_CACHE_REL_DIR.parent
    cache_dir = _logo_cache_dir(site_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    for directory in (cache_root, cache_dir):
        try:
            directory.chmod(0o755)
        except OSError:
            pass
    return cache_dir


def _collect_remote_logo_urls(settings: dict) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    def add_candidate(raw: object) -> None:
        cleaned = _clean_text(raw)
        if not cleaned:
            return
        lower = cleaned.lower()
        if not (lower.startswith("http://") or lower.startswith("https://")):
            return
        parsed = urlsplit(cleaned)
        if not parsed.netloc or cleaned in seen:
            return
        seen.add(cleaned)
        urls.append(cleaned)

    portal_raw = settings.get("portal")
    if isinstance(portal_raw, dict):
        add_candidate(portal_raw.get("logo_url"))

    services_raw = settings.get("services")
    if isinstance(services_raw, list):
        seen_service_ids: set[str] = set()
        for entry in services_raw:
            if not isinstance(entry, dict):
                continue
            name = _clean_text(entry.get("name")) or _clean_text(entry.get("label"))
            if not name:
                continue
            key = name.lower()
            if key in seen_service_ids:
                continue
            if not _is_safe_url(_clean_text(entry.get("url"))):
                continue
            seen_service_ids.add(key)
            add_candidate(entry.get("logo"))

    return urls


def _prune_stale_cached_logos(cache_dir: Path, active_keys: set[str]) -> None:
    if not cache_dir.is_dir():
        return
    try:
        entries = list(cache_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        name = entry.name
        if name.startswith(".tmp-"):
            continue
        if name.startswith(".") and name.endswith(".json") and len(name) == 22:
            key = name[1:17]
            if key not in active_keys:
                meta = _read_logo_cache_meta(cache_dir, key)
                if meta is not None:
                    (cache_dir / meta["filename"]).unlink(missing_ok=True)
                entry.unlink(missing_ok=True)
        elif _CACHED_LOGO_FILENAME.fullmatch(name):
            key = name[:16]
            if key not in active_keys:
                entry.unlink(missing_ok=True)


def _fetch_and_cache_remote_logo(
    url: str,
    site_dir: Path,
    timeout: float = REMOTE_LOGO_TIMEOUT_SECONDS,
    opener: urllib.request.OpenerDirector | None = None,
) -> bool:
    """Fetch or revalidate one remote logo into {site_dir}/_cache/logos/.

    Returns True when the local URL path mapping changed (first cache or
    changed file extension) so callers know to rewrite portal.json.
    """
    cache_dir = _logo_cache_dir(site_dir)
    key = _remote_logo_key(url)
    meta = _read_logo_cache_meta(cache_dir, key)
    existing_filename: str | None = None
    existing_path: Path | None = None
    if meta is not None and meta.get("url") == url:
        candidate = cache_dir / meta["filename"]
        if candidate.is_file() and not candidate.is_symlink():
            existing_filename = meta["filename"]
            existing_path = candidate

    headers = {
        "User-Agent": f"autowiki/{__version__}",
        "Accept": "image/*,*/*;q=0.8",
    }
    if existing_path is not None and meta is not None:
        if meta.get("etag"):
            headers["If-None-Match"] = str(meta["etag"])
        if meta.get("last_modified"):
            headers["If-Modified-Since"] = str(meta["last_modified"])

    request = urllib.request.Request(url, headers=headers, method="GET")
    active_opener = opener or urllib.request.build_opener(_SafeLogoRedirectHandler())
    safe_url = _redact_url_for_log(url)

    try:
        with active_opener.open(request, timeout=timeout) as response:
            content_length = response.headers.get("Content-Length")
            if content_length:
                try:
                    if int(content_length) > MAX_REMOTE_LOGO_BYTES:
                        logger.warning(
                            "Skipping remote logo %s (exceeds %d bytes)",
                            safe_url,
                            MAX_REMOTE_LOGO_BYTES,
                        )
                        return False
                except ValueError:
                    pass

            data = response.read(MAX_REMOTE_LOGO_BYTES + 1)
            if len(data) > MAX_REMOTE_LOGO_BYTES:
                logger.warning(
                    "Skipping remote logo %s (exceeds %d bytes)",
                    safe_url,
                    MAX_REMOTE_LOGO_BYTES,
                )
                return False

            content_type = response.headers.get("Content-Type", "")
            etag = response.headers.get("ETag", "") or ""
            last_modified = response.headers.get("Last-Modified", "") or ""
    except urllib.error.HTTPError as exc:
        try:
            if exc.code == 304 and existing_path is not None and meta is not None:
                updated_meta = dict(meta)
                if exc.headers is not None:
                    refreshed_etag = exc.headers.get("ETag")
                    refreshed_lm = exc.headers.get("Last-Modified")
                    if refreshed_etag:
                        updated_meta["etag"] = refreshed_etag
                    if refreshed_lm:
                        updated_meta["last_modified"] = refreshed_lm
                updated_meta["fetched_at"] = int(time.time())
                try:
                    _write_logo_cache_meta(cache_dir, key, updated_meta)
                except OSError:
                    pass
                return False
            logger.warning(
                "Could not fetch remote logo %s (HTTP %s); %s",
                safe_url,
                exc.code,
                "keeping cached copy" if existing_path is not None else "using remote URL",
            )
            return False
        finally:
            exc.close()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning(
            "Could not fetch remote logo %s (%s); %s",
            safe_url,
            exc,
            "keeping cached copy" if existing_path is not None else "using remote URL",
        )
        return False

    ext = _detect_logo_extension(content_type, data)
    if ext is None:
        logger.warning(
            "Skipping remote logo %s (unsupported content type %r); %s",
            safe_url,
            content_type,
            "keeping cached copy" if existing_path is not None else "using remote URL",
        )
        return False

    new_filename = f"{key}{ext}"
    digest = hashlib.sha256(data).hexdigest()
    now_ts = int(time.time())
    new_meta = {
        "url": url,
        "filename": new_filename,
        "etag": etag,
        "last_modified": last_modified,
        "content_type": content_type.split(";", 1)[0].strip().lower(),
        "sha256": digest,
        "fetched_at": now_ts,
    }

    cache_dir = _ensure_logo_cache_dir(site_dir)
    if (
        existing_filename == new_filename
        and existing_path is not None
        and meta is not None
        and meta.get("sha256") == digest
    ):
        # Content is identical even without a 304; preserve mtime so Nginx ETag stays stable.
        _write_logo_cache_meta(cache_dir, key, new_meta)
        return False

    target_path = cache_dir / new_filename
    fd, tmp_name = tempfile.mkstemp(prefix=f".tmp-{key}-", dir=str(cache_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        try:
            tmp_path.chmod(0o644)
        except OSError:
            pass
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    if existing_path is not None and existing_filename != new_filename:
        existing_path.unlink(missing_ok=True)

    _write_logo_cache_meta(cache_dir, key, new_meta)
    action = "Cached" if existing_path is None else "Updated cached"
    logger.info("%s remote logo %s -> %s/%s", action, safe_url, LOGO_CACHE_URL_PREFIX, new_filename)
    return existing_filename != new_filename


def sync_remote_logos(
    settings: dict,
    site_dir: Path,
    timeout: float = REMOTE_LOGO_TIMEOUT_SECONDS,
    opener: urllib.request.OpenerDirector | None = None,
) -> bool:
    """Download or conditionally revalidate all configured remote logos."""
    if not _is_remote_logo_caching_enabled(settings):
        return False

    urls = _collect_remote_logo_urls(settings)
    active_keys = {_remote_logo_key(url) for url in urls}
    _prune_stale_cached_logos(_logo_cache_dir(site_dir), active_keys)

    mapping_changed = False
    for url in urls:
        if is_stop_requested():
            break
        try:
            if _fetch_and_cache_remote_logo(url, site_dir, timeout=timeout, opener=opener):
                mapping_changed = True
        except Exception:
            logger.exception("Unexpected error caching remote logo %s", _redact_url_for_log(url))
    return mapping_changed


def start_remote_logo_sync(settings: dict, site_dir: Path) -> threading.Thread | None:
    """Launch a single-flight background refresh for remote logos."""
    global _logo_sync_thread, _logo_sync_pending
    if not _is_remote_logo_caching_enabled(settings):
        return None
    with _logo_sync_lock:
        _logo_sync_pending = (_config_generation, settings, site_dir)
        if _logo_sync_thread is not None and _logo_sync_thread.is_alive():
            return _logo_sync_thread

        def _worker() -> None:
            global _logo_sync_pending
            while not is_stop_requested():
                with _logo_sync_lock:
                    job = _logo_sync_pending
                    _logo_sync_pending = None
                if job is None:
                    return
                generation, current_settings, current_site_dir = job
                try:
                    changed = sync_remote_logos(current_settings, current_site_dir)
                    if changed and not is_stop_requested():
                        with _logo_sync_lock:
                            still_current = generation == _config_generation
                        if still_current:
                            write_portal_config(current_settings, current_site_dir)
                except Exception:
                    logger.exception("Remote logo sync failed")

        thread = threading.Thread(target=_worker, name="remote-logo-sync", daemon=True)
        _logo_sync_thread = thread
        thread.start()
        return thread


def _resolve_logo_url(
    value: object,
    site_dir: Path | None,
    context: str,
    *,
    cache_remote_logos: bool = True,
) -> str:
    """Resolve a logo URL, web path relative to site_dir, or absolute local image path.

    - External http(s) URLs resolve to their locally cached path under
      /_cache/logos/ when already cached on disk (and caching is enabled),
      falling back to the external URL otherwise.
    - Absolute local filesystem paths outside site_dir (pointing to an existing
      file with an allowed image extension) are copied into {site_dir}/assets/
      and rewritten to /assets/<hash>-<filename>.
    - Web paths starting with / (not //) are kept as paths relative to site_dir.
    """
    raw = _clean_text(value)
    if not raw:
        return ""

    lower = raw.lower()
    if lower.startswith("http://") or lower.startswith("https://"):
        parsed = urlsplit(raw)
        if parsed.netloc:
            if site_dir is not None and cache_remote_logos:
                cached = _lookup_cached_remote_logo(raw, site_dir)
                if cached is not None:
                    return cached
            return raw
        logger.warning("Ignoring invalid logo url for %s: %r", context, raw)
        return ""

    if raw.startswith("//"):
        logger.warning("Ignoring unsafe logo url for %s: %r", context, raw)
        return ""

    if ":" in raw.split("/", 1)[0]:
        # Reject unknown schemes like javascript:, data:, file:, etc.
        logger.warning("Ignoring unsafe logo url for %s: %r", context, raw)
        return ""

    # Absolute local filesystem path check (only when site_dir is provided)
    if raw.startswith("/") and site_dir is not None:
        candidate = Path(raw)
        try:
            if candidate.is_file():
                resolved = candidate.resolve()
                site_resolved = site_dir.resolve()
                if resolved.is_relative_to(site_resolved):
                    rel = resolved.relative_to(site_resolved).as_posix()
                    return f"/{rel}"
                if resolved.suffix.lower() not in ASSET_ALLOWED_SUFFIXES:
                    logger.warning(
                        "Ignoring unsupported local logo file for %s: %r",
                        context,
                        raw,
                    )
                    return ""
                assets_dir = site_dir / "assets"
                assets_dir.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:10]
                safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", resolved.name)
                target_name = f"{digest}-{safe_name}"
                target_path = assets_dir / target_name
                shutil.copy2(resolved, target_path)
                try:
                    target_path.chmod(0o644)
                except OSError:
                    pass
                return f"/assets/{target_name}"
        except OSError:
            logger.warning("Could not copy local logo for %s from %r", context, raw)
            return ""

    if raw.startswith("/"):
        return raw

    # Reject path traversal and dotfiles in relative paths; normalize to site_dir-relative URL path
    normalized = raw
    while normalized.startswith("./"):
        normalized = normalized[2:]
    parts = normalized.split("/")
    if not normalized or any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        logger.warning("Ignoring unsafe relative logo path for %s: %r", context, raw)
        return ""
    return f"/{normalized}"


def build_portal_config(settings: dict, site_dir: Path | None = None) -> dict[str, object]:
    """Return normalized portal branding settings for the landing page."""
    raw = settings.get("portal")
    portal_settings = raw if isinstance(raw, dict) else {}

    prefix = _clean_text(portal_settings.get("prefix"))
    suffix = _clean_text(portal_settings.get("suffix"))
    explicit_name = _clean_text(portal_settings.get("name"))

    if explicit_name:
        name = explicit_name
        if not prefix and not suffix:
            prefix = explicit_name
            suffix = ""
    elif prefix or suffix:
        name = f"{prefix} {suffix}".strip() if (prefix and suffix) else (prefix or suffix)
    else:
        name = str(DEFAULT_PORTAL_CONFIG["name"])
        prefix = str(DEFAULT_PORTAL_CONFIG["prefix"])
        suffix = str(DEFAULT_PORTAL_CONFIG["suffix"])

    raw_mark = _clean_text(portal_settings.get("logo_mark"))
    if raw_mark:
        logo_mark = raw_mark[:2]
    else:
        source = prefix or name
        logo_mark = source[:1] if source else "a"

    raw_logo_url = _clean_text(portal_settings.get("logo_url"))
    logo_url = _resolve_logo_url(
        raw_logo_url,
        site_dir,
        "portal.logo_url",
        cache_remote_logos=_is_remote_logo_caching_enabled(settings),
    )

    theme_color = _clean_color(
        portal_settings.get("theme_color"),
        str(DEFAULT_PORTAL_CONFIG["theme_color"]),
    )
    background_color = _clean_color(
        portal_settings.get("background_color"),
        str(DEFAULT_PORTAL_CONFIG["background_color"]),
    )
    dark_background_color = _clean_color(
        portal_settings.get("dark_background_color"),
        str(DEFAULT_PORTAL_CONFIG["dark_background_color"]),
    )
    ink_color = _clean_color(
        portal_settings.get("ink_color"),
        str(DEFAULT_PORTAL_CONFIG["ink_color"]),
    )
    card_color = _clean_color(
        portal_settings.get("card_color"),
        str(DEFAULT_PORTAL_CONFIG["card_color"]),
    )
    raw_default_theme = _clean_text(portal_settings.get("default_theme")).lower()
    if raw_default_theme in VALID_DEFAULT_THEMES:
        default_theme = raw_default_theme
    else:
        if raw_default_theme:
            logger.warning(
                "Ignoring invalid portal.default_theme %r; using 'light'",
                raw_default_theme,
            )
        default_theme = str(DEFAULT_PORTAL_CONFIG["default_theme"])

    tagline = _clean_text(
        portal_settings.get("tagline"),
        str(DEFAULT_PORTAL_CONFIG["tagline"]),
    )
    tagline_accent = _clean_text(
        portal_settings.get("tagline_accent"),
        str(DEFAULT_PORTAL_CONFIG["tagline_accent"])
        if "tagline" not in portal_settings
        else "",
    )
    description = _clean_text(
        portal_settings.get("description"),
        str(DEFAULT_PORTAL_CONFIG["description"]),
    )
    top_note = _clean_text(
        portal_settings.get("top_note"),
        str(DEFAULT_PORTAL_CONFIG["top_note"]),
    )
    footer_text = _clean_text(
        portal_settings.get("footer_text"),
        str(DEFAULT_PORTAL_CONFIG["footer_text"]),
    )
    footer_meta = _clean_text(portal_settings.get("footer_meta")) or name.upper()
    docs_title = _clean_text(
        portal_settings.get("docs_title"),
        str(DEFAULT_PORTAL_CONFIG["docs_title"]),
    )
    services_title = _clean_text(
        portal_settings.get("services_title"),
        str(DEFAULT_PORTAL_CONFIG["services_title"]),
    )
    open_new_tab_raw = portal_settings.get("open_services_in_new_tab")
    open_services_in_new_tab = (
        open_new_tab_raw
        if isinstance(open_new_tab_raw, bool)
        else bool(DEFAULT_PORTAL_CONFIG["open_services_in_new_tab"])
    )

    return {
        "name": name,
        "prefix": prefix,
        "suffix": suffix,
        "logo_url": logo_url,
        "logo_mark": logo_mark,
        "theme_color": theme_color,
        "background_color": background_color,
        "dark_background_color": dark_background_color,
        "ink_color": ink_color,
        "card_color": card_color,
        "default_theme": default_theme,
        "tagline": tagline,
        "tagline_accent": tagline_accent,
        "description": description,
        "top_note": top_note,
        "footer_text": footer_text,
        "footer_meta": footer_meta,
        "docs_title": docs_title,
        "services_title": services_title,
        "open_services_in_new_tab": open_services_in_new_tab,
    }


def _resolve_service_url(value: object, base_url: str = "") -> str:
    """Validate a service URL and resolve leading-/ paths against site_url."""
    raw = _clean_text(value)
    if not _is_safe_url(raw):
        return ""
    if raw.startswith("/") and base_url:
        return f"{base_url.rstrip('/')}{raw}"
    return raw


def build_services_catalog(
    services: object,
    site_dir: Path | None = None,
    base_url: str = "",
    *,
    cache_remote_logos: bool = True,
) -> list[dict[str, str]]:
    """Validate and normalize service showcase entries from config."""
    if not isinstance(services, list):
        if services is not None:
            logger.warning("Ignoring invalid services config: expected a list")
        return []

    catalog: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for index, entry in enumerate(services):
        if not isinstance(entry, dict):
            logger.warning("Skipping service entry #%d: expected a mapping", index + 1)
            continue

        raw_name = _clean_text(entry.get("name"))
        raw_label = _clean_text(entry.get("label"))
        name = raw_name or raw_label
        if not name:
            logger.warning("Skipping service entry #%d without a name or label", index + 1)
            continue

        key = name.lower()
        if key in seen_ids:
            logger.warning("Duplicate service '%s' found; first entry wins", name)
            continue

        raw_url = _clean_text(entry.get("url"))
        url = _resolve_service_url(raw_url, base_url=base_url)
        if not url:
            logger.warning("Skipping service '%s' with missing or unsafe url %r", name, raw_url)
            continue

        raw_logo = _clean_text(entry.get("logo"))
        logo = _resolve_logo_url(
            raw_logo,
            site_dir,
            f"service '{name}'",
            cache_remote_logos=cache_remote_logos,
        )

        label = raw_label or name
        description = _clean_text(entry.get("description"))
        category = _clean_text(entry.get("category"))

        item: dict[str, str] = {
            "name": name,
            "label": label,
            "url": url,
            "logo": logo,
            "description": description,
        }
        if category:
            item["category"] = category
        seen_ids.add(key)
        catalog.append(item)

    return catalog


def install_portal_assets(settings: dict, site_dir: Path) -> int:
    """Copy allowed image assets from portal.assets_dir into {site_dir}/assets/."""
    raw = settings.get("portal")
    portal_settings = raw if isinstance(raw, dict) else {}
    raw_dir = _clean_text(portal_settings.get("assets_dir"))
    if not raw_dir:
        return 0

    src_dir = Path(raw_dir)
    if not src_dir.is_dir():
        logger.warning("Skipping portal.assets_dir (not a directory): %s", src_dir)
        return 0

    src_resolved = src_dir.resolve()
    dest_dir = site_dir / "assets"
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".tmp-assets-", dir=str(site_dir)))
    count = 0
    try:
        for current_root, dirnames, filenames in os.walk(src_resolved, followlinks=False):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for filename in filenames:
                if filename.startswith("."):
                    continue
                src_file = Path(current_root) / filename
                if src_file.suffix.lower() not in ASSET_ALLOWED_SUFFIXES:
                    continue
                if src_file.is_symlink():
                    try:
                        resolved = src_file.resolve()
                    except OSError:
                        continue
                    if not resolved.is_relative_to(src_resolved) or not resolved.is_file():
                        continue
                    copy_from = resolved
                elif src_file.is_file():
                    copy_from = src_file
                else:
                    continue
                rel = src_file.relative_to(src_resolved)
                target = tmp_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(copy_from, target)
                try:
                    target.chmod(0o644)
                except OSError:
                    pass
                count += 1

        try:
            tmp_dir.chmod(0o755)
        except OSError:
            pass
        if dest_dir.exists() or dest_dir.is_symlink():
            if dest_dir.is_symlink() or dest_dir.is_file():
                dest_dir.unlink()
            else:
                shutil.rmtree(dest_dir)
        os.replace(tmp_dir, dest_dir)
        logger.info("Installed %d portal asset(s) from %s", count, src_dir)
        return count
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        logger.exception("Failed to install portal assets from %s", src_dir)
        return 0


def write_portal_config(settings: dict, site_dir: Path) -> None:
    """Atomically write portal branding and services metadata to portal.json."""
    with _portal_config_lock:
        portal_path = site_dir / "portal.json"
        temp_path = portal_path.with_suffix(".json.tmp")
        base_url = _clean_text(settings.get("site_url")).rstrip("/")
        cache_remote_logos = _is_remote_logo_caching_enabled(settings)
        payload = {
            "portal": build_portal_config(settings, site_dir=site_dir),
            "services": build_services_catalog(
                settings.get("services"),
                site_dir=site_dir,
                base_url=base_url,
                cache_remote_logos=cache_remote_logos,
            ),
        }
        temp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(temp_path, portal_path)


def write_catalog(repositories: list[dict], site_dir: Path) -> None:
    """Atomically update the public JSON catalog for the landing page."""
    catalog_path = site_dir / "catalog.json"
    temp_path = catalog_path.with_suffix(".json.tmp")
    temp_path.write_text(
        json.dumps(build_catalog(repositories, site_dir), indent=2),
        encoding="utf-8",
    )
    os.replace(temp_path, catalog_path)


def _is_sys_info_enabled(settings: dict) -> bool:
    enabled = settings.get("sys_info_enabled")
    if isinstance(enabled, bool):
        return enabled
    return True


def _probe_command_version(command: list[str], pattern: str) -> str:
    """Run a version command and extract a version token, or 'unknown' on failure."""
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    output = f"{proc.stdout}\n{proc.stderr}"
    match = re.search(pattern, output)
    return match.group(1) if match else "unknown"


def _package_version(distribution: str) -> str:
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _detect_os_distro(os_release_path: Path = Path("/etc/os-release")) -> str:
    """Return a concise OS distribution label without exposing host identifiers."""
    try:
        if os_release_path.is_file():
            fields: dict[str, str] = {}
            for line in os_release_path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                key, value = stripped.split("=", 1)
                fields[key.strip()] = value.strip().strip('"').strip("'")
            if fields.get("PRETTY_NAME"):
                return fields["PRETTY_NAME"]
            if fields.get("NAME"):
                version = fields.get("VERSION_ID", "")
                return f"{fields['NAME']} {version}".strip()
    except OSError:
        pass
    if platform.system() == "Darwin":
        mac_ver = platform.mac_ver()[0]
        if mac_ver:
            return f"macOS {mac_ver}"
    return platform.system() or "unknown"


def _resolve_commit() -> str:
    commit = __commit__.strip()
    if commit and commit.lower() != "unknown":
        return commit
    repo_root = Path(__file__).resolve().parent.parent
    if (repo_root / ".git").exists():
        detected = _probe_command_version(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            r"([0-9a-fA-F]{7,40})",
        )
        if detected != "unknown":
            return detected
    return "unknown"


def _format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def build_system_info(
    *,
    started_at: datetime | None = None,
    started_monotonic: float | None = None,
    now_monotonic: float | None = None,
    base_info: dict[str, object] | None = None,
) -> dict[str, object]:
    """Collect build, uptime, runtime, package, and kernel metadata for /_sys/info."""
    start_dt = started_at or datetime.now(timezone.utc)
    if started_monotonic is not None:
        current = time.monotonic() if now_monotonic is None else now_monotonic
        uptime_seconds = max(0, int(current - started_monotonic))
    else:
        uptime_seconds = 0

    process_info = {
        "started_at": start_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "uptime_seconds": uptime_seconds,
        "uptime": _format_uptime(uptime_seconds),
    }

    if base_info is not None:
        return {**base_info, "process": process_info}

    build_time = __build_time__.strip() or "unknown"
    return {
        "autowiki": {
            "version": __version__,
            "commit": _resolve_commit(),
            "build_time": build_time,
        },
        "process": process_info,
        "runtime": {
            "nginx": _probe_command_version(["nginx", "-v"], r"nginx/([^\s]+)"),
            "python": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "git": _probe_command_version(["git", "--version"], r"git version\s+([^\s]+)"),
        },
        "packages": {
            "mkdocs": _package_version("mkdocs"),
            "pyyaml": _package_version("PyYAML"),
        },
        "system": {
            "os": platform.system() or "unknown",
            "distro": _detect_os_distro(),
            "kernel": platform.release() or "unknown",
            "arch": platform.machine() or "unknown",
        },
    }


def write_system_info(
    settings: dict,
    site_dir: Path,
    *,
    started_at: datetime | None = None,
    started_monotonic: float | None = None,
    now_monotonic: float | None = None,
    base_info: dict[str, object] | None = None,
) -> dict[str, object] | None:
    """Write {site_dir}/_sys/info when enabled, or remove any stale file when disabled."""
    info_path = site_dir / SYS_INFO_REL_PATH
    if not _is_sys_info_enabled(settings):
        info_path.unlink(missing_ok=True)
        return None

    sys_dir = info_path.parent
    sys_dir.mkdir(parents=True, exist_ok=True)
    try:
        sys_dir.chmod(0o755)
    except OSError:
        pass

    info = build_system_info(
        started_at=started_at,
        started_monotonic=started_monotonic,
        now_monotonic=now_monotonic,
        base_info=base_info,
    )
    payload = json.dumps(info, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-info-", dir=str(sys_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        try:
            tmp_path.chmod(0o644)
        except OSError:
            pass
        os.replace(tmp_path, info_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return info


def run_poll_cycle(
    repositories: list[dict],
    repo_dir: Path,
    site_dir: Path,
    base_url: str,
    max_workers: int,
    build_timeout: float,
    lock_dir: Path,
    running: dict[str, tuple[subprocess.Popen, Path, float, list[TextIO], str]],
    source_locks: dict[str, str],
    start_new_builds: bool,
) -> None:
    """Poll repos without waiting for active workers; locks span poll cycles."""
    def reap_finished() -> None:
        for name, (proc, result_path, _started, locks, identity) in list(running.items()):
            code = proc.poll()
            if code is None:
                continue
            try:
                if code == 0 and result_path.exists():
                    result = json.loads(result_path.read_text(encoding="utf-8"))
                    revision = result["revision"]
                    if revision:
                        last_built[name] = revision
                        if result["built"]:
                            logger.info("Successfully built %s at revision %s", name, revision)
                elif code != 0:
                    logger.error("Worker for %s exited with status %d", name, code)
            except OSError:
                logger.exception("Could not read build result for %s", name)
            except (json.JSONDecodeError, KeyError, TypeError):
                logger.exception("Invalid build result from worker for %s", name)
            finally:
                result_path.unlink(missing_ok=True)
                running.pop(name)
                source_locks.pop(identity, None)
                release_repository_locks(locks)
                write_catalog(repositories, site_dir)

    reap_finished()

    now = time.monotonic()
    for name, (proc, result_path, started, _locks, _identity) in list(running.items()):
        if now - started >= build_timeout:
            logger.error("Build for %s exceeded %.0f seconds; terminating", name, build_timeout)
            terminate_process_group(proc)
            result_path.unlink(missing_ok=True)
    reap_finished()

    if stop_event.is_set() or not (start_new_builds or _sweep_pending):
        return

    if start_new_builds and not _sweep_pending:
        _sweep_pending[:] = [repo["name"] for repo in repositories]

    by_name = {repo["name"]: repo for repo in repositories}
    available = max_workers - len(running)
    while _sweep_pending and available > 0 and not stop_event.is_set():
        name = _sweep_pending.pop(0)
        repo = by_name.get(name)
        if repo is None:
            continue
        identity = canonical_repository_identity(repo["git"])
        if name in running or identity in source_locks:
            continue

        locks = acquire_repository_locks(repo, lock_dir, repo_dir)
        if locks is None:
            logger.info(
                "Skipping %s: matching repository or checkout is already active",
                name,
            )
            continue
        try:
            proc, result_path = launch_worker(
                repo,
                repo_dir,
                site_dir,
                base_url,
                last_built.get(name),
                lock_dir,
                locks,
            )
        except Exception:
            release_repository_locks(locks)
            logger.exception("Could not start worker for %s", name)
            continue
        # If SIGTERM arrives as the process starts, this is registered now and
        # stopped at the next manager iteration before the cycle returns.
        source_locks[identity] = name
        running[name] = (proc, result_path, time.monotonic(), locks, identity)
        available -= 1
        logger.info("Started repository check for %s (pid=%s)", name, proc.pid)


def stop_nginx_and_workers(
    workers: dict[str, tuple[subprocess.Popen, Path, float, list[TextIO], str]],
    source_locks: dict[str, str],
    nginx_proc: subprocess.Popen | None,
) -> None:
    """Stop all builds concurrently before gracefully stopping nginx."""
    items = list(workers.items())
    for _name, (proc, _result_path, _started, _locks, _identity) in items:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    if nginx_proc is not None and nginx_proc.poll() is None:
        nginx_proc.send_signal(signal.SIGQUIT)

    for name, (proc, result_path, _started, locks, identity) in items:
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            logger.warning("Worker %s did not stop gracefully; terminating", name)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            if proc.poll() is None:
                proc.kill()
        proc.wait()
        result_path.unlink(missing_ok=True)
        release_repository_locks(locks)
        source_locks.pop(identity, None)
        workers.pop(name, None)

    stop_nginx(nginx_proc)


def _config_fingerprint(config_path: Path) -> tuple[int, int, int, str] | None:
    """Return stat + resolved path tuple to detect file edits and ConfigMap symlink swaps."""
    try:
        resolved = config_path.resolve()
        st = resolved.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino, str(resolved))


def load_runtime_config(config_path: Path) -> tuple[dict[str, object], str]:
    """Read, parse, and validate wiki.yaml into normalized runtime config and sha256."""
    raw = config_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    settings = yaml.safe_load(raw.decode("utf-8"))
    if not isinstance(settings, dict):
        raise ValueError("Configuration root must be a YAML mapping")

    raw_repo_dir = settings.get("repo_dir")
    raw_site_dir = settings.get("site_dir")
    raw_site_url = settings.get("site_url")
    if not isinstance(raw_repo_dir, str) or not raw_repo_dir.strip():
        raise ValueError("repo_dir must be a non-empty path string")
    if not isinstance(raw_site_dir, str) or not raw_site_dir.strip():
        raise ValueError("site_dir must be a non-empty path string")
    if not isinstance(raw_site_url, str) or not raw_site_url.strip():
        raise ValueError("site_url must be a non-empty string")

    repo_dir = Path(raw_repo_dir)
    site_dir = Path(raw_site_dir)
    base_url = raw_site_url.strip().rstrip("/")

    poll_interval = settings.get("poll_interval_seconds", DEFAULT_POLL_INTERVAL_SECONDS)
    build_timeout = settings.get("build_timeout_seconds", DEFAULT_BUILD_TIMEOUT_SECONDS)
    max_concurrent_builds = settings.get(
        "max_concurrent_builds", DEFAULT_MAX_CONCURRENT_BUILDS
    )
    if (
        isinstance(poll_interval, bool)
        or not isinstance(poll_interval, (int, float))
        or poll_interval <= 0
    ):
        raise ValueError("poll_interval_seconds must be greater than zero")
    if (
        isinstance(build_timeout, bool)
        or not isinstance(build_timeout, (int, float))
        or build_timeout <= 0
    ):
        raise ValueError("build_timeout_seconds must be greater than zero")
    if (
        isinstance(max_concurrent_builds, bool)
        or not isinstance(max_concurrent_builds, int)
        or max_concurrent_builds <= 0
    ):
        raise ValueError("max_concurrent_builds must be greater than zero")

    raw_lock_dir = settings.get("lock_dir")
    if raw_lock_dir is None:
        lock_dir = repo_dir / ".autowiki-locks"
    elif isinstance(raw_lock_dir, str) and raw_lock_dir.strip():
        lock_dir = Path(raw_lock_dir)
    else:
        raise ValueError("lock_dir must be a non-empty path string")

    raw_repos = settings.get("repositories", [])
    if raw_repos is None:
        raw_repos = []
    if not isinstance(raw_repos, list):
        raise ValueError("repositories must be a list")

    repositories = deduplicate_repositories(raw_repos)
    repositories = deduplicate_repository_sources(repositories)
    assert_no_nested_repository_names([repo["name"] for repo in repositories])

    return (
        {
            "settings": settings,
            "repo_dir": repo_dir,
            "site_dir": site_dir,
            "base_url": base_url,
            "poll_interval": poll_interval,
            "build_timeout": build_timeout,
            "max_concurrent_builds": max_concurrent_builds,
            "lock_dir": lock_dir,
            "repositories": repositories,
            "total_repositories": len(raw_repos),
        },
        digest,
    )


def _repo_build_signature(repo: dict) -> tuple[str, str, str, str]:
    return (
        str(repo.get("git", "")),
        str(repo.get("revision", "")),
        str(repo.get("docs", "")),
        resolve_build_mode(repo),
    )


def apply_reloaded_config(
    current: dict[str, object],
    updated: dict[str, object],
    *,
    started_at: datetime,
    started_monotonic: float,
    sys_info_base: dict[str, object] | None,
) -> tuple[dict[str, object], dict[str, object] | None, bool]:
    """Apply a validated config reload without restarting nginx or losing state."""
    global _config_generation

    effective = dict(updated)
    site_dir: Path = current["site_dir"]  # type: ignore[assignment]
    repo_dir: Path = current["repo_dir"]  # type: ignore[assignment]
    if effective["site_dir"] != site_dir:
        logger.warning(
            "Ignoring site_dir change (%s -> %s) during config reload; restart required",
            site_dir,
            effective["site_dir"],
        )
        effective["site_dir"] = site_dir
    if effective["repo_dir"] != repo_dir:
        logger.warning(
            "Ignoring repo_dir change (%s -> %s) during config reload; restart required",
            repo_dir,
            effective["repo_dir"],
        )
        effective["repo_dir"] = repo_dir
        updated_settings: dict = effective["settings"]  # type: ignore[assignment]
        if updated_settings.get("lock_dir") is None:
            effective["lock_dir"] = repo_dir / ".autowiki-locks"

    old_repos: list[dict] = current["repositories"]  # type: ignore[assignment]
    new_repos: list[dict] = effective["repositories"]  # type: ignore[assignment]
    old_by_name = {repo["name"]: repo for repo in old_repos}
    new_by_name = {repo["name"]: repo for repo in new_repos}

    trigger_build = False
    priority_repos: list[str] = []
    if effective["base_url"] != current["base_url"]:
        last_built.clear()
        trigger_build = bool(new_repos)
        priority_repos = [repo["name"] for repo in new_repos]
    else:
        for removed_name in set(old_by_name) - set(new_by_name):
            last_built.pop(removed_name, None)
        _sweep_pending[:] = [name for name in _sweep_pending if name in new_by_name]
        for name, repo in new_by_name.items():
            old_repo = old_by_name.get(name)
            if old_repo is None:
                trigger_build = True
                priority_repos.append(name)
            elif _repo_build_signature(old_repo) != _repo_build_signature(repo):
                last_built.pop(name, None)
                trigger_build = True
                priority_repos.append(name)

    if priority_repos:
        existing = set(_sweep_pending)
        _sweep_pending[:] = [
            name for name in priority_repos if name not in existing
        ] + _sweep_pending

    with _logo_sync_lock:
        _config_generation += 1

    new_settings: dict = effective["settings"]  # type: ignore[assignment]
    install_portal_assets(new_settings, site_dir)
    write_portal_config(new_settings, site_dir)
    write_catalog(new_repos, site_dir)
    new_sys_info_base = write_system_info(
        new_settings,
        site_dir,
        started_at=started_at,
        started_monotonic=started_monotonic,
        base_info=sys_info_base,
    )
    start_remote_logo_sync(new_settings, site_dir)
    return effective, new_sys_info_base, trigger_build


def maybe_reload_config(
    config_path: Path,
    current: dict[str, object],
    last_fingerprint: tuple[int, int, int, str] | None,
    last_digest: str,
    *,
    started_at: datetime,
    started_monotonic: float,
    sys_info_base: dict[str, object] | None,
) -> tuple[
    dict[str, object],
    tuple[int, int, int, str] | None,
    str,
    dict[str, object] | None,
    bool,
]:
    """Check config_path for changes and hot-reload if valid; keep old config on error."""
    fingerprint = _config_fingerprint(config_path)
    if fingerprint is None or fingerprint == last_fingerprint:
        return current, last_fingerprint, last_digest, sys_info_base, False

    try:
        updated, digest = load_runtime_config(config_path)
    except Exception as exc:
        logger.error("Ignoring invalid configuration reload from %s: %s", config_path, exc)
        return current, fingerprint, last_digest, sys_info_base, False

    if digest == last_digest:
        return current, fingerprint, last_digest, sys_info_base, False

    effective, new_sys_info_base, trigger_build = apply_reloaded_config(
        current,
        updated,
        started_at=started_at,
        started_monotonic=started_monotonic,
        sys_info_base=sys_info_base,
    )
    logger.info(
        "Reloaded configuration from %s (%d unique repositories from %d total)",
        config_path,
        len(effective["repositories"]),  # type: ignore[arg-type]
        effective["total_repositories"],
    )
    return effective, fingerprint, digest, new_sys_info_base, trigger_build


def main() -> None:
    global last_built
    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)

    config_fingerprint = _config_fingerprint(CONFIG_PATH)
    runtime_config, config_digest = load_runtime_config(CONFIG_PATH)

    repo_dir: Path = runtime_config["repo_dir"]  # type: ignore[assignment]
    site_dir: Path = runtime_config["site_dir"]  # type: ignore[assignment]
    repo_dir.mkdir(parents=True, exist_ok=True)
    site_dir.mkdir(parents=True, exist_ok=True)
    install_landing_page(site_dir)

    settings: dict = runtime_config["settings"]  # type: ignore[assignment]
    repositories: list[dict] = runtime_config["repositories"]  # type: ignore[assignment]
    logger.info(
        "Loaded %d unique repositories (from %d total)",
        len(repositories),
        runtime_config["total_repositories"],
    )
    started_at = datetime.now(timezone.utc)
    started_monotonic = time.monotonic()

    install_portal_assets(settings, site_dir)
    write_portal_config(settings, site_dir)
    write_catalog(repositories, site_dir)
    sys_info_base = write_system_info(
        settings,
        site_dir,
        started_at=started_at,
        started_monotonic=started_monotonic,
    )

    nginx_proc = start_nginx()
    logger.info(
        "Wiki runner started; polling every %s seconds",
        runtime_config["poll_interval"],
    )
    logger.info(
        "Build timeout: %s seconds, Max concurrent: %s",
        runtime_config["build_timeout"],
        runtime_config["max_concurrent_builds"],
    )

    running: dict[str, tuple[subprocess.Popen, Path, float, list[TextIO], str]] = {}
    source_locks: dict[str, str] = {}
    next_poll_at = 0.0
    next_sys_info_at = started_monotonic + SYS_INFO_REFRESH_INTERVAL_SECONDS
    next_config_check_at = started_monotonic + CONFIG_RELOAD_CHECK_INTERVAL_SECONDS
    try:
        while not is_stop_requested():
            now = time.monotonic()
            if now >= next_config_check_at:
                (
                    runtime_config,
                    config_fingerprint,
                    config_digest,
                    sys_info_base,
                    _reloaded,
                ) = maybe_reload_config(
                    CONFIG_PATH,
                    runtime_config,
                    config_fingerprint,
                    config_digest,
                    started_at=started_at,
                    started_monotonic=started_monotonic,
                    sys_info_base=sys_info_base,
                )
                next_poll_at = min(
                    next_poll_at, now + float(runtime_config["poll_interval"])
                )
                next_config_check_at = now + CONFIG_RELOAD_CHECK_INTERVAL_SECONDS

            settings = runtime_config["settings"]  # type: ignore[assignment]
            repositories = runtime_config["repositories"]  # type: ignore[assignment]
            base_url: str = runtime_config["base_url"]  # type: ignore[assignment]
            poll_interval: float = runtime_config["poll_interval"]  # type: ignore[assignment]
            build_timeout: float = runtime_config["build_timeout"]  # type: ignore[assignment]
            max_concurrent_builds: int = runtime_config["max_concurrent_builds"]  # type: ignore[assignment]
            lock_dir: Path = runtime_config["lock_dir"]  # type: ignore[assignment]

            if sys_info_base is not None and now >= next_sys_info_at:
                write_system_info(
                    settings,
                    site_dir,
                    started_at=started_at,
                    started_monotonic=started_monotonic,
                    now_monotonic=now,
                    base_info=sys_info_base,
                )
                next_sys_info_at = now + SYS_INFO_REFRESH_INTERVAL_SECONDS
            start_new_builds = now >= next_poll_at
            if start_new_builds:
                start_remote_logo_sync(settings, site_dir)
            run_poll_cycle(
                repositories=repositories,
                repo_dir=repo_dir,
                site_dir=site_dir,
                base_url=base_url,
                max_workers=max_concurrent_builds,
                build_timeout=build_timeout,
                lock_dir=lock_dir,
                running=running,
                source_locks=source_locks,
                start_new_builds=start_new_builds,
            )
            if start_new_builds:
                next_poll_at = now + poll_interval

            if nginx_proc.poll() is not None:
                raise RuntimeError(
                    f"Nginx exited unexpectedly (status {nginx_proc.returncode})"
                )

            if not is_stop_requested():
                until_poll = max(0, next_poll_at - time.monotonic())
                stop_event.wait(min(0.2, until_poll) if until_poll else 0)

    except InterruptedError:
        logger.info("Interrupted, shutting down...")
    finally:
        stop_nginx_and_workers(running, source_locks, nginx_proc)
        logger.info("Wiki runner stopped")


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] in ("--version", "-V"):
        print(__version__)
        raise SystemExit(0)
    if len(sys.argv) == 2 and sys.argv[1] == "--worker":
        try:
            worker_payload = json.load(sys.stdin)
        except Exception:
            logger.exception("Could not read repository worker payload")
            raise SystemExit(2)
        raise SystemExit(build_worker(worker_payload))
    main()

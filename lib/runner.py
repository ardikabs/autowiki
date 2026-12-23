import fcntl
import hashlib
import importlib
import json
import logging
import os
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
from urllib.parse import urlsplit

import yaml
from mkdocs.commands.build import build
from mkdocs.config import load_config

CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", "/etc/wiki.yaml"))
LANDING_PAGE_TEMPLATE = Path(__file__).resolve().parent.parent / "site" / "index.html"
NAV_SCRIPT_TEMPLATE = Path(__file__).resolve().parent.parent / "site" / "autowiki-nav.js"
NOT_FOUND_PAGE_TEMPLATE = Path(__file__).resolve().parent.parent / "site" / "404.html"
FAVICON_TEMPLATE = Path(__file__).resolve().parent.parent / "site" / "favicon.svg"
__version__ = os.environ.get("AUTOWIKI_VERSION", "dev")
DEFAULT_POLL_INTERVAL_SECONDS = 60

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


def _resolve_logo_url(value: object, site_dir: Path | None, context: str) -> str:
    """Resolve a logo URL, web path relative to site_dir, or absolute local image path.

    - External http(s) URLs are kept as-is.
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
    logo_url = _resolve_logo_url(raw_logo_url, site_dir, "portal.logo_url")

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
        logo = _resolve_logo_url(raw_logo, site_dir, f"service '{name}'")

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
    portal_path = site_dir / "portal.json"
    temp_path = portal_path.with_suffix(".json.tmp")
    base_url = _clean_text(settings.get("site_url")).rstrip("/")
    payload = {
        "portal": build_portal_config(settings, site_dir=site_dir),
        "services": build_services_catalog(
            settings.get("services"),
            site_dir=site_dir,
            base_url=base_url,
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


def main() -> None:
    global last_built
    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)

    with CONFIG_PATH.open(encoding="utf-8") as file:
        settings = yaml.safe_load(file)

    repo_dir = Path(settings["repo_dir"])
    site_dir = Path(settings["site_dir"])
    repo_dir.mkdir(parents=True, exist_ok=True)
    site_dir.mkdir(parents=True, exist_ok=True)
    install_landing_page(site_dir)

    base_url = settings["site_url"].rstrip("/")
    poll_interval = settings.get(
        "poll_interval_seconds", DEFAULT_POLL_INTERVAL_SECONDS
    )
    build_timeout = settings.get(
        "build_timeout_seconds", DEFAULT_BUILD_TIMEOUT_SECONDS
    )
    max_concurrent_builds = settings.get(
        "max_concurrent_builds", DEFAULT_MAX_CONCURRENT_BUILDS
    )
    lock_dir = Path(settings.get("lock_dir", str(repo_dir / ".autowiki-locks")))

    # Deduplicate repositories - first occurrence wins
    repositories = deduplicate_repositories(settings.get("repositories", []))
    repositories = deduplicate_repository_sources(repositories)
    assert_no_nested_repository_names([repo["name"] for repo in repositories])
    if not isinstance(poll_interval, (int, float)) or poll_interval <= 0:
        raise ValueError("poll_interval_seconds must be greater than zero")
    if not isinstance(build_timeout, (int, float)) or build_timeout <= 0:
        raise ValueError("build_timeout_seconds must be greater than zero")
    if not isinstance(max_concurrent_builds, int) or max_concurrent_builds <= 0:
        raise ValueError("max_concurrent_builds must be greater than zero")
    logger.info(
        "Loaded %d unique repositories (from %d total)",
        len(repositories),
        len(settings.get("repositories", []))
    )
    install_portal_assets(settings, site_dir)
    write_portal_config(settings, site_dir)
    write_catalog(repositories, site_dir)

    nginx_proc = start_nginx()
    logger.info("Wiki runner started; polling every %s seconds", poll_interval)
    logger.info("Build timeout: %s seconds, Max concurrent: %s",
                build_timeout, max_concurrent_builds)

    running: dict[str, tuple[subprocess.Popen, Path, float, list[TextIO], str]] = {}
    source_locks: dict[str, str] = {}
    next_poll_at = 0.0
    try:
        while not is_stop_requested():
            now = time.monotonic()
            start_new_builds = now >= next_poll_at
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

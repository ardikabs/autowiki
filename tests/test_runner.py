import email.message
import io
import os
import json
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import lib.runner as runner
from lib.runner import (
    canonical_repository_identity,
    deduplicate_repositories,
    acquire_repository_locks,
    release_repository_locks,
    terminate_process_group,
    stop_nginx_and_workers,
    build_catalog,
    install_landing_page,
)


class RepositoryDeduplicationTests(unittest.TestCase):
    def test_duplicate_names_keep_the_first_config_entry(self):
        repositories = [
            {"name": "docs", "git": "https://example.com/first.git", "revision": "main"},
            {"name": "docs", "git": "https://example.com/second.git", "revision": "main"},
        ]

        self.assertEqual(deduplicate_repositories(repositories), repositories[:1])

    def test_nested_names_are_kept_and_malformed_paths_are_skipped(self):
        repositories = [
            {
                "name": "team/docs",
                "git": "https://example.com/team/docs.git",
                "revision": "main",
            },
            {"name": "team//docs", "git": "https://example.com/double-slash.git"},
            {"name": "team/../outside", "git": "https://example.com/traversal.git"},
        ]

        self.assertEqual(deduplicate_repositories(repositories), repositories[:1])

    def test_different_names_for_same_remote_keep_one_entry(self):
        repositories = [
            {"name": "docs", "git": "https://token@example.com/team/project.git", "revision": "main"},
            {"name": "project-docs", "git": "https://example.com/team/project", "revision": "main"},
        ]

        self.assertEqual(len(deduplicate_repositories(repositories)), 2)
        self.assertEqual(
            canonical_repository_identity(repositories[0]["git"]),
            canonical_repository_identity(repositories[1]["git"]),
        )

    def test_identity_preserves_case_sensitive_path(self):
        self.assertNotEqual(
            canonical_repository_identity("https://github.com/Team/Project.git"),
            canonical_repository_identity("https://github.com/team/project.git"),
        )

    def test_identity_normalizes_https_ssh_username_and_ports(self):
        remotes = [
            "https://token@github.com:443/team/project.git",
            "ssh://git@github.com:22/team/project",
            "git@github.com:team/project.git",
        ]
        identities = {canonical_repository_identity(remote) for remote in remotes}
        self.assertEqual(len(identities), 1)


class ProcessTerminationTests(unittest.TestCase):
    def test_termination_waits_until_worker_has_exited(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )

        terminate_process_group(process, grace_seconds=0.2)

        self.assertIsNotNone(process.poll())

    def test_termination_kills_child_processes_too(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            child_pid_path = Path(temp_dir) / "child.pid"
            child_pid_tmp = Path(temp_dir) / "child.pid.tmp"
            child_code = (
                "import os, time; "
                f"tmp = {str(child_pid_tmp)!r}; dst = {str(child_pid_path)!r}; "
                "f = open(tmp, 'w'); f.write(str(os.getpid())); f.close(); "
                "os.replace(tmp, dst); "
                "time.sleep(30)"
            )
            parent_code = (
                "import subprocess, sys, time; "
                f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
                "time.sleep(30)"
            )
            process = subprocess.Popen(
                [sys.executable, "-c", parent_code],
                start_new_session=True,
            )
            deadline = time.monotonic() + 5
            while not child_pid_path.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(child_pid_path.exists(), "child did not start")
            child_pid = int(child_pid_path.read_text().strip())

            terminate_process_group(process, grace_seconds=0.2)

            self.assertIsNotNone(process.poll())
            # Signal delivery and reparented-child reaping by PID 1 are async,
            # so poll briefly until the child disappears (or is zombie/dead).
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                proc_stat = Path(f"/proc/{child_pid}/stat")
                try:
                    if proc_stat.is_file():
                        state = (
                            proc_stat.read_text(encoding="utf-8")
                            .rsplit(")", 1)[1]
                            .split()[0]
                        )
                        if state in ("Z", "X"):
                            break
                except (OSError, IndexError):
                    pass
                time.sleep(0.01)
            else:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.fail("child process is still running")


class RepositoryLockTests(unittest.TestCase):
    def test_same_remote_cannot_be_locked_by_two_repository_names(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            first = {"name": "docs", "git": "git@github.com:team/project.git"}
            second = {"name": "project-docs", "git": "https://github.com/team/project"}

            first_locks = acquire_repository_locks(first, Path(temp_dir), Path("/repos"))
            second_locks = acquire_repository_locks(second, Path(temp_dir), Path("/repos"))

            self.assertIsNotNone(first_locks)
            self.assertIsNone(second_locks)
            release_repository_locks(first_locks)

            second_locks = acquire_repository_locks(second, Path(temp_dir), Path("/repos"))
            self.assertIsNotNone(second_locks)
            release_repository_locks(second_locks)

    def test_lock_remains_held_after_manager_hands_it_to_worker(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = {"name": "docs", "git": "https://github.com/team/project.git"}
            locks = acquire_repository_locks(repo, Path(temp_dir), Path("/repos"))
            self.assertIsNotNone(locks)
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(0.3)"],
                start_new_session=True,
                pass_fds=tuple(handle.fileno() for handle in locks),
            )
            for handle in locks:
                handle.close()

            self.assertIsNone(
                acquire_repository_locks(repo, Path(temp_dir), Path("/repos"))
            )
            process.wait(timeout=5)
            next_locks = acquire_repository_locks(
                repo, Path(temp_dir), Path("/repos")
            )
            self.assertIsNotNone(next_locks)
            release_repository_locks(next_locks)


class PollCycleTests(unittest.TestCase):
    def test_poll_interval_does_not_start_second_worker_for_active_repo(self):
        repo = {
            "name": "docs",
            "git": "https://github.com/team/project.git",
            "revision": "main",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            running = {}
            source_locks = {}
            runner.stop_event.clear()

            def fake_launch(*_args):
                result_path = root / f"result-{len(running)}"
                process = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    start_new_session=True,
                )
                return process, result_path

            with patch.object(runner, "launch_worker", side_effect=fake_launch) as launch:
                args = {
                    "repositories": [repo],
                    "repo_dir": root / "repos",
                    "site_dir": root / "sites",
                    "base_url": "https://docs.example.test",
                    "max_workers": 2,
                    "build_timeout": 30,
                    "lock_dir": root / "locks",
                    "running": running,
                    "source_locks": source_locks,
                    "start_new_builds": True,
                }
                runner.run_poll_cycle(**args)
                runner.run_poll_cycle(**args)

                self.assertEqual(launch.call_count, 1)

                stop_nginx_and_workers(running, source_locks, None)

    def test_all_repos_share_slots_fairly_across_ticks(self):
        repositories = [
            {
                "name": f"repo{i}",
                "git": f"https://example.test/org/repo{i}.git",
                "revision": "main",
            }
            for i in range(5)
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            site_dir = root / "sites"
            for repo in repositories:
                published = site_dir / repo["name"]
                published.mkdir(parents=True)
                (published / "index.html").write_text("published")

            running = {}
            source_locks = {}
            runner.stop_event.clear()
            runner._sweep_pending.clear()

            launched = []

            def fake_launch(repo, *_args, **_kwargs):
                launched.append(repo["name"])
                result_path = root / f"result-launched-{repo['name']}-{len(launched)}"
                process = subprocess.Popen(
                    [sys.executable, "-c", "pass"],
                    start_new_session=True,
                )
                process.wait(timeout=5)
                return process, result_path

            try:
                with patch.object(runner, "launch_worker", side_effect=fake_launch):
                    for _ in range(3):
                        runner.run_poll_cycle(
                            repositories=repositories,
                            repo_dir=root / "repos",
                            site_dir=site_dir,
                            base_url="https://docs.example.test",
                            max_workers=4,
                            build_timeout=30,
                            lock_dir=root / "locks",
                            running=running,
                            source_locks=source_locks,
                            start_new_builds=True,
                        )

                    self.assertEqual(
                        sorted(set(launched)),
                        [f"repo{i}" for i in range(5)],
                    )
            finally:
                stop_nginx_and_workers(running, source_locks, None)
                runner._sweep_pending.clear()

    def test_sweep_builds_every_repo_in_batches_within_one_poll_interval(self):
        repositories = [
            {
                "name": f"repo{i}",
                "git": f"https://example.test/org/repo{i}.git",
                "revision": "main",
            }
            for i in range(10)
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            running = {}
            source_locks = {}
            runner.stop_event.clear()
            runner._sweep_pending.clear()
            launched = []
            peak = 0

            def fake_launch(repo, *_args, **_kwargs):
                launched.append(repo["name"])
                process = subprocess.Popen(
                    [sys.executable, "-c", "pass"], start_new_session=True
                )
                process.wait(timeout=5)
                return process, root / f"result-{repo['name']}"

            try:
                with (
                    patch.object(runner, "launch_worker", side_effect=fake_launch),
                    patch.object(runner, "write_catalog"),
                ):
                    for tick in range(4):
                        runner.run_poll_cycle(
                            repositories=repositories,
                            repo_dir=root / "repos",
                            site_dir=root / "sites",
                            base_url="https://docs.example.test",
                            max_workers=4,
                            build_timeout=30,
                            lock_dir=root / "locks",
                            running=running,
                            source_locks=source_locks,
                            # Only the first tick is a poll boundary.
                            start_new_builds=tick == 0,
                        )
                        peak = max(peak, len(running))

                self.assertEqual(launched, [f"repo{i}" for i in range(10)])
                self.assertLessEqual(peak, 4)
            finally:
                stop_nginx_and_workers(running, source_locks, None)
                runner._sweep_pending.clear()

    def test_reaped_worker_updates_last_built_and_logs_build_once(self):
        repo = {
            "name": "docs",
            "git": "https://github.com/team/project.git",
            "revision": "main",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            result_path = root / "result.json"
            result_path.write_text(
                json.dumps({"revision": "abc123", "built": True})
            )
            process = subprocess.Popen([sys.executable, "-c", "pass"])
            process.wait(timeout=5)
            running = {"docs": (process, result_path, time.monotonic(), [], "remote")}
            source_locks = {"remote": "docs"}
            logs = []
            runner.stop_event.clear()

            with (
                patch.object(runner, "logger") as logger,
                patch.object(runner, "write_catalog"),
            ):
                runner.run_poll_cycle(
                    repositories=[repo],
                    repo_dir=root / "repos",
                    site_dir=root / "sites",
                    base_url="https://docs.example.test",
                    max_workers=1,
                    build_timeout=30,
                    lock_dir=root / "locks",
                    running=running,
                    source_locks=source_locks,
                    start_new_builds=False,
                )
                logs = [call.args[0] for call in logger.info.call_args_list]

            self.assertEqual(runner.last_built["docs"], "abc123")
            self.assertEqual(
                sum("Successfully built" in message for message in logs),
                1,
            )


class CatalogTests(unittest.TestCase):
    def test_installs_landing_page_into_site_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            site_dir = Path(temp_dir)

            install_landing_page(site_dir)

            self.assertIn(
                "Your engineering wiki,",
                (site_dir / "index.html").read_text(),
            )
            self.assertTrue((site_dir / "autowiki-nav.js").is_file())
            self.assertIn("autowiki-nav-root", (site_dir / "autowiki-nav.js").read_text())

    def test_installs_not_found_page_into_site_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            site_dir = Path(temp_dir)

            install_landing_page(site_dir)

            not_found_page = site_dir / "404.html"
            self.assertTrue(not_found_page.is_file())
            self.assertIn("This page is not here.", not_found_page.read_text())

    def test_preserves_existing_not_found_page(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            site_dir = Path(temp_dir)
            not_found_page = site_dir / "404.html"
            not_found_page.write_text("<h1>Custom not found page</h1>")

            install_landing_page(site_dir)

            self.assertEqual(
                not_found_page.read_text(),
                "<h1>Custom not found page</h1>",
            )

    def test_does_not_write_through_dangling_not_found_symlink(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            site_dir = root / "site"
            site_dir.mkdir()
            target = root / "outside.html"
            not_found_page = site_dir / "404.html"
            not_found_page.symlink_to(target)

            install_landing_page(site_dir)

            self.assertTrue(not_found_page.is_symlink())
            self.assertFalse(target.exists())

    def test_installs_favicon_into_site_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            site_dir = Path(temp_dir)

            install_landing_page(site_dir)

            favicon = site_dir / "favicon.svg"
            self.assertTrue(favicon.is_file())
            self.assertIn("<svg", favicon.read_text())
            self.assertIn("#315fce", favicon.read_text())

    def test_preserves_existing_custom_favicon(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            site_dir = Path(temp_dir)
            favicon = site_dir / "favicon.svg"
            favicon.write_text("<svg>custom favicon</svg>")

            install_landing_page(site_dir)

            self.assertEqual(favicon.read_text(), "<svg>custom favicon</svg>")

    def test_catalog_includes_only_docs_with_published_index(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            site_dir = Path(temp_dir)
            (site_dir / "ready").mkdir()
            (site_dir / "ready" / "index.html").write_text("published")
            repositories = [
                {"name": "ready", "description": "Published guide"},
                {"name": "pending", "description": "Not built yet"},
            ]

            catalog = build_catalog(repositories, site_dir)

            self.assertEqual(
                catalog,
                [{
                    "name": "ready",
                    "label": "ready",
                    "url": "/ready/",
                    "description": "Published guide",
                }],
            )

            runner.write_catalog(repositories, site_dir)
            self.assertEqual(
                json.loads((site_dir / "catalog.json").read_text()),
                catalog,
            )

    def test_catalog_uses_label_and_description_with_fallbacks(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            site_dir = Path(temp_dir)
            for name in ("custom", "fallback"):
                (site_dir / name).mkdir()
                (site_dir / name / "index.html").write_text("published")

            catalog = build_catalog(
                [
                    {
                        "name": "custom",
                        "label": "Platform Handbook",
                        "description": "Guides for building our platform.",
                    },
                    {"name": "fallback"},
                ],
                site_dir,
            )

            self.assertEqual(catalog[0]["label"], "Platform Handbook")
            self.assertEqual(catalog[0]["description"], "Guides for building our platform.")
            self.assertEqual(catalog[1]["label"], "fallback")
            self.assertEqual(
                catalog[1]["description"],
                "Documentation maintained from fallback.",
            )
            runner.write_catalog(
                [
                    {
                        "name": "custom",
                        "label": "Platform Handbook",
                        "description": "Guides for building our platform.",
                    },
                    {"name": "fallback"},
                ],
                site_dir,
            )
            self.assertEqual(
                json.loads((site_dir / "catalog.json").read_text()),
                catalog,
            )

    def test_worker_syncs_repository_in_worker_process(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            result_path = Path(temp_dir) / "result.json"
            payload = {
                "repo": {"name": "docs"},
                "repo_dir": temp_dir,
                "site_dir": temp_dir,
                "base_url": "https://docs.example.test",
                "lock_dir": temp_dir,
                "last_built": None,
                "result_path": str(result_path),
            }

            with (
                patch.object(
                    runner,
                    "sync_repository",
                    return_value=(Path(temp_dir), "abc123"),
                ) as sync,
                patch.object(runner, "build_repository") as build,
            ):
                result = runner.build_worker(payload)

            self.assertEqual(result, 0)
            sync.assert_called_once_with(payload["repo"], Path(temp_dir))
            build.assert_called_once()
            self.assertEqual(
                json.loads(result_path.read_text()),
                {"revision": "abc123", "built": True},
            )

    def test_build_repository_injects_nav_script(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            checkout_dir = root / "repo"
            docs_dir = checkout_dir / "docs"
            docs_dir.mkdir(parents=True)
            (docs_dir / "index.md").write_text("# Welcome")
            (checkout_dir / "mkdocs.yml").write_text("site_name: Demo\n")
            site_dir = root / "sites"
            site_dir.mkdir()

            repo = {"name": "demo", "docs": "."}
            with (
                patch.object(runner, "git"),
                patch.object(runner, "build") as mock_build,
            ):
                runner.build_repository(
                    repo=repo,
                    checkout_dir=checkout_dir,
                    revision="HEAD",
                    base_url="https://docs.example.test",
                    site_dir=site_dir,
                    lock_dir=root / "locks",
                )

                mock_build.assert_called_once()
                config = mock_build.call_args[0][0]
                self.assertIn("/autowiki-nav.js", config["extra_javascript"])


class StaticModeTests(unittest.TestCase):
    def test_resolve_build_mode_defaults_to_auto(self):
        from lib.runner import resolve_build_mode
        self.assertEqual(resolve_build_mode({}), "auto")
        self.assertEqual(resolve_build_mode({"mode": "auto"}), "auto")
        self.assertEqual(resolve_build_mode({"mode": "static"}), "static")
        self.assertEqual(resolve_build_mode({"mode": "mkdocs"}), "mkdocs")

    def test_resolve_build_mode_rejects_unknown(self):
        from lib.runner import resolve_build_mode
        with self.assertRaises(ValueError):
            resolve_build_mode({"mode": "hugo"})

    def test_find_mkdocs_config(self):
        from lib.runner import find_mkdocs_config
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertIsNone(find_mkdocs_config(root))
            (root / "mkdocs.yml").write_text("site_name: x\n")
            self.assertEqual(find_mkdocs_config(root), root / "mkdocs.yml")

    def test_publish_static_copies_allowlist_and_injects_nav(self):
        from lib.runner import publish_static_directory
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            (src / "assets").mkdir(parents=True)
            (src / "index.html").write_text("<html><body><h1>Hi</h1></body></html>")
            (src / "assets" / "app.css").write_text("body{}")
            (src / "run.py").write_text("evil()")
            (src / ".secret").write_text("hidden")
            (src / "README").write_text("noext")
            out = root / "out"
            count = publish_static_directory(
                name="demo", docs_path=src, output_dir=out,
                base_url="https://docs.example.test",
            )
            self.assertEqual(count, 2)
            self.assertTrue((out / "index.html").is_file())
            self.assertTrue((out / "assets" / "app.css").is_file())
            self.assertFalse((out / "run.py").exists())
            self.assertFalse((out / ".secret").exists())
            self.assertFalse((out / "README").exists())
            html = (out / "index.html").read_text()
            self.assertIn("/autowiki-nav.js", html)

    def test_publish_static_skips_symlink_escape(self):
        from lib.runner import publish_static_directory
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            src.mkdir()
            (src / "index.html").write_text("<html><body>x</body></html>")
            outside = root / "outside.html"
            outside.write_text("<html>evil</html>")
            (src / "evil.html").symlink_to(outside)
            out = root / "out"
            publish_static_directory(
                name="demo", docs_path=src, output_dir=out,
                base_url="https://docs.example.test",
            )
            self.assertFalse((out / "evil.html").exists())
            self.assertTrue((out / "index.html").is_file())

    def test_build_repository_auto_falls_back_to_static(self):
        import lib.runner as r
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            checkout = root / "co"
            docs = checkout / "website"
            docs.mkdir(parents=True)
            (docs / "index.html").write_text("<html><body>static</body></html>")
            out_parent = root / "sites"
            out_parent.mkdir()
            with patch.object(r, "git"):
                r.build_repository(
                    repo={"name": "demo", "docs": "website"},
                    checkout_dir=checkout, revision="abc",
                    base_url="https://docs.example.test",
                    site_dir=out_parent, lock_dir=root / "locks",
                )
            self.assertTrue((out_parent / "demo" / "index.html").is_file())

    def test_build_repository_mkdocs_mode_still_errors(self):
        import lib.runner as r
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            checkout = root / "co"
            docs = checkout / "website"
            docs.mkdir(parents=True)
            with patch.object(r, "git"):
                with self.assertRaises(FileNotFoundError):
                    r.build_repository(
                        repo={"name": "demo", "docs": "website", "mode": "mkdocs"},
                        checkout_dir=checkout, revision="abc",
                        base_url="https://docs.example.test",
                        site_dir=root / "sites", lock_dir=root / "locks",
                    )

    def test_build_repository_static_mode_ignores_mkdocs_config(self):
        import lib.runner as r
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            checkout = root / "co"
            docs = checkout / "website"
            docs.mkdir(parents=True)
            (docs / "mkdocs.yml").write_text("site_name: Demo\n")
            (docs / "index.html").write_text("<html><body>s</body></html>")
            with patch.object(r, "git"), patch.object(r, "build") as mk_build:
                r.build_repository(
                    repo={"name": "demo", "docs": "website", "mode": "static"},
                    checkout_dir=checkout, revision="abc",
                    base_url="https://docs.example.test",
                    site_dir=root / "sites", lock_dir=root / "locks",
                )
                mk_build.assert_not_called()
            self.assertTrue((root / "sites" / "demo" / "index.html").is_file())

    def test_deduplicate_skips_invalid_mode(self):
        from lib.runner import deduplicate_repositories
        repos = [
            {"name": "ok", "git": "https://example.com/ok.git", "revision": "main"},
            {"name": "bad", "git": "https://example.com/bad.git", "revision": "main", "mode": "hugo"},
        ]
        self.assertEqual([x["name"] for x in deduplicate_repositories(repos)], ["ok"])

    def test_build_repository_static_mode_with_file_docs_errors(self):
        import lib.runner as r
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            checkout = root / "co"
            checkout.mkdir(parents=True)
            cfg = checkout / "mkdocs.yml"
            cfg.write_text("site_name: Demo\n")
            with patch.object(r, "git"):
                with self.assertRaises(ValueError):
                    r.build_repository(repo={"name": "demo", "docs": "mkdocs.yml", "mode": "static"}, checkout_dir=checkout, revision="abc", base_url="https://docs.example.test", site_dir=root / "sites", lock_dir=root / "locks")

    def test_failed_static_publish_preserves_previous_site(self):
        import lib.runner as r
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "sites" / "demo"
            out.mkdir(parents=True)
            (out / "index.html").write_text("old")
            src = root / "src"
            src.mkdir()
            (src / "index.html").write_text("new")
            with patch.object(r.shutil, "copy2", side_effect=OSError("disk full")):
                with self.assertRaises(Exception):
                    r.publish_static_directory(
                        name="demo", docs_path=src, output_dir=out,
                        base_url="https://docs.example.test",
                    )
            self.assertEqual((out / "index.html").read_text(), "old")


class PortalAndServicesConfigTests(unittest.TestCase):
    def test_default_portal_config_matches_autowiki_defaults(self):
        cfg = runner.build_portal_config({})
        self.assertEqual(cfg["name"], "autowiki")
        self.assertEqual(cfg["prefix"], "auto")
        self.assertEqual(cfg["suffix"], "wiki")
        self.assertEqual(cfg["theme_color"], "#315fce")
        self.assertEqual(cfg["background_color"], "#f5f3ed")
        self.assertEqual(cfg["footer_meta"], "AUTOWIKI")
        self.assertTrue(cfg["open_services_in_new_tab"])

    def test_custom_portal_config_derives_name_from_prefix_and_suffix(self):
        cfg = runner.build_portal_config({
            "portal": {
                "prefix": "Developer",
                "suffix": "Portal",
                "theme_color": "#0F766E",
                "background_color": "#ffffff",
                "tagline": "Developer Portal",
                "logo_url": "/assets/logo.svg",
                "open_services_in_new_tab": False,
            }
        })
        self.assertEqual(cfg["name"], "Developer Portal")
        self.assertEqual(cfg["logo_mark"], "D")
        self.assertEqual(cfg["theme_color"], "#0f766e")
        self.assertEqual(cfg["logo_url"], "/assets/logo.svg")
        self.assertEqual(cfg["footer_meta"], "DEVELOPER PORTAL")
        self.assertFalse(cfg["open_services_in_new_tab"])

    def test_portal_config_rejects_unsafe_colors_and_logo_url(self):
        cfg = runner.build_portal_config({
            "portal": {
                "name": "Team Portal",
                "theme_color": "red; background:url(x)",
                "background_color": "not-a-color",
                "logo_url": "javascript:alert(1)",
            }
        })
        self.assertEqual(cfg["theme_color"], "#315fce")
        self.assertEqual(cfg["background_color"], "#f5f3ed")
        self.assertEqual(cfg["logo_url"], "")

    def test_build_services_catalog_validates_deduplicates_and_sanitizes(self):
        services = runner.build_services_catalog([
            {
                "name": "grafana",
                "label": "Grafana",
                "url": "https://grafana.example.com",
                "logo": "https://grafana.example.com/icon.svg",
                "description": "Dashboards and alerts.",
                "category": "observability",
            },
            {
                "name": "grafana",
                "url": "https://duplicate.example.com",
            },
            {
                "name": "api",
                "url": "/api-explorer/",
                "logo": "javascript:alert(1)",
            },
            {
                "name": "bad-scheme",
                "url": "javascript:void(0)",
            },
            {
                "name": "protocol-relative",
                "url": "//evil.example.com/phish",
            },
            {
                "description": "Missing name and url",
            },
        ])
        self.assertEqual(len(services), 2)
        self.assertEqual(services[0]["label"], "Grafana")
        self.assertEqual(services[0]["category"], "observability")
        self.assertEqual(services[1]["name"], "api")
        self.assertEqual(services[1]["url"], "/api-explorer/")
        self.assertEqual(services[1]["logo"], "")

    def test_write_portal_config_writes_valid_json(self):
        with tempfile.TemporaryDirectory() as td:
            site_dir = Path(td)
            runner.write_portal_config(
                {
                    "portal": {"name": "Our-Service Portal", "theme_color": "#1d4ed8"},
                    "services": [
                        {
                            "name": "status",
                            "url": "https://status.example.com",
                            "description": "Service health status.",
                        }
                    ],
                },
                site_dir,
            )
            data = json.loads((site_dir / "portal.json").read_text(encoding="utf-8"))
            self.assertEqual(data["portal"]["name"], "Our-Service Portal")
            self.assertEqual(data["portal"]["theme_color"], "#1d4ed8")
            self.assertEqual(len(data["services"]), 1)
            self.assertEqual(data["services"][0]["name"], "status")

    def test_portal_config_supports_theme_overrides_and_validates_default_theme(self):
        cfg = runner.build_portal_config({
            "portal": {
                "default_theme": "system",
                "dark_background_color": "#101210",
                "ink_color": "#111111",
                "card_color": "#fdfdfd",
            }
        })
        self.assertEqual(cfg["default_theme"], "system")
        self.assertEqual(cfg["dark_background_color"], "#101210")
        self.assertEqual(cfg["ink_color"], "#111111")
        self.assertEqual(cfg["card_color"], "#fdfdfd")

        custom_tagline = runner.build_portal_config({
            "portal": {"tagline": "The platform documentation and tools, built to stay current."}
        })
        self.assertEqual(custom_tagline["tagline_accent"], "")

        accented = runner.build_portal_config({
            "portal": {
                "tagline": "The platform documentation and tools, built to stay current.",
                "tagline_accent": "built to stay current.",
            }
        })
        self.assertEqual(accented["tagline_accent"], "built to stay current.")

        fallback = runner.build_portal_config({"portal": {"default_theme": "midnight"}})
        self.assertEqual(fallback["default_theme"], "light")

    def test_install_portal_assets_copies_only_allowed_images(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            assets_src = root / "assets-src"
            assets_src.mkdir()
            (assets_src / "logo.svg").write_text("<svg/>", encoding="utf-8")
            (assets_src / "icon.png").write_bytes(b"png")
            (assets_src / "secret.txt").write_text("nope", encoding="utf-8")
            (assets_src / ".hidden.svg").write_text("<svg/>", encoding="utf-8")
            site_dir = root / "site"
            site_dir.mkdir()

            copied = runner.install_portal_assets(
                {"portal": {"assets_dir": str(assets_src)}},
                site_dir,
            )
            self.assertEqual(copied, 2)
            self.assertTrue((site_dir / "assets" / "logo.svg").is_file())
            self.assertTrue((site_dir / "assets" / "icon.png").is_file())
            self.assertFalse((site_dir / "assets" / "secret.txt").exists())
            self.assertFalse((site_dir / "assets" / ".hidden.svg").exists())

    def test_resolve_logo_url_copies_absolute_local_file_and_normalizes_relative_paths(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            external_dir = root / "logos"
            external_dir.mkdir()
            logo_file = external_dir / "grafana.svg"
            logo_file.write_text("<svg/>", encoding="utf-8")
            bad_file = external_dir / "notes.txt"
            bad_file.write_text("nope", encoding="utf-8")
            site_dir = root / "site"
            site_dir.mkdir()

            cfg = runner.build_portal_config(
                {"portal": {"logo_url": str(logo_file)}},
                site_dir=site_dir,
            )
            self.assertTrue(str(cfg["logo_url"]).startswith("/assets/"))
            self.assertTrue(str(cfg["logo_url"]).endswith("-grafana.svg"))
            copied_path = site_dir / str(cfg["logo_url"]).lstrip("/")
            self.assertTrue(copied_path.is_file())

            services = runner.build_services_catalog(
                [
                    {"name": "ext", "url": "https://a.test", "logo": str(logo_file)},
                    {"name": "rel", "url": "https://b.test", "logo": "assets/b.png"},
                    {"name": "dotrel", "url": "https://c.test", "logo": "./assets/c.svg"},
                    {"name": "trav", "url": "https://d.test", "logo": "../secret.svg"},
                    {"name": "badext", "url": "https://e.test", "logo": str(bad_file)},
                    {"name": "hidden", "url": "https://f.test", "logo": ".hidden.svg"},
                ],
                site_dir=site_dir,
            )
            by_name = {s["name"]: s["logo"] for s in services}
            self.assertTrue(by_name["ext"].startswith("/assets/"))
            self.assertEqual(by_name["rel"], "/assets/b.png")
            self.assertEqual(by_name["dotrel"], "/assets/c.svg")
            self.assertEqual(by_name["trav"], "")
            self.assertEqual(by_name["badext"], "")
            self.assertEqual(by_name["hidden"], "")

    def test_service_relative_url_resolves_against_site_url(self):
        with tempfile.TemporaryDirectory() as td:
            site_dir = Path(td)
            runner.write_portal_config(
                {
                    "site_url": "https://portal.example.com/",
                    "services": [
                        {"name": "internal", "url": "/my-internal-service"},
                        {"name": "external", "url": "https://grafana.example.com"},
                    ],
                },
                site_dir,
            )
            data = json.loads((site_dir / "portal.json").read_text(encoding="utf-8"))
            by_name = {s["name"]: s["url"] for s in data["services"]}
            self.assertEqual(
                by_name["internal"],
                "https://portal.example.com/my-internal-service",
            )
            self.assertEqual(by_name["external"], "https://grafana.example.com")


class GitCommandTests(unittest.TestCase):
    def test_fetch_does_not_start_detached_maintenance(self):
        # A detached `git maintenance` outlives the worker and is reparented
        # to the container's PID 1, where it is never reaped.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            checkout = root / "checkout"
            trace = root / "trace.log"
            subprocess.run(
                ["git", "init", "--quiet", "-b", "main", str(source)], check=True
            )
            subprocess.run(
                [
                    "git", "-C", str(source),
                    "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "--quiet", "--allow-empty", "-m", "init",
                ],
                check=True,
            )
            checkout.mkdir()
            runner.git(checkout, "init", "--quiet")
            runner.git(checkout, "remote", "add", "origin", source.as_uri())

            with patch.dict(os.environ, {"GIT_TRACE": str(trace)}):
                runner.git(
                    checkout, "fetch", "--depth=1", "--force", "--no-tags",
                    "origin", "main",
                )

            self.assertNotIn("maintenance run", trace.read_text(encoding="utf-8"))


class NginxConfigTests(unittest.TestCase):
    def _read_config(self) -> str:
        config_path = Path(__file__).resolve().parent.parent / "conf" / "nginx.conf"
        return config_path.read_text(encoding="utf-8")

    def test_nginx_disables_absolute_redirects(self):
        # Behind TLS-terminating reverse proxies or load balancers, Nginx's
        # default absolute redirects leak the container scheme and listen port
        # (e.g. http://<host>:8080/merlin/ instead of /merlin/).
        active_lines = [
            line.split("#", 1)[0].strip()
            for line in self._read_config().splitlines()
        ]
        self.assertIn("absolute_redirect off;", active_lines)
        self.assertNotIn("absolute_redirect on;", active_lines)

    def test_nginx_caches_assets_and_cached_logos_with_revalidation(self):
        config = self._read_config()
        # Standard prefix locations (not ^~) keep dotfiles blocked by location ~ (^|/)\.
        self.assertNotIn("location ^~ /assets/", config)
        self.assertNotIn("location ^~ /_cache/", config)
        for prefix in ("location = /favicon.svg {", "location /assets/ {", "location /_cache/ {"):
            self.assertIn(prefix, config)
            block = config.split(prefix, 1)[1].split("}", 1)[0]
            self.assertIn('add_header Cache-Control "no-cache" always;', block)
            self.assertIn("try_files $uri =404;", block)

        cache_block = config.split("location /_cache/ {", 1)[1].split("}", 1)[0]
        self.assertIn("Content-Security-Policy", cache_block)
        self.assertIn("sandbox", cache_block)

    def test_nginx_serves_sys_info_endpoint_and_blocks_other_sys_paths(self):
        config = self._read_config()
        self.assertIn("location = /_sys/info {", config)
        sys_info_block = config.split("location = /_sys/info {", 1)[1].split("}", 1)[0]
        self.assertIn("default_type application/json;", sys_info_block)
        self.assertIn('add_header Cache-Control "no-store" always;', sys_info_block)
        self.assertIn("try_files /_sys/info =404;", sys_info_block)
        self.assertIn("location /_sys {", config)
        sys_block = config.split("location /_sys {", 1)[1].split("}", 1)[0]
        self.assertIn("return 404;", sys_block)

    def test_nginx_exposes_healthz_enables_gzip_and_caps_workers(self):
        config = self._read_config()
        self.assertNotIn("worker_processes auto;", config)
        self.assertIn("worker_processes 2;", config)
        self.assertIn("gzip on;", config)
        self.assertIn("location = /_sys/healthz {", config)
        health_block = config.split("location = /_sys/healthz {", 1)[1].split("}", 1)[0]
        self.assertIn("access_log off;", health_block)
        self.assertIn('return 200 "ok\\n";', health_block)
        self.assertIn('add_header Cache-Control "no-store" always;', health_block)


class _FakeHTTPResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None):
        self._buf = io.BytesIO(body)
        msg = email.message.Message()
        for k, v in (headers or {}).items():
            msg[k] = v
        self.headers = msg

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self._buf.close()


class _FakeOpener:
    def __init__(self, handler):
        self._handler = handler
        self.requests: list[urllib.request.Request] = []

    def open(self, request: urllib.request.Request, timeout: float = 10):
        self.requests.append(request)
        return self._handler(request, timeout)


class RemoteLogoCacheTests(unittest.TestCase):
    SVG_V1 = b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="10"/></svg>'
    SVG_V2 = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="20" height="20"/></svg>'
    PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    def test_caches_remote_logos_and_reuses_via_304_not_modified(self):
        with tempfile.TemporaryDirectory() as td:
            site_dir = Path(td)
            url = "https://cdn.example.test/grafana.svg"
            settings = {
                "site_url": "https://portal.example.test",
                "portal": {"logo_url": url},
                "services": [
                    {"name": "grafana", "url": "https://grafana.example.test", "logo": url},
                ],
            }

            def first_fetch(_req, _timeout):
                return _FakeHTTPResponse(
                    self.SVG_V1,
                    {
                        "Content-Type": "image/svg+xml; charset=utf-8",
                        "ETag": '"v1"',
                        "Last-Modified": "Wed, 21 Oct 2025 07:28:00 GMT",
                    },
                )

            opener1 = _FakeOpener(first_fetch)
            changed = runner.sync_remote_logos(settings, site_dir, opener=opener1)
            self.assertTrue(changed)
            self.assertEqual(len(opener1.requests), 1)

            runner.write_portal_config(settings, site_dir)
            data = json.loads((site_dir / "portal.json").read_text(encoding="utf-8"))
            cached_url = data["services"][0]["logo"]
            self.assertEqual(data["portal"]["logo_url"], cached_url)
            self.assertTrue(cached_url.startswith("/_cache/logos/"))
            self.assertTrue(cached_url.endswith(".svg"))

            cached_file = site_dir / cached_url.lstrip("/")
            self.assertEqual(cached_file.read_bytes(), self.SVG_V1)
            mtime_before = cached_file.stat().st_mtime_ns

            # Second run sends If-None-Match / If-Modified-Since and gets 304
            def revalidate_304(req, _timeout):
                self.assertEqual(req.get_header("If-none-match"), '"v1"')
                self.assertEqual(
                    req.get_header("If-modified-since"),
                    "Wed, 21 Oct 2025 07:28:00 GMT",
                )
                hdrs = email.message.Message()
                hdrs["ETag"] = '"v1"'
                raise urllib.error.HTTPError(
                    req.full_url, 304, "Not Modified", hdrs, io.BytesIO(b"")
                )

            opener2 = _FakeOpener(revalidate_304)
            changed_again = runner.sync_remote_logos(settings, site_dir, opener=opener2)
            self.assertFalse(changed_again)
            self.assertEqual(cached_file.read_bytes(), self.SVG_V1)
            self.assertEqual(cached_file.stat().st_mtime_ns, mtime_before)

    def test_hot_reloads_when_origin_updates_same_url_and_preserves_mtime_when_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            site_dir = Path(td)
            url = "https://cdn.example.test/icon.svg"
            settings = {
                "services": [{"name": "app", "url": "https://app.example.test", "logo": url}]
            }

            # Initial fetch with generic text/plain (like raw.githubusercontent.com)
            opener1 = _FakeOpener(
                lambda _req, _t: _FakeHTTPResponse(self.SVG_V1, {"Content-Type": "text/plain"})
            )
            self.assertTrue(runner.sync_remote_logos(settings, site_dir, opener=opener1))
            runner.write_portal_config(settings, site_dir)
            cached_url = json.loads((site_dir / "portal.json").read_text())["services"][0]["logo"]
            cached_file = site_dir / cached_url.lstrip("/")
            mtime_v1 = cached_file.stat().st_mtime_ns

            # Origin returns 200 OK with identical bytes (no ETag support) -> mtime preserved
            opener_same = _FakeOpener(
                lambda _req, _t: _FakeHTTPResponse(self.SVG_V1, {"Content-Type": "text/plain"})
            )
            self.assertFalse(runner.sync_remote_logos(settings, site_dir, opener=opener_same))
            self.assertEqual(cached_file.stat().st_mtime_ns, mtime_v1)

            # Origin updates content at the same URL -> cached file atomically replaced
            opener_v2 = _FakeOpener(
                lambda _req, _t: _FakeHTTPResponse(self.SVG_V2, {"Content-Type": "image/svg+xml"})
            )
            self.assertFalse(runner.sync_remote_logos(settings, site_dir, opener=opener_v2))
            self.assertEqual(cached_file.read_bytes(), self.SVG_V2)

            # Origin changes format at the same URL (SVG -> PNG) -> path changes, old file removed
            opener_png = _FakeOpener(
                lambda _req, _t: _FakeHTTPResponse(self.PNG_BYTES, {"Content-Type": "image/png"})
            )
            self.assertTrue(runner.sync_remote_logos(settings, site_dir, opener=opener_png))
            self.assertFalse(cached_file.exists())
            runner.write_portal_config(settings, site_dir)
            new_url = json.loads((site_dir / "portal.json").read_text())["services"][0]["logo"]
            self.assertTrue(new_url.endswith(".png"))
            self.assertEqual((site_dir / new_url.lstrip("/")).read_bytes(), self.PNG_BYTES)

    def test_keeps_cached_copy_on_error_and_rejects_html_or_oversized_responses(self):
        with tempfile.TemporaryDirectory() as td:
            site_dir = Path(td)
            url = "https://cdn.example.test/logo.png"
            html_url = "https://sso.example.test/favicon.ico"
            big_url = "https://cdn.example.test/huge.png"
            settings = {
                "services": [
                    {"name": "ok", "url": "https://a.test", "logo": url},
                    {"name": "sso", "url": "https://b.test", "logo": html_url},
                    {"name": "big", "url": "https://c.test", "logo": big_url},
                ]
            }

            def initial_handler(req, _t):
                if req.full_url == url:
                    return _FakeHTTPResponse(self.PNG_BYTES, {"Content-Type": "image/png"})
                if req.full_url == html_url:
                    return _FakeHTTPResponse(
                        b"<!DOCTYPE html><html><body>Login</body></html>",
                        {"Content-Type": "text/html"},
                    )
                return _FakeHTTPResponse(
                    self.PNG_BYTES + b"x" * (runner.MAX_REMOTE_LOGO_BYTES + 10),
                    {"Content-Type": "image/png"},
                )

            runner.sync_remote_logos(settings, site_dir, opener=_FakeOpener(initial_handler))
            runner.write_portal_config(settings, site_dir)
            services = {
                s["name"]: s["logo"]
                for s in json.loads((site_dir / "portal.json").read_text())["services"]
            }
            self.assertTrue(services["ok"].startswith("/_cache/logos/"))
            # Uncacheable responses fall back to the original remote URL
            self.assertEqual(services["sso"], html_url)
            self.assertEqual(services["big"], big_url)

            # Subsequent origin outage preserves the previously cached logo
            def failing_handler(req, _t):
                raise urllib.error.URLError("connection refused")

            self.assertFalse(
                runner.sync_remote_logos(settings, site_dir, opener=_FakeOpener(failing_handler))
            )
            cached_file = site_dir / services["ok"].lstrip("/")
            self.assertEqual(cached_file.read_bytes(), self.PNG_BYTES)

    def test_prunes_removed_logos_and_survives_install_portal_assets(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            site_dir = root / "site"
            site_dir.mkdir()
            assets_src = root / "assets-src"
            assets_src.mkdir()
            (assets_src / "brand.svg").write_text("<svg/>", encoding="utf-8")

            url1 = "https://cdn.example.test/one.svg"
            url2 = "https://cdn.example.test/two.svg"
            settings = {
                "portal": {"assets_dir": str(assets_src)},
                "services": [
                    {"name": "one", "url": "https://one.test", "logo": url1},
                    {"name": "two", "url": "https://two.test", "logo": url2},
                ],
            }
            opener = _FakeOpener(
                lambda _req, _t: _FakeHTTPResponse(self.SVG_V1, {"Content-Type": "image/svg+xml"})
            )
            runner.sync_remote_logos(settings, site_dir, opener=opener)

            # Re-running install_portal_assets must not wipe cached remote logos
            runner.install_portal_assets(settings, site_dir)
            cache_dir = site_dir / "_cache" / "logos"
            self.assertTrue((cache_dir / f"{runner._remote_logo_key(url1)}.svg").is_file())
            self.assertTrue((cache_dir / f"{runner._remote_logo_key(url2)}.svg").is_file())

            # Removing service "two" prunes its cached file and metadata
            settings["services"] = [settings["services"][0]]
            runner.sync_remote_logos(settings, site_dir, opener=opener)
            self.assertTrue((cache_dir / f"{runner._remote_logo_key(url1)}.svg").is_file())
            self.assertFalse((cache_dir / f"{runner._remote_logo_key(url2)}.svg").exists())
            self.assertFalse((cache_dir / f".{runner._remote_logo_key(url2)}.json").exists())

    def test_cache_remote_logos_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as td:
            site_dir = Path(td)
            url = "https://cdn.example.test/logo.svg"
            settings = {
                "portal": {"cache_remote_logos": False, "logo_url": url},
                "services": [{"name": "app", "url": "https://app.test", "logo": url}],
            }
            opener = _FakeOpener(
                lambda _req, _t: _FakeHTTPResponse(self.SVG_V1, {"Content-Type": "image/svg+xml"})
            )
            self.assertFalse(runner.sync_remote_logos(settings, site_dir, opener=opener))
            self.assertEqual(len(opener.requests), 0)

            runner.write_portal_config(settings, site_dir)
            data = json.loads((site_dir / "portal.json").read_text(encoding="utf-8"))
            self.assertEqual(data["portal"]["logo_url"], url)
            self.assertEqual(data["services"][0]["logo"], url)

    def test_safe_redirect_handler_rejects_non_http_schemes(self):
        handler = runner._SafeLogoRedirectHandler()
        req = urllib.request.Request("https://cdn.example.test/logo.svg")
        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(req, None, 302, "Found", {}, "file:///etc/passwd")

    def test_start_remote_logo_sync_updates_portal_json_in_background(self):
        with tempfile.TemporaryDirectory() as td:
            site_dir = Path(td)
            url = "https://cdn.example.test/bg.svg"
            settings = {
                "services": [{"name": "bg", "url": "https://bg.test", "logo": url}]
            }
            runner.stop_event.clear()
            runner.write_portal_config(settings, site_dir)
            before = json.loads((site_dir / "portal.json").read_text())["services"][0]["logo"]
            self.assertEqual(before, url)

            opener = _FakeOpener(
                lambda _req, _t: _FakeHTTPResponse(self.SVG_V1, {"Content-Type": "image/svg+xml"})
            )
            with patch.object(runner.urllib.request, "build_opener", return_value=opener):
                thread = runner.start_remote_logo_sync(settings, site_dir)
                self.assertIsNotNone(thread)
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())

            after = json.loads((site_dir / "portal.json").read_text())["services"][0]["logo"]
            self.assertTrue(after.startswith("/_cache/logos/"))
            self.assertTrue((site_dir / after.lstrip("/")).is_file())


class SystemInfoTests(unittest.TestCase):
    def test_build_system_info_reports_build_uptime_runtime_packages_and_kernel(self):
        fake_procs = {
            ("nginx", "-v"): subprocess.CompletedProcess(
                ["nginx", "-v"], 0, stdout="", stderr="nginx version: nginx/1.27.4\n"
            ),
            ("git", "--version"): subprocess.CompletedProcess(
                ["git", "--version"], 0, stdout="git version 2.48.1\n", stderr=""
            ),
        }

        def fake_run(cmd, **_kwargs):
            return fake_procs[tuple(cmd)]

        with (
            patch.object(runner, "__version__", "v0.7.0"),
            patch.object(runner, "__commit__", "752894a"),
            patch.object(runner, "__build_time__", "2026-12-27T10:00:00Z"),
            patch.object(runner.subprocess, "run", side_effect=fake_run),
            patch.object(runner, "_detect_os_distro", return_value="Wolfi"),
        ):
            info = runner.build_system_info(
                started_monotonic=100.0,
                now_monotonic=3830.0,
            )

        self.assertEqual(
            info["autowiki"],
            {
                "version": "v0.7.0",
                "commit": "752894a",
                "build_time": "2026-12-27T10:00:00Z",
            },
        )
        self.assertTrue(str(info["process"]["started_at"]).endswith("Z"))
        self.assertEqual(info["process"]["uptime_seconds"], 3730)
        self.assertEqual(info["process"]["uptime"], "1h 2m 10s")
        self.assertEqual(info["runtime"]["nginx"], "1.27.4")
        self.assertEqual(info["runtime"]["git"], "2.48.1")
        self.assertTrue(info["runtime"]["python"])
        self.assertTrue(info["runtime"]["python_implementation"])
        self.assertNotEqual(info["packages"]["mkdocs"], "unknown")
        self.assertNotEqual(info["packages"]["pyyaml"], "unknown")
        self.assertEqual(info["system"]["distro"], "Wolfi")
        self.assertTrue(info["system"]["kernel"])
        self.assertTrue(info["system"]["arch"])

    def test_format_uptime(self):
        self.assertEqual(runner._format_uptime(0), "0s")
        self.assertEqual(runner._format_uptime(45), "45s")
        self.assertEqual(runner._format_uptime(60), "1m")
        self.assertEqual(runner._format_uptime(3661), "1h 1m 1s")
        self.assertEqual(runner._format_uptime(90061), "1d 1h 1m 1s")

    def test_detect_os_distro_parses_os_release(self):
        with tempfile.TemporaryDirectory() as td:
            os_release = Path(td) / "os-release"
            os_release.write_text(
                'ID=wolfi\nNAME="Wolfi"\nPRETTY_NAME="Wolfi"\n',
                encoding="utf-8",
            )
            self.assertEqual(runner._detect_os_distro(os_release), "Wolfi")

    def test_write_system_info_refreshes_uptime_without_reprobing_and_removes_when_disabled(self):
        with tempfile.TemporaryDirectory() as td:
            site_dir = Path(td)
            info_path = site_dir / "_sys" / "info"

            base = runner.write_system_info(
                {}, site_dir, started_monotonic=10.0, now_monotonic=10.0
            )
            self.assertIsNotNone(base)
            self.assertTrue(info_path.is_file())
            payload1 = json.loads(info_path.read_text(encoding="utf-8"))
            self.assertEqual(payload1["process"]["uptime_seconds"], 0)
            self.assertEqual(payload1["process"]["uptime"], "0s")

            # Refresh with base_info must not re-invoke subprocess probes
            with patch.object(
                runner.subprocess,
                "run",
                side_effect=AssertionError("subprocess should not be called on uptime refresh"),
            ):
                runner.write_system_info(
                    {},
                    site_dir,
                    started_monotonic=10.0,
                    now_monotonic=135.0,
                    base_info=base,
                )
            payload2 = json.loads(info_path.read_text(encoding="utf-8"))
            self.assertEqual(payload2["process"]["uptime_seconds"], 125)
            self.assertEqual(payload2["process"]["uptime"], "2m 5s")
            self.assertEqual(payload2["autowiki"], payload1["autowiki"])
            self.assertEqual(payload2["runtime"], payload1["runtime"])

            # Disabling removes any previously written file so nginx returns 404
            self.assertIsNone(
                runner.write_system_info({"sys_info_enabled": False}, site_dir)
            )
            self.assertFalse(info_path.exists())


class ConfigHotReloadTests(unittest.TestCase):
    def setUp(self):
        runner.last_built.clear()
        runner._sweep_pending.clear()
        runner.stop_event.clear()

    def tearDown(self):
        runner.last_built.clear()
        runner._sweep_pending.clear()

    def _write_yaml(self, path: Path, text: str) -> None:
        tmp = path.with_suffix(".yaml.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)

    def test_hot_reloads_portal_sysinfo_and_selectively_invalidates_repos(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo_dir = root / "repos"
            site_dir = root / "sites"
            repo_dir.mkdir()
            site_dir.mkdir()
            for name in ("alpha", "beta"):
                (site_dir / name).mkdir()
                (site_dir / name / "index.html").write_text("ok", encoding="utf-8")

            cfg_path = root / "wiki.yaml"
            self._write_yaml(
                cfg_path,
                f"""
site_url: "https://portal.example.test"
site_dir: "{site_dir}"
repo_dir: "{repo_dir}"
poll_interval_seconds: 60
sys_info_enabled: true
portal:
  name: "Portal V1"
repositories:
  - name: "alpha"
    git: "https://example.test/org/alpha.git"
    revision: "main"
    docs: "docs"
  - name: "beta"
    git: "https://example.test/org/beta.git"
    revision: "main"
    docs: "docs"
""",
            )
            fp = runner._config_fingerprint(cfg_path)
            current, digest = runner.load_runtime_config(cfg_path)
            started_at = runner.datetime.now(runner.timezone.utc)
            sys_info = runner.write_system_info(
                current["settings"], site_dir, started_at=started_at, started_monotonic=0.0
            )
            runner.last_built["alpha"] = "sha-alpha"
            runner.last_built["beta"] = "sha-beta"

            # Edit config: update portal name, disable /_sys/info, change beta revision, add gamma
            self._write_yaml(
                cfg_path,
                f"""
site_url: "https://portal.example.test"
site_dir: "{site_dir}"
repo_dir: "{repo_dir}"
poll_interval_seconds: 15
sys_info_enabled: false
portal:
  name: "Portal V2"
  cache_remote_logos: false
repositories:
  - name: "alpha"
    git: "https://example.test/org/alpha.git"
    revision: "main"
    docs: "docs"
  - name: "beta"
    git: "https://example.test/org/beta.git"
    revision: "v2"
    docs: "docs"
  - name: "gamma"
    git: "https://example.test/org/gamma.git"
    revision: "main"
    docs: "docs"
""",
            )
            updated, fp2, digest2, sys_info2, trigger = runner.maybe_reload_config(
                cfg_path,
                current,
                fp,
                digest,
                started_at=started_at,
                started_monotonic=0.0,
                sys_info_base=sys_info,
            )

            self.assertTrue(trigger)
            self.assertNotEqual(fp, fp2)
            self.assertNotEqual(digest, digest2)
            self.assertEqual(updated["poll_interval"], 15)
            self.assertIsNone(sys_info2)
            self.assertFalse((site_dir / "_sys" / "info").exists())

            portal_data = json.loads((site_dir / "portal.json").read_text(encoding="utf-8"))
            self.assertEqual(portal_data["portal"]["name"], "Portal V2")

            # Unchanged alpha keeps last_built; changed beta invalidated; beta & gamma queued
            self.assertEqual(runner.last_built.get("alpha"), "sha-alpha")
            self.assertNotIn("beta", runner.last_built)
            self.assertIn("beta", runner._sweep_pending)
            self.assertIn("gamma", runner._sweep_pending)
            self.assertNotIn("alpha", runner._sweep_pending)

    def test_invalid_config_reload_is_ignored_and_preserves_running_config(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo_dir = root / "repos"
            site_dir = root / "sites"
            repo_dir.mkdir()
            site_dir.mkdir()
            cfg_path = root / "wiki.yaml"
            self._write_yaml(
                cfg_path,
                f"""
site_url: "https://portal.example.test"
site_dir: "{site_dir}"
repo_dir: "{repo_dir}"
portal:
  name: "Good Portal"
repositories: []
""",
            )
            fp = runner._config_fingerprint(cfg_path)
            current, digest = runner.load_runtime_config(cfg_path)
            started_at = runner.datetime.now(runner.timezone.utc)

            # Corrupt YAML
            self._write_yaml(cfg_path, "site_url: [broken yaml\n")
            kept, fp_bad, digest_bad, _, trigger = runner.maybe_reload_config(
                cfg_path,
                current,
                fp,
                digest,
                started_at=started_at,
                started_monotonic=0.0,
                sys_info_base=None,
            )
            self.assertFalse(trigger)
            self.assertIs(kept, current)
            self.assertEqual(digest_bad, digest)
            self.assertNotEqual(fp_bad, fp)

            # Invalid boolean poll_interval_seconds
            self._write_yaml(
                cfg_path,
                f"""
site_url: "https://portal.example.test"
site_dir: "{site_dir}"
repo_dir: "{repo_dir}"
poll_interval_seconds: true
repositories: []
""",
            )
            kept2, _, digest_bad2, _, trigger2 = runner.maybe_reload_config(
                cfg_path,
                kept,
                fp_bad,
                digest_bad,
                started_at=started_at,
                started_monotonic=0.0,
                sys_info_base=None,
            )
            self.assertFalse(trigger2)
            self.assertIs(kept2, current)
            self.assertEqual(digest_bad2, digest)

    def test_hot_reload_detects_symlink_swap_and_keeps_immutable_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo_dir = root / "repos"
            site_dir = root / "sites"
            repo_dir.mkdir()
            site_dir.mkdir()

            v1 = root / "v1.yaml"
            v2 = root / "v2.yaml"
            v1.write_text(
                f'site_url: "https://a.test"\nsite_dir: "{site_dir}"\nrepo_dir: "{repo_dir}"\nportal:\n  name: "V1"\n  cache_remote_logos: false\n',
                encoding="utf-8",
            )
            v2.write_text(
                f'site_url: "https://a.test"\nsite_dir: "{root / "other-sites"}"\nrepo_dir: "{root / "other-repos"}"\nportal:\n  name: "V2"\n  cache_remote_logos: false\n',
                encoding="utf-8",
            )

            link = root / "wiki.yaml"
            link.symlink_to(v1)
            fp = runner._config_fingerprint(link)
            current, digest = runner.load_runtime_config(link)
            started_at = runner.datetime.now(runner.timezone.utc)

            # Simulate Kubernetes ConfigMap atomic symlink swap
            tmp_link = root / "wiki.yaml.new"
            tmp_link.symlink_to(v2)
            os.replace(tmp_link, link)

            updated, _, _, _, _ = runner.maybe_reload_config(
                link,
                current,
                fp,
                digest,
                started_at=started_at,
                started_monotonic=0.0,
                sys_info_base=None,
            )
            self.assertEqual(updated["site_dir"], site_dir)
            self.assertEqual(updated["repo_dir"], repo_dir)
            portal_data = json.loads((site_dir / "portal.json").read_text(encoding="utf-8"))
            self.assertEqual(portal_data["portal"]["name"], "V2")


if __name__ == "__main__":
    unittest.main()

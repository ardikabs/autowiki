"""Live Nginx config and HTTP route verification run inside the built container."""

import gzip
import http.client
import json
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, "/app")
import runner  # noqa: E402


def _request(
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=5)
    try:
        header_names = {k.lower() for k in (headers or {})}
        conn.putrequest(
            method,
            path,
            skip_host="host" in header_names,
            skip_accept_encoding="accept-encoding" in header_names,
        )
        for key, value in (headers or {}).items():
            conn.putheader(key, value)
        conn.endheaders()
        resp = conn.getresponse()
        body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, body
    finally:
        conn.close()


def _wait_ready(timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, _, _ = _request("GET", "/_sys/healthz")
            if status == 200:
                return
        except OSError:
            pass
        time.sleep(0.05)
    raise RuntimeError("Nginx did not become ready on 127.0.0.1:8080")


def main() -> None:
    check = subprocess.run(["nginx", "-t"], capture_output=True, text=True, check=False)
    assert check.returncode == 0, f"nginx -t failed:\n{check.stdout}\n{check.stderr}"

    site_dir = Path("/srv/docs")
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "index.html").write_text("<html><body>portal</body></html>", encoding="utf-8")
    (site_dir / "404.html").write_text("<html><body>404</body></html>", encoding="utf-8")
    (site_dir / "favicon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    (site_dir / "portal.json").write_text('{"portal":{},"services":[]}', encoding="utf-8")
    (site_dir / "catalog.json").write_text("[]", encoding="utf-8")

    merlin_dir = site_dir / "merlin"
    merlin_dir.mkdir(parents=True, exist_ok=True)
    large_html = "<html><body>" + ("autowiki documentation content " * 100) + "</body></html>"
    (merlin_dir / "index.html").write_text(large_html, encoding="utf-8")

    assets_dir = site_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    (assets_dir / "logo.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")

    cache_dir = site_dir / "_cache" / "logos"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "sample.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    (cache_dir / ".sample.json").write_text('{"url":"https://example.test/a.svg"}', encoding="utf-8")

    runner.write_system_info({}, site_dir)

    proc = subprocess.Popen(["nginx", "-g", "daemon off;"])
    try:
        _wait_ready()

        # 1. Dedicated health endpoint
        status, headers, body = _request("GET", "/_sys/healthz")
        assert status == 200, status
        assert body == b"ok\n", body
        assert headers.get("cache-control") == "no-store", headers
        assert headers.get("content-type", "").startswith("text/plain"), headers

        # 2. Relative trailing-slash redirect (must not leak http:// or :8080)
        status, headers, _ = _request("GET", "/merlin", {"Host": "docs.example.com"})
        assert status == 301, status
        assert headers.get("location") == "/merlin/", headers

        # 3. Gzip compression on static HTML > 1 KiB
        status, headers, body = _request(
            "GET", "/merlin/", {"Accept-Encoding": "gzip"}
        )
        assert status == 200, status
        assert headers.get("content-encoding") == "gzip", headers
        assert gzip.decompress(body).decode("utf-8") == large_html

        # 4. /_sys/info enabled and other /_sys paths blocked
        status, headers, body = _request("GET", "/_sys/info")
        assert status == 200, status
        assert headers.get("content-type", "").startswith("application/json"), headers
        assert headers.get("cache-control") == "no-store", headers
        info = json.loads(body.decode("utf-8"))
        assert info["runtime"]["nginx"] != "unknown", info
        assert info["runtime"]["git"] != "unknown", info
        assert info["packages"]["mkdocs"] != "unknown", info
        assert info["packages"]["pyyaml"] != "unknown", info
        assert info["system"]["kernel"] != "unknown", info

        for blocked in ("/_sys", "/_sys/", "/_sys/other"):
            status, _, _ = _request("GET", blocked)
            assert status == 404, (blocked, status)

        # Disabling sys_info_enabled removes /_sys/info -> 404
        runner.write_system_info({"sys_info_enabled": False}, site_dir)
        status, _, _ = _request("GET", "/_sys/info")
        assert status == 404, status

        # 5. Browser caching with no-cache + 304 revalidation on /assets/ and /_cache/
        for path, expect_csp in (
            ("/assets/logo.svg", False),
            ("/_cache/logos/sample.svg", True),
            ("/favicon.svg", False),
        ):
            status, headers, _ = _request("GET", path)
            assert status == 200, (path, status)
            assert headers.get("cache-control") == "no-cache", (path, headers)
            etag = headers.get("etag")
            assert etag, (path, headers)
            if expect_csp:
                csp = headers.get("content-security-policy", "")
                assert "sandbox" in csp and "default-src 'none'" in csp, (path, csp)

            status_304, _, body_304 = _request("GET", path, {"If-None-Match": etag})
            assert status_304 == 304, (path, status_304)
            assert body_304 == b"", (path, body_304)

        # 6. Dotfile protection (including inside /_cache/)
        status, _, _ = _request("GET", "/_cache/logos/.sample.json")
        assert status == 404, status

        # 7. Metadata JSON endpoints are no-store
        for path in ("/portal.json", "/catalog.json"):
            status, headers, _ = _request("GET", path)
            assert status == 200, (path, status)
            assert headers.get("cache-control") == "no-store", (path, headers)

        # 8. Custom 404, path traversal rejection, and method restriction
        status, headers, _ = _request("GET", "/does-not-exist")
        assert status == 404, status
        assert headers.get("cache-control") == "no-store", headers

        status, _, _ = _request("GET", "/../../../../etc/passwd")
        assert status == 400, status

        status, _, _ = _request("POST", "/")
        assert status == 405, status

        print("All live Nginx container checks passed.")
    finally:
        proc.send_signal(signal.SIGQUIT)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    main()

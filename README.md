<p align="center">
  <img src="assets/logo.svg" alt="autowiki logo" width="72" height="72" />
</p>

<h1 align="center">autowiki</h1>

<p align="center">
  Git-backed documentation and configurable service portal built from one YAML file.
</p>

autowiki turns a YAML config into a portable "X Portal" (for example, **Developer Portal** or **Platform Portal**). It builds MkDocs and plain HTML documentation sites from Git repositories, lists your services in a launcher showcase, and lets you customize the portal name, logo, colors, and copy from configuration.

## What it does

- Builds MkDocs documentation sites from multiple independent Git repositories.
- Publishes plain HTML or pre-built static sites (such as Hugo) directly without rebuilding.
- Displays a configurable **Services** showcase (logo, name, short description, and target URL) so users can discover and open apps from one portal.
- Customizes portal branding at runtime via `portal.json`: title (`prefix`/`suffix` or `name`), logo image or monogram, `theme_color`, `background_color`, hero text, section labels, and footer text.
- Searches and filters across both services and documentation (`All`, `Services`, `Documentation`) from the landing page.
- Injects a floating portal-return pill (`autowiki-nav.js`) into built sites that inherits the configured portal name, logo, and accent color.
- Synchronizes configured refs with shallow Git fetches and builds repositories concurrently with locking, timeouts, and graceful shutdown.

## How it works

1. The runner reads `/etc/wiki.yaml` and writes `{site_dir}/portal.json` with validated branding settings and service entries.
2. It deduplicates repository entries (first valid entry wins for repeated names or equivalent Git remotes) and writes `{site_dir}/catalog.json`.
3. Up to `max_concurrent_builds` isolated worker processes sync their repositories and build changed revisions.
4. A worker's checkout and remote locks stay held until that worker exits; timed-out workers and their process groups are terminated before locks are released.
5. Nginx serves the landing page at `/`, runtime metadata at `/portal.json` and `/catalog.json`, health checks at `/_sys/healthz`, system version info at `/_sys/info` (when enabled), and documentation sites at `/{name}/`.
6. Changes to `/etc/wiki.yaml` (including Kubernetes ConfigMap symlink swaps) are hot-reloaded automatically every few seconds without restarting Nginx; invalid edits are logged and ignored so the last valid configuration keeps serving. Changing `site_dir` or `repo_dir` still requires a restart.

## Configuration

Mount a YAML file at `/etc/wiki.yaml`:

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `site_url` | string | Required | Public base URL used by MkDocs when building each site. |
| `site_dir` | path | Required | Output directory for the landing page, `portal.json`, `catalog.json`, and generated sites. |
| `repo_dir` | path | Required | Parent directory for repository checkouts. |
| `poll_interval_seconds` | number | `60` | Time between checks for updated Git revisions. |
| `build_timeout_seconds` | number | `600` | Maximum lifetime of a repository sync/build worker. |
| `max_concurrent_builds` | integer | `4` | Maximum number of repository workers running at once. |
| `lock_dir` | path | `{repo_dir}/.autowiki-locks` | Directory for shared checkout/remote and pip-install locks. |
| `sys_info_enabled` | boolean | `true` | Exposes build (`version`, `commit`, `build_time`), process (`started_at`, `uptime`, `uptime_seconds`), runtime (`nginx`, `python`, `git`), package (`mkdocs`, `pyyaml`), and system (`os`, `distro`, `kernel`, `arch`) metadata as JSON at `/_sys/info`. Set to `false` to return `404`. |
| `portal` | mapping | autowiki defaults | Optional branding, theme colors, logo, and landing-page copy. |
| `services` | list | `[]` | Optional list of services/apps to display in the showcase launcher. |
| `repositories` | list | `[]` | Repository configurations to publish. |

### `portal` customization

All fields under `portal:` are optional:

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `name` | string | `"autowiki"` | Full portal title used in the page title, header, 404 page, and nav pill. |
| `prefix` | string | `"auto"` | Optional first part of the header wordmark rendered in `theme_color`. |
| `suffix` | string | `"wiki"` | Optional second part of the header wordmark rendered in ink color. |
| `logo_url` | string | `""` | Optional full `http(s)` URL (cached locally under `{site_dir}/_cache/logos/` when `cache_remote_logos` is enabled), path **relative to `site_dir`** (e.g. `/assets/logo.svg` or `assets/logo.svg`), or **absolute local filesystem path** outside `site_dir` (e.g. `/etc/logos/portal.svg`; copied into `{site_dir}/assets/` on startup). Scaled proportionally (`object-fit: contain`); falls back to `logo_mark` and the default SVG favicon if loading fails. |
| `cache_remote_logos` | boolean | `true` | Caches remote `http(s)` portal and service logos into `{site_dir}/_cache/logos/` and revalidates them on startup and each poll via `ETag`/`Last-Modified`. Nginx serves `/_cache/`, `/assets/`, and `/favicon.svg` with `Cache-Control: no-cache` so browsers cache locally and hot-reload when origin content changes. |
| `logo_mark` | string | First char of `prefix`/`name` | Fallback 1-2 character monogram when `logo_url` is unset. |
| `theme_color` | hex color | `"#315fce"` | Primary accent color (`#RGB` or `#RRGGBB`). |
| `background_color` | hex color | `"#f5f3ed"` | Light mode canvas background color (`#RGB` or `#RRGGBB`). |
| `dark_background_color` | hex color | `"#161816"` | Dark mode canvas background color (`#RGB` or `#RRGGBB`). |
| `ink_color` | hex color | `"#22251f"` | Light mode primary text color (`#RGB` or `#RRGGBB`). |
| `card_color` | hex color | `"#fffefa"` | Light mode card/tile surface color (`#RGB` or `#RRGGBB`). |
| `default_theme` | string | `"light"` | Default color mode before a user toggles it: `light`, `dark`, or `system`. |
| `assets_dir` | path | Unset | Optional directory of local image assets copied to `{site_dir}/assets/` on startup for offline logos. |
| `tagline` | string | `"Your engineering wiki, automatically built from Git."` | Main hero heading. |
| `tagline_accent` | string | `"automatically built from Git."` | Optional phrase inside `tagline` highlighted in `theme_color` (softened in dark mode). Ignored when custom `tagline` is set without `tagline_accent`. |
| `description` | string | `"One home for your team's documentation. autowiki keeps it current from the repositories you already work in, so the knowledge is ready when you need it."` | Hero summary text and HTML meta description. |
| `top_note` | string | `"GIT-SOURCED · ALWAYS REBUILDING"` | Optional right-hand header note (hidden when empty). |
| `services_title` | string | `"Services"` | Heading and filter button label for the services section. |
| `docs_title` | string | `"Documentation library"` | Heading and filter button label for the documentation section. |
| `footer_text` | string | `"Source of truth: your Git repositories."` | Left-hand footer copy. |
| `footer_meta` | string | Uppercase `name` | Right-hand footer label. |
| `open_services_in_new_tab` | boolean | `true` | Opens cross-origin service URLs in a new tab with `noopener noreferrer`. |

### `services` showcase entries

Each entry under `services:` creates a launcher tile linking directly to its target URL:

| Key | Type | Description |
| --- | --- | --- |
| `name` | string | Unique identifier for the service (falls back to `label`). |
| `label` | string | Display name shown on the tile (falls back to `name`). |
| `url` | string | Required target URL (`http://`, `https://`, or a path starting with `/` resolved against `site_url` as `{site_url}{url}`). |
| `logo` | string | Optional full `http(s)` URL (e.g. `https://domain.com/icon.svg`, `https://domain.com/favicon.ico`; cached locally under `{site_dir}/_cache/logos/` when `portal.cache_remote_logos` is enabled and revalidated via `ETag`/`Last-Modified`), path **relative to `site_dir`** (e.g. `/assets/grafana.svg` or `assets/grafana.svg`), or **absolute local filesystem path** outside `site_dir` (e.g. `/etc/logos/grafana.svg`; copied into `{site_dir}/assets/` on startup). Scaled proportionally inside a `42 × 42 px` box (`object-fit: contain`); falls back to service initials if omitted or if loading fails. |
| `description` | string | Optional short description shown on the tile. |
| `category` | string | Optional group heading (when any service sets `category`, tiles are grouped under category headings) and searchable keyword. |

Entries with missing or unsafe URLs (such as `javascript:`) are skipped with a warning. Authentication and authorization remain the responsibility of each target service.

### `repositories` entries

| Key | Type | Description |
| --- | --- | --- |
| `name` | string | Unique site ID; used as the URL path and output folder. Must be a direct child name (no path separators). |
| `git` | string | Git remote URL. Equivalent common HTTPS and SSH forms are treated as the same source. |
| `revision` | string | Branch, tag, or ref to fetch, such as `main` or `refs/heads/release`. |
| `docs` | string | Path inside the checkout to the MkDocs project directory/config file, or to a pre-built static HTML directory. |
| `mode` | string | Build mode: `auto` (default), `mkdocs`, or `static`. |
| `label` | string | Optional human-friendly title shown on the documentation card. Falls back to `name`. |
| `description` | string | Optional short summary shown on the landing page. Falls back to `Documentation maintained from {name}.` |

### Example: Developer Portal

```yaml
site_url: "https://portal.example.com"
site_dir: "/srv/docs"
repo_dir: "/repos"

portal:
  name: "Developer Portal"
  prefix: "Developer"
  suffix: "Portal"
  logo_mark: "D"
  theme_color: "#0f766e"
  tagline: "Developer Portal"
  description: "Services and technical docs maintained by Platform Engineering."
  top_note: "INTERNAL PLATFORM"

services:
  - name: "grafana"
    label: "Grafana"
    url: "https://grafana.example.com"
    logo: "https://grafana.example.com/public/img/grafana_icon.svg"
    description: "Dashboards, metrics, and alerts."

  - name: "api-explorer"
    label: "API Explorer"
    url: "/api-explorer/"
    description: "Interactive OpenAPI reference hosted on this portal."

repositories:
  - name: "platform"
    label: "Platform Handbook"
    git: "https://github.com/example/platform.git"
    revision: "main"
    docs: "docs"
    description: "Architecture, operations, and onboarding guides."

  - name: "website"
    git: "https://github.com/example/website.git"
    revision: "main"
    docs: "docs/website"
    mode: "static"
```

For static sites, only browser-safe extensions are published; dotfiles and executables are skipped. autowiki does not rewrite absolute asset URLs.

## Run with Docker

Build the image:

```bash
docker build -t autowiki:latest .
```

Start the portal with persistent repository and site directories:

```bash
docker run -d \
  --name autowiki \
  -p 8080:8080 \
  -v "$(pwd)/config.yaml:/etc/wiki.yaml:ro" \
  -v autowiki-repos:/repos \
  -v autowiki-docs:/srv/docs \
  autowiki:latest
```

Open `http://localhost:8080/` for the landing page. Published sites are available at `http://localhost:8080/{name}/`.

## Local development

Requirements: Python 3.12+, Git, and Nginx.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config.example.yaml config.yaml
```

Edit `config.yaml`, then run the service with your local config path:

```bash
CONFIG_PATH=./config.yaml python lib/runner.py
```

The runner copies `site/index.html`, `site/404.html`, and `site/favicon.svg` to `site_dir` only when those files do not already exist, so custom templates keep working. It always writes `portal.json`, `catalog.json`, and `autowiki-nav.js` on startup.

## Project structure

```text
autowiki/
├── conf/nginx.conf       # Nginx routes for landing page, metadata JSON, and generated sites
├── lib/runner.py         # Repository syncing, builds, portal/service config, and supervision
├── site/index.html       # Configurable landing page with services showcase and docs library
├── site/404.html         # Brand-aware 404 page
├── site/autowiki-nav.js  # Floating portal-return pill injected into built sites
├── config.example.yaml   # Example runner, branding, and services configuration
├── Dockerfile
└── requirements.txt
```

# PiKaraoke Codebase Document

> 📁 This document is a project overview. Modules with complex directory structures have been split into independent sub-documents — see section notes for details.

## 1. Tech Stack

- **Python >=3.10** (from pyproject.toml `requires-python`)
- **Package manager / Build backend**: uv + hatchling (from pyproject.toml `[build-system]`)
- **Core framework**: Flask >=3.1.3,<4 + flask-socketio >=5.6.1 + gevent >=24.11.1 (from pyproject.toml `dependencies`)
- **Audio**: sounddevice >=0.5.0 (non-Linux only, from pyproject.toml `dependencies`)
- **Media tooling**: ffmpeg-python, yt-dlp[default] (from pyproject.toml `dependencies`)
- **Testing**: pytest >=9.0.2 (Python), Vitest 5.0.5 (JavaScript, from package.json `devDependencies`)
- **Lint / Formatting**: pre-commit >=4.5.0 with Black/isort/pycln/pylint/mdformat (from pyproject.toml `[dependency-groups]` and code_quality/.pre-commit-config.yaml)

## 2. Project Directory Structure

```
D:\Projects\home-karaoke-system\
├── pikaraoke/                  # Main application package: app entry (app.py, cli.py, karaoke.py) and web app
│   ├── lib/                    # Core business logic: queue/song/singer managers, phone-mic streaming (phone_mic_manager, phone_mic_mixer), SSL cert generation (ssl_cert), browser kiosk, args, events, preferences
│   ├── routes/                 # Flask route blueprints: web pages (home, queue, search, files, singers, sessions, settings, splash) and REST/Socket.IO APIs (queue_api, sessions_api, socket_events, stream)
│   ├── static/                 # Static assets: Bulma CSS, first-party JS under js/, fonts, icons, sounds, music — do NOT expand
│   ├── templates/              # Jinja2 HTML templates for all pages plus partials/ — do NOT expand
│   └── translations/           # Flask-Babel compiled translation catalogs — do NOT expand
├── tests/
│   ├── unit/                   # pytest unit tests covering lib, routes, and managers with mocked external I/O
│   └── js/                     # vitest unit tests for first-party static JS (phone-mic, splash)
├── code_quality/               # pre-commit config, pylintrc, and lint tool settings
├── docs/                       # README.md, development.md, LICENSE
├── scripts/                    # helper scripts
├── build_scripts/              # packaging/build scripts
├── .github/workflows/          # CI: Python tests via uv, JS tests via vitest, pre-commit code quality
├── pyproject.toml              # project metadata, dependencies, entry point pikaraoke = pikaraoke.cli:main
└── package.json                # JS test harness only (vitest), not part of the Python package
```

## 3. Dev Commands (Core)

### Build Commands
```bash
# Install package in editable mode (Source: pyproject.toml > [build-system] hatchling; docs/development.md)
uv sync
```

### Test Commands
```bash
# Python unit tests (Source: .github/workflows/ci.yml > Run tests: uv run pytest tests/ -v --cov=pikaraoke)
uv run pytest

# JavaScript unit tests (Source: package.json > scripts.test: vitest run; cross-verified with .github/workflows/ci.yml > js-unit-tests)
npm test

# Code quality / lint (Source: .github/workflows/ci.yml > Code Quality: pre-commit run --config code_quality/.pre-commit-config.yaml --all-files)
uv run pre-commit run --config code_quality/.pre-commit-config.yaml --all-files
```

### Run / Start Commands
```bash
# Launch the app (Source: pyproject.toml > [project.scripts]: pikaraoke = "pikaraoke.cli:main"; docs/README.md)
uv run pikaraoke
```

## 4. Dev Environment (Brief)

### Prerequisites

- Python >=3.10 (uv-managed virtualenv)
- uv
- Node.js 22+ (only for JS unit tests; vitest 5 dev-tooling floor, from .github/workflows/ci.yml)
- ffmpeg available on PATH for playback/transcoding

### Configuration Notes (Optional)

- CLI flags parsed in pikaraoke/lib/args.py (e.g. --enable-https, --enable-phone-mic, --headless, --port)
- gevent monkey-patching is applied in pikaraoke/app.py; blocking stdlib calls that must stay native are saved before patching
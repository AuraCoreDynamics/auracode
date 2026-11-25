# Domain Rule Pack: Python & Polyglot Packaging Integrity (`python-and-polyglot-packaging`)

> **Activated by `scoring.json` tags:** `packaging`, `multi-repo`, `new-dependency`, `schema-change`

## 1. Core Invariants
1. **Verified Build Manifest Existence:** Every repository declared as a package dependency (`pip` / `uv` / `ProjectReference`) must have a valid `pyproject.toml` or `*.csproj` on disk (or an explicit task creating one in an upstream wave before any consumer installs it).
2. **Distribution Name vs. Import Namespace Locking:** When extracting an existing SDK into a new repository directory (e.g., directory `service-sdk-py` providing `import service_sdk`), explicitly lock both `[project] name = "service-sdk"` and `[tool.setuptools.packages.find]` in `pyproject.toml`, preserve all required runtime dependencies (`cryptography`, `httpx`, `pydantic`), and strip stale `__pycache__`/`*.pyc` artifacts during extraction.
3. **Wheel Data Inclusion (`importlib.resources`):** Never place runtime-loaded `.json` schemas, `.openapi.json` specs, `.sql` migrations, or UI static assets at the repository root outside the Python package directory—`setuptools` / `pip wheel` will silently omit them from `.whl` builds while passing editable (`pip install -e .`) tests! Place all data directories *inside* `<package_root>/`, configure `[tool.setuptools.package-data]`, load via `importlib.resources.files()`, and verify with an **isolated non-editable `.whl` smoke test** (`pip wheel --no-deps` -> install `.whl` in a clean venv with editable links uninstalled -> verify `get_schema_path()` resolves on disk).
4. **Offline Wheelhouse & Test Runner Isolation:**
   - Support `--no-index --find-links <wheelhouse>` in virtual environment seeders for air-gapped bundle installation.
   - Run `pytest` with `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` or `-p no:napari` to prevent global workstation plugins from polluting test collection.


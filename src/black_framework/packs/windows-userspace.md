# Domain Rule Pack: Unprivileged Windows & Cross-OS User-Space Runtime (`windows-userspace`)

> **Activated by `scoring.json` tags:** `windows-userspace`, `process-invocation`

## 1. Core Invariants
1. **Unprivileged Directory Indirection (Never `os.symlink` or Private `_winapi`):**
   - On Windows, `os.symlink()` / `Path.symlink_to()` fails with `OSError: [WinError 1314] A required privilege is not held by the client` unless the user has Administrator rights or Developer Mode enabled—violating user-space zero-admin guarantees.
   - Private CPython internals (`_winapi.CreateJunction`) must not be called directly, and NTFS junctions cannot span across remote SMB/UNC shares.
   - **Required Two-Tier Pattern:** Use an explicit `active_version.json` manifest pointer for all SMB/shared paths and internal `AppPaths` resolution; when an OS-level `current/` directory alias is required on a local NTFS volume (e.g., for stable `PATH` launcher shims), create an NTFS directory junction via public stdlib `subprocess.run(["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)], check=True)`.
2. **Orphan-Proof Process Tree Supervision:**
   - Bind spawned child worker trees to a **Win32 Job Object** configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` on Windows, and `start_new_session=True` + `os.killpg()` on POSIX, ensuring child processes never survive supervisor exit or crash.
3. **Windows Python Discovery & DLL Path Hygiene:**
   - Filter out 0-byte Windows Store `Microsoft\WindowsApps\python*.exe` App Execution Alias reparse stubs before probing.
   - Preserve `{env_prefix}/Library/bin` and `{env_prefix}/DLLs` on `PATH` when probing Conda/Mamba/Pixi/OSGeo4W environments on Windows so `sqlite3` and `ssl` C-extensions load cleanly.
4. **Concurrent HTTP Server Substrate:**
   - When using Python stdlib `http.server` for local IPC or UI daemons, always use `ThreadingHTTPServer` with `protocol_version = "HTTP/1.1"` and explicit `Content-Length` headers so concurrent `httpx` keep-alive pools never hang or head-of-line block.


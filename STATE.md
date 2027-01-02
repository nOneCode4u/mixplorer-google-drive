# Workflow State

<!-- STATE: Error -->

| Key | Value |
|-----|-------|
| **Last Updated** | 2027-01-02 12:46:11 UTC |
| **Last Status**  | mixplorer.com stable fetch failure |
| **Details**      | Failed to fetch https://mixplorer.com/latest/index.json?_t=1798893701 after 3 attempts: HTTPSConnectionPool(host='mixplorer.com', port=443): Max retries exceeded with url: /latest/index.json?_t=1798893701 (Caused by NewConnectionError("HTTPSConnection(host='mixplorer.com', port=443): Failed to establish a new connection: [Errno 101] Network is unreachable")) |

---

## Control Reference

### Resume After Pause
1. Resolve the open GitHub Issue that describes the problem.
2. If version extraction failed, fill in `MANUAL_VERSIONS.md`.
3. Change **`Paused`** → **`Resumed`** in the HTML comment above (line 3).
4. The next scheduled run will execute, then auto-reset to `Running`.

### Force a Manual Run
Go to **Actions → Daily APK Update Check → Run workflow**.

### State Definitions
| State | Meaning |
|-------|---------|
| `Running`  | Normal — scheduled runs active |
| `Paused`   | Manual intervention required — see linked Issue |
| `Resumed`  | Will execute once, then auto-reset to `Running` |
| `Error`    | Critical failure — inspect Actions logs |

# Troubleshooting

## A project appears but says "No conversations"

Run a dry-run first:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\scripts\Start-Codex-With-Nas-Sync.ps1 `
  -NoLaunch -KeepExistingCodex -DryRun
```

Look for:

```text
global_manifest_candidates
thread_hints_added_or_changed
jsonl_session_meta_updates
errors
```

If `errors` is empty but the UI still looks stale, fully close Codex and start again through `Start-Codex-With-Nas-Sync.bat`.

## Many empty projects appear

These are usually Codex temporary projectless directories. They look like:

```text
C:\Users\<User>\Documents\Codex\YYYY-MM-DD\<slug>
```

The sanitizer should clear them automatically. In logs, look for:

```text
cleared_codex_projectless_documents
removed_saved_roots
removed_project_order_roots
```

## Updates do not appear on the other computer

Check the source computer's latest:

```text
payload\machine-archives\<machine-key>\machine-sync.json
```

The `exported_at` value should update after Codex closes. Then wait for your file sync tool to finish before starting Codex on the other computer.

## Codex starts before import finishes

Always launch Codex through `Start-Codex-With-Nas-Sync.bat`. Starting Codex directly bypasses the startup import.

## Is auth data copied?

No. This project does not copy `auth.json` and does not sync login state.

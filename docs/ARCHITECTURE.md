# Architecture

The sync flow uses two layers.

## Layer 1: session archive

The archive command scans:

```text
%USERPROFILE%\.codex\sessions
%USERPROFILE%\.codex\archived_sessions
```

It copies JSONL files into:

```text
payload\machine-archives\<machine-key>\codex-home
```

and writes `archive-manifest.json` with:

- session id
- active/archived state
- first/latest timestamps
- sha256
- source cwd
- inferred title
- desktop title metadata

## Layer 2: desktop-visible index repair

The import command updates the target computer's Desktop-visible state:

- `session_index.jsonl`
- `state_5.sqlite`
- `.codex-global-state.json`
- JSONL `session_meta.cwd`

It also remaps project roots from the source computer to the target computer.

## Empty project cleanup

Codex Desktop may create temporary directories for conversations that are not associated with a real project:

```text
C:\Users\<User>\Documents\Codex\YYYY-MM-DD\<slug>
```

These are treated as projectless conversations. The sanitizer clears their cwd and removes them from project lists so the sidebar does not show empty projects.

## Conflict behavior

If source and target sessions have the same latest timestamp but different hashes, the importer skips content replacement by default. This avoids replacing a local conversation with an ambiguous remote payload.

Use `--replace-same-time-different-hash` only when you intentionally want the source archive to win.

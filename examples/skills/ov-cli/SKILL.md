---
name: ov-cli
description: "Use the OpenViking CLI (`ov`) first for Compile configs, run history and changed files, Privacy field references and credentials, Watch subscriptions, shared resource permissions (ACL) and service status. Also use for CLI questions and operations missing from the host. Prefer existing MCP tools for ordinary search, files, memory and task tracking."
---

# OpenViking CLI

Look for the host's command runner or shell to run `ov` with the configured identity. OpenViking's `find_mcp_tools` only searches registered external tools. Keep API keys and environment values out of commands, logs and chat. Use `ov -o json ...` for structured output. Never switch identities to work around a denial.

Run documented commands directly when inputs are clear. For an unknown flag or a syntax error, check the most specific help available, e.g. `ov snapshot log --help`. Use `ov --help` to discover other command groups.

## Task guides

Open only the relevant guide for details. Paths are relative to this file.

- [Compile](references/compile.md) — inspect a saved job with `ov compile get <name>`. To see what changed in a run, use `ov compile runs list <name>` then `ov compile runs outputs <name> <task-id>`. See the guide before creating, updating or starting jobs.
- [Privacy](references/privacy.md) — list targets with `ov privacy list <category>`. For a field reference use `ov privacy reference <category> <target-key> <field>` without resolving its value. Never open `current.json`. See the guide for field lookups, updates and credential use.
- [ACL](references/acl.md) — inspect shared resource permissions with `ov acl get <uri>`. Use `ov acl` to change permissions without writing file content.
- **Asynchronous tasks** — use `ov task list` to find a task ID and `ov task status <task-id>` to check progress. If the user requests cancellation, run `ov task cancel <task-id>` and check the status again. A task marked `cancelling` is still stopping.
- **Watch** — list automatic refresh subscriptions with `ov task watch ls`. Use `ov task watch pause <task-or-uri>` to suspend updates or `ov task watch rm <task-or-uri>` to cancel a subscription. Both keep the resource.
- **Service status** — run `ov -o json system status` and report whether the service is initialized.

## Content pattern search

For a content pattern, start by listing matching files with
`ov grep "pattern" --uri viking://resources -l -n 20`.
`-l` / `--files-with-matches` returns each matching file URI once and makes
`-n` count files. Human output prints one URI per line; use
`ov -o json grep "pattern" --uri viking://resources -l -n 20` to retain
`files`, `count`, `files_scanned`, and truncation or index notices.
File mode omits matching lines, context, and tag display; URI and tag filters
still apply.

Then inspect matching lines in a selected file with
`ov grep "pattern" --uri <file-uri> -b 2 -a 2`, or read it with
`ov read <file-uri>`. `-b` and `-a` request context before and after each hit.
Add `--strict` when direct filesystem scanning is needed; file mode otherwise
keeps the normal grep engine selection. A capped or index-based result may be
incomplete, so narrow the URI or inspect a promising file before concluding
that content is absent.

If the host exposes MCP `grep` with `files_with_matches`, prefer that tool for
ordinary content search. Set `files_with_matches=true` to discover file URIs
and use the usual grep or read tool to inspect content. MCP searches multiple
patterns with a separate `node_limit` for each, counting files in file mode.

---
name: sibyl-memory
description: Use Sibyl Memory to keep long-term context across sessions. Recall what is already known before starting work, save durable facts, decisions and project state as they happen, and keep entries current instead of duplicating them. Use when the user says remember this, what do you know about, pick up where we left off, save this for later, or starts work on a project, person or topic that may already be in memory.
---

# Sibyl Memory

Sibyl Memory is the user's long-term memory, shared across sessions and agents. The `sibyl-memory` MCP server provides the tools below.

## Start of a task

1. `memory_search` with the project, person or topic name before doing anything else. Read what comes back.
2. If a result is relevant, `memory_recall` it by `category` and `name` for the full entry.
3. Say briefly what you found, then work from it. Do not ask the user to repeat context that memory already holds.

## While working

- Save durable facts with `memory_remember` (`category`, `name`, `body`). Good categories: `projects`, `people`, `decisions`, `preferences`, `references`.
- `memory_remember` is idempotent on (category, name). Update the existing entry with the new state instead of creating a near-duplicate under a new name.
- Record things that happened (a release, a decision, a fix) with `memory_record_event`.
- Connect related entries with `memory_link` (for example a person to a project), and walk them with `memory_neighbors`.
- Long documents go in `memory_set_reference`; read them back in pages with `memory_get_reference`.

## What not to save

- Secrets, keys, passwords or tokens. Never store a value. Keys live in a secret manager such as Doppler; store only the key's name and where it lives. Anything credential-shaped that does get stored is masked on every read.
- Chatter, guesses or anything the user has not confirmed.
- Content the user asked you to forget. Use `memory_forget` when they ask.
- If the user pasted a key by mistake: it is already masked on every read. `memory_forget` archives an entry (it stays on disk). Erasing from disk is a delete, then `sibyl memory compact` in a terminal; `memory_delete_reference` deletes a reference.

## If a tool answers ACCOUNT_REQUIRED

The account is not activated on this machine yet. Tell the user to run, in a terminal:

```bash
curl -fsSL https://sibyllabs.org/install | sh -s -- --no-setup   # the plugin already adds the MCP server
sibyl init      # free account
sibyl doctor    # end-to-end check
```

Then retry the call.

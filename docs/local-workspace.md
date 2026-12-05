# Local workspace folders

You can see exactly where a project's files are made on your PC. You can also pick that folder, or give the team a folder of your own code to work on.

Code: `src/aicorp/workspace/local.py` (checks, records, the copy and the hand-back),
`src/aicorp/workspace/manager.py` (`run_root`, commit hook), `src/aicorp/api/folders.py`,
the prompt bar's **Options → Where it works** and the **Files** panel in the office.
Tests: `tests/test_local_workspace.py`, `tests/ui/files.test.mjs`.

## Three places a project can work

| Where it works | What you give | Where the agents write | How you get the work |
|---|---|---|---|
| **AI Corp's own folder** (default) | nothing | `<home>/workspaces/<run_id>` | the Files panel, or GitHub backup |
| **A new folder on my PC** | a parent folder | `<parent>/<project-slug>/` (a `-2`, `-3` … suffix if the name is taken) | the files appear there as the team writes them |
| **My existing code** | the top folder of your project | a copy of your folder's **last commit**, in `<home>/workspaces/<run_id>` | a branch `aicorp/<task>-<id>` in your repo, at run end or with **Hand back now** |

The folder is chosen when a project starts and stays fixed for that project (`<home>/folders/<run_id>.json`).
You can set a default parent folder (`PUT /api/folders/prefs`). The prompt bar fills it in when you pick "A new folder".

The git history of a run always lives in `<home>/git/<run_id>`, never in your folder. Agent code therefore cannot plant git hooks or config that your own git would run. A "new folder" project has no `.git` inside it.

## Two controls: deletes ask first, and dry run

Both are chosen when a project starts (prompt bar **Options**: "Ask me before the team deletes a file", "Dry run: show me the changes first…"; CLI `--allow-deletes`, `--dry-run`; API `folder.delete_policy` = `"approval"` | `"allow"`, `folder.dry_run`). Defaults come from `PUT /api/folders/prefs` (`delete_policy`, `dry_run_first`). Out of the box, deletes ask first and dry run is off. Projects in AI Corp's own folder are not affected.

**Deletes ask first** (`delete_policy: approval`). Any committed file the team removes is put back before the next commit, whether it went through a shell `rm` or anything else. The owner is asked (`workspace.delete_held`). The check runs before every commit, after every `run_shell` (the agent is told at once that the file stays) and before a repo push snapshot. The **Files** panel lists **Deletes waiting for you** with **Delete** / **Keep** for each file, plus "Delete all" / "Keep all". The Files button in the side menu shows how many are waiting. **Delete** removes the file and commits only that deletion, as `owner`. Requests are kept in `<home>/folders/<run_id>.deletes.jsonl` (append-only). A file that was never committed (made and removed in the same turn) needs no approval.

**Dry run** (`dry_run: true`). Nothing is written to your folder until you click **Apply**:
- *New folder:* the team works in a staging folder (`<home>/workspaces/<run_id>`). The panel shows the target `<parent>/<slug>`, **Planned changes** (click a file for its diff) and **Apply to my folder**. Apply creates the folder on first use and copies the committed work into it. Each later Apply copies what changed since the last one, deletions included (only approved deletions can be there). Event `workspace.applied`.
- *Existing code:* the branch is not handed back at run end. **Apply to my repo** hands it back (`workspace.handed_back`).

`GET /api/runs/{id}/planned` and `GET /api/runs/{id}/files/diff?path=` show what an apply would change. `POST /api/runs/{id}/apply` applies it, and `POST /api/runs/{id}/deletes` (`{"paths": [...] | null, "approve": bool}`) answers waiting deletes. From the terminal: `aicorp folder RUN_ID [--apply] [--approve-deletes [PATH ...]] [--keep-deletes [PATH ...]]`.

## Giving the folder

- **Office (and the desktop app):** use **Browse…** for the native "Select folder" dialog, or paste a path. The server checks the folder as you type and shows the result:
  - for a new folder: the full path that will be created;
  - for existing code: the file count, the detected stack and the git status.
  An existing folder needs a second click (**Confirm & start**).
- **CLI:** `aicorp run "goal" --folder PATH [--existing] [--init-git]`. It prints the resolved folder and its summary, then asks `Use this folder? [y/N]`. `--yes` skips the question.
- **API:** `POST /api/runs` with `"folder": {"mode": "new"|"existing", "path": "...", "init_git": false}`. A folder that cannot be used returns 400, and no run is created.

A folder is refused when it:
- does not exist, or is a file;
- is a whole drive, your home folder itself, or a folder that contains your home folder;
- is a system or credentials folder (`~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config/gh`, `~/.claude`, `~/AppData`, Windows and Program Files, `/etc`, `/usr` and others);
- overlaps AI Corp's own data folder;
- is not writable;
- (existing code only) is a subfolder of a bigger git repo. Give the repo's top folder.

`~` and relative paths are resolved to an absolute path, and that path is shown back to you.

## Existing code: what is and is not touched

- The team works on a **copy**: the last commit of your current branch, fetched into the run's own repo. Your working tree, your index, your checked-out branch and your uncommitted changes are never read or changed. The summary says how many changes stay behind.
- The work comes back by a plain `git fetch` *into* your repo, as `aicorp/<task>-<id>`. You review it, then merge it or delete it.
- **Not a git repo yet:** AI Corp runs `git init` and makes a snapshot commit only after you tick the box ("Let AI Corp run git init…") or pass `--init-git`. The same applies to a repo with no commits.
  The snapshot leaves out secrets: `.env*` (except `.env.example` and similar), `*.pem`, `*.key`, `id_rsa*`, `.npmrc`, `.pypirc`, `.netrc`, `*.p12`, `*.pfx`. It also leaves out `node_modules/`.
  Because the copy is made from commits, those files never reach the team.
- Every git command on your folder runs with hooks off, no fsmonitor, no submodule recursion and no global or system config. The one exception is your `core.autocrlf` when reading `git status`, so CRLF files are not counted as changed.

## Seeing where files are made

- **Files panel** (side menu → Files):
  - the absolute folder path, with **Open folder**, **Open in VS Code** and **Copy path** (opening only works when the server runs on this computer);
  - for existing code: your folder, the branch name, and **Hand back now**;
  - **Changes:** every file created, edited or deleted, newest first, with the agent who did it;
  - **Files:** the files now in the folder. Secret-named files are marked, and heavy folders such as `node_modules` are summarised rather than listed.
- **Activity feed:** one line per change, for example "Ada created todo.py".
- **On the floor:** a seated agent's desk shows a small tag with the file it last created or edited.

All of this comes from one new event, `workspace.changed`. It is emitted after every commit of a run's workspace, whoever made the change (`write_file` or a shell command). Its payload is the commit sha, `changes` (a list of `{action, path}`, at most 200), `total`, `root` and `by`. The actor is the agent whose name is on the commit, or `system`. A hand-back emits `workspace.handed_back` (branch, sha, source, base, reason). Both events are in the event log, so traces, replay and `aicorp trace` see them like any other event.

## Safety rules, and where this differs from the spec

| Spec rule | As built |
|---|---|
| File tools resolve paths against the root; `..` and escaping symlinks are blocked | Yes: unchanged `Workspace.resolve`. It now resolves against the chosen folder. |
| Existing folders work on a branch `aicorp/<task>`, never on your main branch | Stronger: they work on a copy, and only a branch is fetched back. Your checkout is never touched. |
| Not a repo: `git init` plus a snapshot, after confirmation | Yes (`init_git` / `--init-git`, and the checkbox in the office). |
| Ignore list: `.env`, secrets, `node_modules`, `.git` are never read into context or committed | Yes, for existing folders. In new and default folders, the existing tool rules apply: `.git` is blocked, secrets are flagged by the backup scanner. |
| Deletes require approval, or go to a `_to_delete/` folder | Yes, as approval (the default): a deleted committed file is put back until you click **Delete**. There is no `_to_delete/` folder: test runners would collect files in it, and the git history already keeps every version. `delete_policy: allow` turns the gate off. |
| Dry-run first | Yes (`dry_run`): a new folder is staged and written only by **Apply**; existing code is handed back only by **Apply**. The planned changes and per-file diffs are shown first. |
| Kill switch stops all writes | Yes: the existing kill switch. |
| Log every file tool call to Postgres and publish on Redis | Replaced by the event log (`workspace.changed`), read by the UI's live stream. There is no Redis. Postgres is used when it is the configured store. |
| Workspace root passed to the Tester; verified report records it | Yes: the tester and the report use the run's workspace, which is now the chosen folder. |
| Cloud mode (sandbox plus GitHub, sync through git) | Not built here. GitHub backup (docs/github-integration.md) already pushes the run's commits. |

Known limits:
- Agents' shell commands run in the folder on this computer, as with the default folder. A command can still reach outside the folder (there is no OS-level jail since Docker was removed). The path rules bind the file tools, not arbitrary programs.
- The folder dialog uses Python's Tk. Where Tk is not available, the office says so and you paste the path instead.

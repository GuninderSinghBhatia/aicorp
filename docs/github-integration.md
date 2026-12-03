# AI Corp: GitHub Integration

## Goal
Every project the corp receives gets its own GitHub repo in the user's own GitHub account. The corp creates the repo, then keeps committing code to it. No local files are needed.

## Attaching the GitHub account
The user connects their GitHub account to AI Corp once, so the corp can create repos in the user's own account.
1. User clicks "Connect GitHub" in the Office UI.
2. GitHub login/consent screen opens (OAuth). The user approves the repo permissions.
3. AI Corp stores the token securely and shows the connected username in the UI.
4. From then on, the corp creates each project's repo under that account.
- The user can disconnect at any time, which revokes the corp's access.
- In local mode the account can be attached later; it is only needed to push.

## Flow
1. User gives a task to the CEO agent.
2. CEO decides it is a new project and asks the GitHub tool to create a repo.
3. Builder and Fixer commit their code to that repo as they work.
4. Tester runs against the repo's code (inside the sandbox).
5. User sees the finished project in their own GitHub account.

## Components
- **GitHub connector**: connects the user's GitHub account to AI Corp (OAuth login).
- **Repo manager (tool)**: create repo, create branch, commit, push, open PR.
- **Commit policy**: Builder and Fixer commit to a working branch. Tester reviews it before it merges to `main`.

## Rules
- One repo per project, named after the project.
- Agents only act inside repos the corp itself created.
- Kill switch stops all pushes immediately.
- Connector tokens are stored encrypted and never shown to agents or put in prompts.

## Runs in the cloud
The corp keeps working on a task while the user is offline, so the GitHub connector must work from the cloud deployment, not from the user's PC.

## Required outputs of every project
- **README with run steps**: install, env vars, start command. For big projects the user clones the repo and runs it themselves.
- **Verified report**: what the Tester actually ran in the sandbox (build, tests) and what it could not run (e.g. "unit tests pass, not run end to end").

## Local mode
AI Corp also runs locally. The corp builds the project in a folder on the user's own PC, and the user tries it in VS Code or the terminal.
- Output goes to a local project folder (one per project), set up as a git repo.
- Pushing to GitHub is optional in local mode; the repo can be created and pushed later.
- The README and verified report are still required outputs.
- The kill switch stops all work and writes immediately.

## Open questions
- Where the local sandbox runs (plain folder or Docker).
- Where to deploy the cloud runtime.
- Public or private repos by default.
- Whether the user approves each push, or only the final merge.

# Deploying TeleFlix

The home server deploys `main` automatically. Nothing on GitHub can reach
into the server: the server pulls.

1. Open a PR. CI runs the `backend` (pytest) and `frontend` (typecheck +
   build) jobs.
2. Merge to `main`.
3. Within a minute, the server's deploy agent (`com.teleflix.deployer`,
   running `~/.teleflix-deploy/deployer.py`) sees the new commit. It deploys
   only if CI passed, the commit is a fast-forward of what the server runs,
   the server has no hand edits in progress, and the same checks pass again
   on the server.
4. Backend changes restart the backend, waiting up to 15 minutes for open
   streams to finish. Frontend changes hot-reload through the Vite dev server.
   A failed health check rolls back.

The outcome shows on the commit as the `deploy/production` status, and in
`/tmp/teleflix-deploy.log`.

| Control | Effect |
|---|---|
| `touch ~/.teleflix-deploy/PAUSED` | stop deploying (delete the file to resume) |
| `deployer.py --once --dry-run` | show what would happen |
| `deployer.py --retry` | retry the last failed commit |

`deployer.py` and the launchd plist here are copies for reference; the
server runs the ones in `~/.teleflix-deploy` and `~/Library/LaunchAgents`.
Never edit files in the server's checkout by hand; the agent waits until
those edits are gone.

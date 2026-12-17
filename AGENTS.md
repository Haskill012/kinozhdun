# Production safety rules

The GitHub `master` branch is the only source of truth for application code.
The canonical production baseline is tagged `production-baseline-2026-12-17`.

## Mandatory workflow

1. Fetch `origin/master` before starting work.
2. Work on a feature branch and commit every source change.
3. Run the relevant tests before merging.
4. Deploy only a clean commit that is exactly `origin/master` by running
   `python scripts/deploy_canonical.py`.
5. Verify the public health endpoint and container status after deployment.

## Forbidden production operations

- Do not upload or overwrite individual source files with `scp`, SFTP, base64
  payloads, or ad-hoc SSH scripts.
- Do not edit application source directly on the production server.
- Do not deploy from a dirty worktree or from a commit behind `origin/master`.
- Do not use legacy `scripts/deploy_*.py` scripts for production application
  code. They are retained only as historical migration tools.
- Never commit `.env`, databases, OAuth tokens, media output, deployment
  backups, or other runtime state.

If production source differs from Git, stop and reconcile the drift into a
reviewed Git commit before any deployment.

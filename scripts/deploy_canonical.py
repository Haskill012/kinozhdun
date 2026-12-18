"""Deploy only the clean origin/master commit to Kinozhdun production."""

from __future__ import annotations

import argparse
import base64
import json
import shlex
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SERVER = "root@80.78.242.18"
DEFAULT_KEY = Path.home() / ".ssh" / "kinojdun_codex_deploy"


REMOTE = r'''
import fcntl
import http.client
import os
import json
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

expected = sys.argv[1]
root = Path('/srv/apps/kinozhdun-c909279')
manifest_dir = Path('/srv/apps/kinozhdun-deployments')
lock_path = Path('/run/lock/kinozhdun-canonical-deploy.lock')

def run(args, *, check=True):
    return subprocess.run(args, cwd=root, text=True, capture_output=True, check=check)

with lock_path.open('a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    run(['git', 'fetch', 'origin', 'master', '--prune'])
    remote_sha = run(['git', 'rev-parse', 'origin/master']).stdout.strip()
    if remote_sha != expected:
        raise SystemExit(f'refusing deploy: requested {expected} but origin/master is {remote_sha}')
    if run(['git', 'status', '--porcelain', '--untracked-files=no']).stdout.strip():
        raise SystemExit('refusing deploy: production has tracked source drift')

    old_sha = run(['git', 'rev-parse', 'HEAD']).stdout.strip()
    compose = ['docker', 'compose', '-f', 'docker-compose.yml', '-f', 'compose.regcloud.yml']
    os.environ['SCENORA_QUEUE'] = str(root / 'output/.scenora/queue')
    renderer = ['docker', 'compose', '-p', 'kinojdun-scenora', '-f', 'scenora/compose.worker.yml']
    if not Path('/srv/apps/kinozhdun/.shorts-deepseek-key').is_file():
        raise SystemExit('Missing shorts secret')
    try:
        run(['git', 'switch', '--detach', expected])
        run(compose + ['-p', 'kinozhdun-regcloud', 'build', 'kinozhdun-bot'])
        run(renderer + ['up', '-d', '--no-deps', 'renderer'])
        run(compose + ['-p', 'kinozhdun-regcloud', 'up', '-d', '--no-deps', '--force-recreate', 'kinozhdun-bot'])
        run(compose + ['-p', 'kinozhdun-c909279', 'build', 'kinozhdun-site'])
        run(compose + ['-p', 'kinozhdun-c909279', 'up', '-d', '--no-deps', '--force-recreate', 'kinozhdun-site'])
        # Loading the catalog can take tens of seconds on a cold start.
        deadline = time.monotonic() + 120
        while True:
            try:
                with urllib.request.urlopen('http://127.0.0.1:8099/health', timeout=5) as response:
                    if response.status == 200 and json.load(response).get('status') == 'ok':
                        break
            except (OSError, ValueError, http.client.HTTPException):
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("Site did not become healthy within 120 seconds")
            time.sleep(2)
        for name in ('kinozhdun_bot', 'kinozhdun_site_live', 'kinojdun-scenora-renderer-1'):
            running = run(['docker', 'inspect', '-f', '{{.State.Running}}', name]).stdout.strip()
            if running != 'true':
                raise RuntimeError(f'{name} is not running')
    except Exception:
        run(['git', 'switch', '--detach', old_sha], check=False)
        run(renderer + ['up', '-d', '--no-deps', 'renderer'], check=False)
        run(compose + ['-p', 'kinozhdun-regcloud', 'up', '-d', '--no-deps', '--force-recreate', 'kinozhdun-bot'], check=False)
        run(compose + ['-p', 'kinozhdun-c909279', 'up', '-d', '--no-deps', '--force-recreate', 'kinozhdun-site'], check=False)
        raise

    manifest_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        'commit': expected,
        'previous_commit': old_sha,
        'deployed_at': datetime.now(timezone.utc).isoformat(),
        'bot_image': run(['docker', 'inspect', '-f', '{{.Image}}', 'kinozhdun_bot']).stdout.strip(),
        'site_image': run(['docker', 'inspect', '-f', '{{.Image}}', 'kinozhdun_site_live']).stdout.strip(),
    }
    target = manifest_dir / (datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + expected[:12] + '.json')
    target.write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    print(json.dumps(manifest))
'''


def git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, text=True, capture_output=True, check=True
    )
    return result.stdout.strip()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", default=DEFAULT_SERVER)
    parser.add_argument("--key", type=Path, default=DEFAULT_KEY)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()

    subprocess.run(["git", "fetch", "origin", "master", "--prune"], cwd=ROOT, check=True)
    dirty = git("status", "--porcelain")
    if dirty:
        raise SystemExit("Refusing deploy: local worktree is not clean.\n" + dirty)
    head = git("rev-parse", "HEAD")
    upstream = git("rev-parse", "origin/master")
    if head != upstream:
        raise SystemExit(f"Refusing deploy: HEAD {head} is not origin/master {upstream}")
    if args.check_only:
        print(f"Ready to deploy {head}")
        return
    if not args.key.exists():
        raise SystemExit(f"SSH key not found: {args.key}")

    encoded = base64.b64encode(REMOTE.encode()).decode()
    bootstrap = f"import base64;exec(base64.b64decode({encoded!r}))"
    command = "python3 -c " + shlex.quote(bootstrap) + " " + shlex.quote(head)
    result = subprocess.run(
        ["ssh", "-i", str(args.key), "-o", "BatchMode=yes", "-o", "ProxyJump=none", args.server, command],
        text=True,
        capture_output=True,
    )
    if result.returncode:
        raise SystemExit(result.stderr or result.stdout)
    manifest = json.loads(result.stdout.strip().splitlines()[-1])
    print(f"Deployed {manifest['commit']} (previous {manifest['previous_commit']})")


if __name__ == "__main__":
    main()

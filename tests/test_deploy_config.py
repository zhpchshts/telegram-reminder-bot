import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_gitignore_excludes_secret_and_database_backup_artifacts() -> None:
    gitignore_path = PROJECT_ROOT / ".gitignore"
    if not gitignore_path.is_file():
        pytest.skip("The runtime image intentionally excludes source-only .gitignore.")
    gitignore = gitignore_path.read_text(encoding="utf-8")
    ignored_paths = {
        line.strip().rstrip("/")
        for line in gitignore.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }

    assert {
        ".env.*",
        "*.db.*",
        "*.sqlite.*",
        "*.sqlite3.*",
        "*.bak",
        "*.backup",
        "backup",
        "backups",
        "review-diff.txt",
    } <= ignored_paths


def test_tma_is_served_from_the_same_image_as_backend() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    backend_workflow_path = PROJECT_ROOT / ".github" / "workflows" / "backend.yml"

    assert "/app/tma" not in compose
    assert "source: ./data" in compose
    assert "target: /data" in compose
    assert "create_host_path: false" in compose
    assert "driver: json-file" in compose
    assert 'max-size: "10m"' in compose
    assert 'max-file: "5"' in compose
    assert "./reminders.db:/data/reminders.db" not in compose
    assert dockerfile.startswith("FROM python:3.14.7-slim-trixie\n")
    assert "COPY . ." not in dockerfile
    assert "COPY app ./app" in dockerfile
    assert "COPY tma ./tma" in dockerfile
    assert "COPY tests ./tests" in dockerfile
    if backend_workflow_path.is_file():
        backend_workflow = backend_workflow_path.read_text(encoding="utf-8")
        assert 'python-version: "3.14.7"' in backend_workflow
        assert 'docker run --rm -e BOT_TOKEN=dummy "$IMAGE_NAME" pytest' in (
            backend_workflow
        )


def test_backend_workflow_watches_repository_control_files() -> None:
    backend_workflow_path = PROJECT_ROOT / ".github" / "workflows" / "backend.yml"
    if not backend_workflow_path.is_file():
        pytest.skip("The runtime image intentionally excludes source-only workflows.")
    backend_workflow = backend_workflow_path.read_text(encoding="utf-8")

    assert backend_workflow.count('- ".gitignore"') == 2
    assert backend_workflow.count('- ".gitattributes"') == 2


def test_docker_build_context_uses_an_explicit_allowlist() -> None:
    dockerignore_path = PROJECT_ROOT / ".dockerignore"
    if not dockerignore_path.is_file():
        pytest.skip(
            "The runtime image intentionally excludes source-only .dockerignore."
        )
    dockerignore = dockerignore_path.read_text(encoding="utf-8")

    ignored_paths = {
        line.strip().rstrip("/")
        for line in dockerignore.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert "tma" not in ignored_paths
    assert "data" in ignored_paths
    assert "**" in ignored_paths
    assert {
        "!app/**",
        "!tma/**",
        "!tests/**",
        "!scripts/**",
    } <= ignored_paths

    ordered_rules = [
        line.strip()
        for line in dockerignore.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    last_allow_rule = max(
        ordered_rules.index(rule)
        for rule in ("!app/**", "!tma/**", "!tests/**", "!scripts/**")
    )
    for sensitive_rule in (
        ".env.*",
        "**/.env.*",
        "*.db",
        "**/*.db",
        "*-wal",
        "**/*-wal",
    ):
        assert ordered_rules.index(sensitive_rule) > last_allow_rule


def test_docker_build_context_excludes_sqlite_sidecars() -> None:
    dockerignore_path = PROJECT_ROOT / ".dockerignore"
    if not dockerignore_path.is_file():
        pytest.skip(
            "The runtime image intentionally excludes source-only .dockerignore."
        )
    dockerignore = dockerignore_path.read_text(encoding="utf-8")
    ignored_paths = {
        line.strip()
        for line in dockerignore.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }

    assert {
        "*.db-*",
        "*.sqlite-*",
        "*.sqlite3-*",
        "*-journal",
        "*-wal",
        "*-shm",
    } <= ignored_paths


def test_deploy_is_fail_closed_and_checks_public_endpoints() -> None:
    backup_script = (PROJECT_ROOT / "scripts" / "backup-database.sh").read_text(
        encoding="utf-8"
    )
    deploy_script = (PROJECT_ROOT / "scripts" / "deploy-docker.sh").read_text(
        encoding="utf-8"
    )

    missing_database_block = backup_script.split(
        'if [ ! -f "$DB_FILE" ] || [ ! -s "$DB_FILE" ]; then', 1
    )[1].split("\nfi", 1)[0]
    assert "exit 1" in missing_database_block
    assert "PRAGMA quick_check;" in backup_script
    assert "sqlite_master" in backup_script
    assert "reminders', 'chat_settings" in backup_script
    assert 'if [ ! -s "$TEMP_BACKUP_FILE" ]; then' in backup_script
    assert 'mv -- "$TEMP_BACKUP_FILE" "$BACKUP_FILE"' in backup_script
    assert "$PROJECT_DIR/data/reminders.db" in backup_script

    assert '"$PUBLIC_BASE_URL/health"' in deploy_script
    assert '"$PUBLIC_BASE_URL/ready"' in deploy_script
    assert '"$PUBLIC_BASE_URL/tma/"' in deploy_script
    assert "curl -fsSI" in deploy_script
    assert "telegram-reminder-bot:rollback" in deploy_script
    assert "Legacy single-file database mount detected" in deploy_script
    assert "Both legacy and data-directory databases exist" in deploy_script
    assert "REMINDER_BOT_READINESS_TIMEOUT_SECONDS" in deploy_script
    assert "REMINDER_BOT_DEPLOY_BRANCH:-main" in deploy_script
    assert "REMINDER_BOT_DEPLOY_REMOTE:-origin" in deploy_script
    assert '"$current_branch" != "$EXPECTED_DEPLOY_BRANCH"' in deploy_script
    assert '"$upstream_branch" != "$EXPECTED_UPSTREAM"' in deploy_script
    assert '"$EXPECTED_DEPLOY_REMOTE" "$EXPECTED_DEPLOY_BRANCH"' in deploy_script
    assert "git diff --quiet" in deploy_script
    assert "git ls-files --others --exclude-standard" in deploy_script
    assert "docker inspect --format '{{.Image}}'" in deploy_script
    assert "docker compose config --quiet" in deploy_script


def test_only_the_tested_main_image_can_be_published() -> None:
    workflows = PROJECT_ROOT / ".github" / "workflows"
    if not workflows.is_dir():
        pytest.skip("The runtime image intentionally excludes source-only workflows.")
    backend = (workflows / "backend.yml").read_text(encoding="utf-8")
    frontend = (workflows / "frontend.yml").read_text(encoding="utf-8")
    checks, publish = backend.split("\n  publish:\n")
    push_paths = checks.split("  push:\n")[1].split("  pull_request:\n")[0]
    for path in (
        "tma/**",
        "tests/**",
        "package.json",
        "package-lock.json",
        "playwright.config.cjs",
    ):
        assert f'- "{path}"' in push_paths
    frontend_lines = frontend.splitlines()
    assert "  workflow_call:" in frontend_lines
    assert "  pull_request:" in frontend_lines
    assert "        run: npm run test:browser" in frontend_lines
    package = json.loads((PROJECT_ROOT / "package.json").read_text(encoding="utf-8"))
    assert package["scripts"]["test:browser"] == "playwright test"
    assert "    uses: ./.github/workflows/frontend.yml" in checks.splitlines()
    assert "    needs: [backend, frontend]" in publish.splitlines()
    assert "github.ref == 'refs/heads/main'" in publish
    assert "github.event_name != 'pull_request'" in publish
    assert "packages: write" in publish and "packages: write" not in checks
    assert "docker login" not in checks
    assert backend.count("docker build ") == 1
    assert "org.opencontainers.image.revision=$GITHUB_SHA" in checks
    assert (
        "org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY"
        in checks
    )
    assert (
        checks.index("docker build ")
        < checks.index('"$IMAGE_NAME" pytest')
        < checks.index("docker image save")
    )
    assert "needs.backend.outputs.image_id" in publish
    assert (
        publish.index("docker image load")
        < publish.index('test "$loaded_id" = "$TESTED_IMAGE_ID"')
        < publish.index('docker push "$IMAGE_NAME"')
    )
    assert "/opt/deploy-telegram-reminder-bot.sh $digest" in publish


def _run_bash(
    script: str, *args: str, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    if os.name == "nt":
        git = shutil.which("git")
        if git is not None:
            git_bash = Path(git).resolve().parent.parent / "bin" / "bash.exe"
            if git_bash.is_file():
                bash = str(git_bash)
    if bash is None:
        pytest.skip("Bash is required to check deployment shell error handling.")

    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"BASH_ENV", "ENV"}
    }
    return subprocess.run(
        [bash, "--noprofile", "--norc", "-s", "--", *args],
        cwd=cwd,
        input=script,
        text=True,
        capture_output=True,
        env=environment,
        timeout=10,
        check=False,
    )


def test_deploy_shell_options_stop_after_a_failed_command() -> None:
    deploy_script = (PROJECT_ROOT / "scripts" / "deploy-docker.sh").read_text(
        encoding="utf-8"
    )
    shell_options = next(
        line for line in deploy_script.splitlines() if line.startswith("set ")
    )
    # Execute only the shell options and a synthetic failure, never the deploy body.
    result = _run_bash(f"{shell_options}\nfalse\nprintf 'continued-after-failure\\n'\n")
    assert result.returncode == 1, result.stderr
    assert result.stdout == ""


_DIGEST = "sha256:" + "a" * 64
_IMAGE = f"ghcr.io/zhpchshts/telegram-reminder-bot@{_DIGEST}"
_REVISION = "b" * 40


def _simulate_deploy(
    tmp_path: Path, *args: str, fault: str = "", running: str = "previous"
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "reminders.db").write_bytes(b"fixture")
    script = (PROJECT_ROOT / "scripts" / "deploy-docker.sh").read_text(encoding="utf-8")
    assert 'PROJECT_DIR="/opt/telegram-reminder-bot"' in script
    script = script.replace("/opt/telegram-reminder-bot", "$PWD")
    lock = "/opt/.deploy-telegram-reminder-bot.lock"
    assert f'LOCK_FILE="{lock}"' in script
    script = script.replace(lock, "$PWD/deploy.lock")
    # Deny access to real commands. FD 3 records calls even inside substitutions.
    commands = r"""
PATH=/nonexistent
unset PUBLIC_BASE_URL REMINDER_BOT_DEPLOY_BRANCH REMINDER_BOT_DEPLOY_REMOTE
unset REMINDER_BOT_READINESS_TIMEOUT_SECONDS REMINDER_BOT_IMAGE
exec 3>&1
fault=$1 stub_revision=$2 running=$3
shift 3
flock() {
    echo "flock $*" >&3
    [[ "$*" == "-n -E 75 9" ]] && : >&9 || return 64
    case "$fault" in
        busy) return 75 ;;
        lock_error) return 66 ;;
    esac
}
runuser() {
    shift 4
    echo "git $*" >&3
    case "$*" in
        symbolic-ref*) echo main ;;
        rev-parse*upstream*) echo origin/main ;;
        rev-parse*) [[ "$fault" == checkout ]] || echo "$stub_revision" ;;
        "merge-base --is-ancestor $stub_revision FETCH_HEAD") [[ "$fault" != unrelated ]] ;;
        "merge-base --is-ancestor HEAD $stub_revision") [[ "$fault" != downgrade ]] ;;
        merge-base*) return 1 ;;
    esac
}
bash() { echo backup >&3; [[ "$fault" != backup ]]; }
curl() { echo "curl $*" >&3; [[ "$fault" != public || "$*" != *https:* ]]; }
docker() {
    echo "docker $*" >&3
    case "$*" in
        pull\ *) [[ "$fault" != pull ]] ;;
        *org.opencontainers.image.source*)
            if [[ "$fault" == source ]]; then echo https://github.com/example/fork
            else echo https://github.com/zhpchshts/telegram-reminder-bot; fi ;;
        *org.opencontainers.image.revision*)
            if [[ "$fault" == revision ]]; then echo main; else echo "$stub_revision"; fi ;;
        *'{{.Id}}'*) echo candidate ;;
        "image inspect telegram-reminder-bot:rollback") echo previous ;;
        inspect\ *) echo "$running" ;;
        "compose config --images")
            if [[ "$fault" == compose || "$(declare -p REMINDER_BOT_IMAGE)" != "declare -x "* ]]; then
                echo telegram-reminder-bot:latest
            else echo "$REMINDER_BOT_IMAGE"; fi ;;
        compose\ up\ *)
            echo "service=$REMINDER_BOT_IMAGE" >&3
            [[ "$fault" == container ]] || running=candidate ;;
    esac
}
"""
    return _run_bash(commands + script, fault, _REVISION, running, *args, cwd=tmp_path)


@pytest.mark.parametrize(("fault", "status"), [("busy", 75), ("lock_error", 66)])
def test_deploy_lock_failure_stops_before_git_or_docker(
    tmp_path, fault, status
) -> None:
    result = _simulate_deploy(tmp_path, _DIGEST, fault=fault)
    assert result.returncode == status, result.stderr
    assert result.stdout.splitlines() == ["flock -n -E 75 9"]
    assert ("already in progress" in result.stderr) == (fault == "busy")


def test_deploy_rejects_nonregular_lock(tmp_path: Path) -> None:
    (tmp_path / "deploy.lock").mkdir()
    result = _simulate_deploy(tmp_path, _DIGEST)
    assert result.returncode == 1
    assert "Unsafe deployment lock" in result.stderr
    assert not result.stdout


def test_deploy_pulls_verified_image_and_preserves_rollback(tmp_path: Path) -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "build:" not in compose
    assert "image: ${REMINDER_BOT_IMAGE:-telegram-reminder-bot:latest}" in compose
    assert "pull_policy: never" in compose
    result = _simulate_deploy(tmp_path, _DIGEST)
    assert result.returncode == 0, result.stderr
    calls = result.stdout.splitlines()
    pull = calls.index(f"docker pull {_IMAGE}")
    fetch = calls.index("git fetch --no-tags origin main")
    backup = calls.index("backup")
    merge = calls.index(f"git merge --ff-only {_REVISION}")
    rollback = calls.index("docker image tag previous telegram-reminder-bot:rollback")
    up = calls.index("docker compose up -d --force-recreate --no-build --pull never")
    latest = calls.index(f"docker image tag {_IMAGE} telegram-reminder-bot:latest")
    assert pull < fetch < backup < merge < rollback < up < latest
    ancestry_checks = calls[fetch + 1 : backup]
    assert f"git merge-base --is-ancestor {_REVISION} FETCH_HEAD" in ancestry_checks
    assert f"git merge-base --is-ancestor HEAD {_REVISION}" in ancestry_checks
    assert sum(cmd.startswith("docker pull ") for cmd in calls) == 1
    assert f"service={_IMAGE}" in calls
    assert not any(
        cmd.startswith(("docker run ", "docker build ", "docker compose build"))
        for cmd in calls
    )


def test_redeploy_same_image_keeps_existing_rollback(tmp_path: Path) -> None:
    result = _simulate_deploy(tmp_path, _DIGEST, running="candidate")
    assert result.returncode == 0, result.stderr
    calls = result.stdout.splitlines()
    assert "docker image inspect telegram-reminder-bot:rollback" in calls
    assert f"service={_IMAGE}" in calls
    assert not any(
        cmd.startswith("docker image tag ")
        and cmd.endswith(" telegram-reminder-bot:rollback")
        for cmd in calls
    )


@pytest.mark.parametrize(
    "args", [(), ("latest",), (_DIGEST[:-1],), ("sha256:" + "A" * 64,), (_DIGEST, "x")]
)
def test_deploy_requires_one_digest_before_pull(tmp_path: Path, args) -> None:
    result = _simulate_deploy(tmp_path, *args)
    assert result.returncode == 1, result.stderr
    assert "Usage:" in result.stderr
    assert "docker pull" not in result.stdout
    assert "docker compose up" not in result.stdout


@pytest.mark.parametrize(
    "fault",
    [
        "pull",
        "source",
        "revision",
        "unrelated",
        "downgrade",
        "backup",
        "checkout",
        "compose",
    ],
)
def test_failed_deploy_preflight_keeps_service_running(tmp_path, fault) -> None:
    result = _simulate_deploy(tmp_path, _DIGEST, fault=fault)
    assert result.returncode != 0
    assert f"docker pull {_IMAGE}" in result.stdout
    if fault in {"unrelated", "downgrade"}:
        assert "backup" not in result.stdout.splitlines()
    if fault not in {"checkout", "compose"}:
        assert "git merge --ff-only" not in result.stdout
    assert "docker compose up" not in result.stdout


@pytest.mark.parametrize("fault", ["container", "public"])
def test_unverified_container_never_becomes_local_fallback(tmp_path, fault) -> None:
    result = _simulate_deploy(tmp_path, _DIGEST, fault=fault)
    assert result.returncode != 0
    assert "docker compose up" in result.stdout
    assert "telegram-reminder-bot:latest" not in result.stdout
    assert "Deploy completed." not in result.stdout

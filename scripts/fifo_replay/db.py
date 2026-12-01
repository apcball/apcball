"""Run SQL through psql on production, UAT or a test container.

The script always travels on stdin. The read-only switch is part of the remote
command itself: ssh and docker exec do not forward local environment variables.
"""
import re
import subprocess

READONLY = "PGOPTIONS='-c default_transaction_read_only=on'"
PSQL_FLAGS = ["-X", "-q", "-A", "-v", "ON_ERROR_STOP=1"]


def _command(target, readonly):
    flags = " ".join(PSQL_FLAGS)
    if target == "prod":
        # the password is read and used on the server only
        remote = (
            'PW=$(grep -E "^db_password" /etc/instance1.conf); '
            'export PGPASSWORD="${PW##*= }"; '
            "%s psql -h localhost -U odoo MOG_LIVE %s"
        ) % (READONLY if readonly else "", flags)
        return ["ssh", "mog-prod", remote]
    if target == "uat":
        remote = "docker exec -i %s postgres psql -U root -d MOG_LIVE %s" % (
            "-e " + READONLY if readonly else "", flags)
        return ["ssh", "mog-prod", remote]
    match = re.fullmatch(r"test:([A-Za-z0-9_-]+)", target)
    if match:
        env = ["-e", "PGOPTIONS=-c default_transaction_read_only=on"] if readonly else []
        return (["docker", "exec", "-i"] + env
                + [match.group(1), "psql", "-U", "postgres", "-d", "postgres"]
                + PSQL_FLAGS)
    raise ValueError("unknown target %r" % target)


def remote_file_exists(path):
    """True when ``path`` is a non-empty file on the production server."""
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", path):
        raise ValueError("not a plain absolute path: %r" % path)
    return subprocess.run(
        ["ssh", "mog-prod", "test -s %s" % path], capture_output=True).returncode == 0


def run_sql(target, script, *, readonly=True):
    """Run ``script`` and return psql's output; raise RuntimeError on any error."""
    done = subprocess.run(
        _command(target, readonly), input=script, capture_output=True,
        text=True, encoding="utf-8", errors="replace")
    if done.returncode:
        raise RuntimeError("psql on %s failed: %s" % (target, done.stderr.strip()[-2000:]))
    return done.stdout

"""Throwaway PostgreSQL container for the SQL tests."""
import subprocess
import time
import uuid

IMAGE = "postgres:16"


def docker_available():
    try:
        return subprocess.run(
            ["docker", "image", "inspect", IMAGE], capture_output=True).returncode == 0
    except FileNotFoundError:
        return False


def start_postgres():
    """Start a disposable server and return the container name."""
    name = "fifo_replay_test_%s" % uuid.uuid4().hex[:8]
    subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name,
         "-e", "POSTGRES_HOST_AUTH_METHOD=trust", IMAGE],
        check=True, capture_output=True)
    for _ in range(60):
        # the init server listens on the socket only, so ask over TCP
        ready = subprocess.run(
            ["docker", "exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
            capture_output=True)
        if ready.returncode == 0:
            return name
        time.sleep(1)
    stop_postgres(name)
    raise RuntimeError("postgres did not start")


def stop_postgres(name):
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)

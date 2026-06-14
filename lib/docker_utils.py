"""Docker Compose service lifecycle management for the benchmark runner.

Lets the interactive runner start only the container(s) a given test needs and
stop the rest, so memory isn't wasted holding all three engines resident at
once. Uses `docker compose` (v2). Containers are stopped (not removed) so their
data volumes survive between runs.
"""
import subprocess
import time

from rich.console import Console

console = Console()

# Map our display DB names to docker-compose service names.
SERVICE_BY_DB = {
    "PostgreSQL": "postgres",
    "Elasticsearch": "elasticsearch",
    "Tsurugi": "tsurugi",
}
ALL_DB_SERVICES = set(SERVICE_BY_DB.values())


def _compose(*args: str, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", *args],
        capture_output=capture,
        text=True,
    )


def docker_available() -> bool:
    try:
        r = subprocess.run(
            ["docker", "compose", "version"],
            capture_output=True, text=True, timeout=10,
        )
        return r.returncode == 0
    except Exception:
        return False


def _container_id(service: str) -> str | None:
    r = _compose("ps", "-q", service, capture=True)
    cid = r.stdout.strip()
    return cid or None


def _health_status(service: str) -> str:
    """Return 'healthy' | 'starting' | 'unhealthy' | 'running' | 'stopped'.

    'running' means the container is up but defines no healthcheck.
    """
    cid = _container_id(service)
    if not cid:
        return "stopped"
    r = subprocess.run(
        ["docker", "inspect", "--format",
         "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
         cid],
        capture_output=True, text=True,
    )
    status = r.stdout.strip()
    if status == "running":
        return "running"  # up, no healthcheck
    return status or "stopped"


def is_running(service: str) -> bool:
    return _health_status(service) in ("healthy", "starting", "running")


def start_service(service: str, timeout: float = 240.0) -> bool:
    """Start a service and wait until it is healthy (or running if no healthcheck).

    Returns True on success, False on timeout/failure.
    """
    status = _health_status(service)
    if status in ("healthy", "running"):
        console.print(f"  [dim]{service} already up ({status}).[/dim]")
        return True

    console.print(f"  Starting [cyan]{service}[/cyan]…")
    up = _compose("up", "-d", service, capture=True)
    if up.returncode != 0:
        console.print(f"  [red]Failed to start {service}:[/red] {up.stderr.strip()[:300]}")
        return False

    deadline = time.monotonic() + timeout
    with console.status(f"[cyan]Waiting for {service} to become healthy…", spinner="dots") as status_widget:
        while time.monotonic() < deadline:
            h = _health_status(service)
            elapsed = int(timeout - (deadline - time.monotonic()))
            status_widget.update(f"[cyan]Waiting for {service} to become healthy… ({h}, {elapsed}s)")
            if h in ("healthy", "running"):
                console.print(f"  [green]{service} is {h}.[/green]")
                return True
            if h == "unhealthy":
                # keep waiting — unhealthy can be transient during startup
                pass
            time.sleep(2.0)

    console.print(f"  [red]{service} did not become healthy within {timeout:.0f}s.[/red]")
    return False


def stop_service(service: str) -> None:
    status = _health_status(service)
    if status == "stopped":
        return
    console.print(f"  Stopping [cyan]{service}[/cyan] to free memory…")
    _compose("stop", service, capture=True)


def ensure_only(needed_services: set[str], timeout: float = 240.0) -> bool:
    """Stop every DB service not in `needed_services`, then start those that are.

    Stops first (frees RAM) before starting the next engine. Returns True if all
    needed services came up successfully.
    """
    # Stop the ones we don't need first, to release memory before starting the next.
    for service in sorted(ALL_DB_SERVICES - needed_services):
        stop_service(service)

    ok = True
    for service in sorted(needed_services):
        if not start_service(service, timeout=timeout):
            ok = False
    return ok


def stop_all_dbs() -> None:
    """Stop all database containers (used on exit to free memory)."""
    for service in sorted(ALL_DB_SERVICES):
        stop_service(service)

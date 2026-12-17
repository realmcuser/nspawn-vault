import os
import secrets

from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse, FileResponse
from pydantic import BaseModel, Field
from urllib.parse import unquote

import vault_config
import vault_state
import vault_zfs
import vault_systemd
import vault_ssh
import vault_email
import vault_archive
import vault_audit
from auth_routes import (
    get_current_user, get_current_admin, get_current_admin_from_query_token, get_db,
    get_system_setting, set_system_setting,
)
from auth_utils import get_password_hash, verify_password

router = APIRouter()


class GfsSettings(BaseModel):
    GH: int = Field(ge=0, le=10000)
    GD: int = Field(ge=0, le=10000)
    GW: int = Field(ge=0, le=10000)
    GM: int = Field(ge=0, le=10000)
    GY: int = Field(ge=0, le=10000)


class NotifySettingsMasked(BaseModel):
    pushover_token: str = ""
    pushover_user: str = ""
    slack_url: str = ""
    smtp_host: str = ""
    smtp_port: str = "587"
    smtp_tls_mode: str = "starttls"
    smtp_from: str = ""
    smtp_user: str = ""
    smtp_pass: str = ""
    ransomware_diff_threshold: str = "500"
    alert_backoff_hours: str = "6"
    ransomware_grace_pulls: str = "3"


class TestEmailRequest(BaseModel):
    to: str


class AcknowledgeRansomware(BaseModel):
    note: str = ""


class RansomwareThresholdUpdate(BaseModel):
    threshold: int | None = None


class EmailRecipient(BaseModel):
    email: str
    category: Literal["admin", "user"] = "admin"


class HostNotifySettingsUpdate(BaseModel):
    emails: list[EmailRecipient]
    admin_contact_name: str = ""
    admin_contact_info: str = ""
    language: Literal["sv", "en"] = "sv"


class HostCreate(BaseModel):
    host: str
    containers: list[str] = []


class ContainersUpdate(BaseModel):
    containers: list[str]


class TimerUpdate(BaseModel):
    enabled: bool


class HostConnectionTest(BaseModel):
    host: str


class ExtraPathCreate(BaseModel):
    label: str
    remote_path: str


class HostDowntimeUpdate(BaseModel):
    until: str  # ISO-8601, mandatory - see vault_config.write_host_downtime
    reason: str = ""


class PublicApiSettingsUpdate(BaseModel):
    mode: Literal["closed", "key", "open"]
    regenerate: bool = False


_STATUS_RANK = {"ransomware": 4, "failed": 3, "unreadable": 3, "stale": 2, "unknown": 1, "ok": 0}


def _dataset_for(host: str, container: str) -> str:
    pool = vault_config.pool_name()
    return f"{pool}/{host.split('.')[0]}/{container}"


def _worst_status(statuses: list[str]) -> str:
    if not statuses:
        return "unknown"
    return max(statuses, key=lambda s: _STATUS_RANK.get(s, 0))


@router.get("/api/hosts")
async def list_hosts(current_user=Depends(get_current_user)):
    pool = vault_config.pool_name()
    hosts = []
    for host in vault_config.list_configured_hosts():
        containers = vault_config.read_containers(host)
        statuses = []
        last_ts = None
        for container in containers:
            dataset = _dataset_for(host, container)
            state = vault_state.read_state(dataset)
            statuses.append(vault_state.compute_status(state))
            if state and state.get("ts"):
                if last_ts is None or state["ts"] > last_ts:
                    last_ts = state["ts"]

        host_shortname = host.split(".")[0]
        pool_dataset = f"{pool}/{host_shortname}"
        hosts.append({
            "host": host,
            "host_shortname": host_shortname,
            "container_count": len(containers),
            "last_pull_ts": last_ts,
            "status": _worst_status(statuses),
            "pool_dataset": pool_dataset,
            "pool_used_bytes": vault_zfs.dataset_used_bytes(pool_dataset),
            "next_pull_epoch": vault_systemd.next_pull_time(host),
            "pull_running": vault_systemd.is_pull_running(host),
            "downtime": vault_config.read_host_downtime(host) if vault_config.is_downtime_active(host) else None,
        })
    return hosts


@router.get("/api/hosts/{host}")
async def get_host_detail(host: str, current_user=Depends(get_current_user)):
    host = unquote(host)
    if host not in vault_config.list_configured_hosts():
        raise HTTPException(status_code=404, detail="Host not found")

    gfs_conf = vault_config.read_gfs_conf()
    extra_paths = set(vault_config.list_extra_paths(host))
    containers = []
    for container in vault_config.read_containers(host):
        dataset = _dataset_for(host, container)
        state = vault_state.read_state(dataset)
        status = vault_state.compute_status(state)

        last_snapshot = state.get("snap") if state else None
        if not last_snapshot:
            snaps = vault_zfs.list_snapshots(dataset)
            last_snapshot = snaps[-1]["name"] if snaps else None

        containers.append({
            "name": container,
            "dataset": dataset,
            "status": status,
            "last_pull_ts": state.get("ts") if state else None,
            "last_pull_result": state.get("result") if state else None,
            "last_pull_msg": state.get("msg") if state else None,
            "last_snapshot": last_snapshot,
            "used_bytes": vault_zfs.dataset_used_bytes(dataset),
            "age_minutes": vault_state.age_minutes(state) if state else None,
            "db_backed_up": vault_zfs.has_db_dump(dataset),
            "retention": vault_zfs.snapshot_retention(dataset, gfs_conf),
            "changed_entries": vault_state.changed_entries(state),
            "ransomware_suspected": bool(state.get("ransomware_suspected")) if state else False,
            "dnf_update_detected": bool(state.get("dnf_update_detected")) if state else False,
            "paused": vault_state.is_paused(host, container),
            "ransomware_threshold_override": vault_config.read_container_ransomware_threshold(host, container),
            "is_extra_path": container in extra_paths,
        })

    raw_downtime = vault_config.read_host_downtime(host)
    downtime_active = vault_config.is_downtime_active(host)
    return {
        "host": host,
        "host_shortname": host.split(".")[0],
        "next_pull_epoch": vault_systemd.next_pull_time(host),
        "pull_running": vault_systemd.is_pull_running(host),
        "containers": containers,
        "downtime": raw_downtime if downtime_active else None,
        # A downtime record whose `until` has passed but hasn't been
        # cleared - the file is still sitting on disk (see
        # vault_config.clear_host_downtime), just never surfaced
        # anywhere, so there was no way to spot or remove it short of
        # SSH-ing in. Kept separate from "downtime" above (rather than
        # just dropping the is_downtime_active() guard there) because
        # that field also drives the dashboard's status badge - showing
        # it unconditionally would make every host with any downtime
        # history forever display "Downtime" on the dashboard.
        "downtime_expired": raw_downtime if (raw_downtime and not downtime_active) else None,
    }


@router.get("/api/hosts/{host}/containers/{container}/log")
async def get_container_pull_log(host: str, container: str, current_user=Depends(get_current_user)):
    """Detailed pull log for one container - the systemd journal for the
    MOST RECENT invocation of nspawn-vault-pull@<host>.service (see
    vault_systemd.fetch_pull_log for why that's scoped by invocation ID
    rather than a time window), since the state JSON's own "msg" field is
    only ever a short canned string (see pull.sh's fail())."""
    host = unquote(host)
    container = unquote(container)
    if host not in vault_config.list_configured_hosts():
        raise HTTPException(status_code=404, detail="Host not found")
    if container not in vault_config.read_containers(host):
        raise HTTPException(status_code=404, detail="Container not found")

    dataset = _dataset_for(host, container)
    state = vault_state.read_state(dataset)
    ts = state.get("ts") if state else None
    return {
        "unit": f"nspawn-vault-pull@{host}.service",
        "ts": ts,
        "log": vault_systemd.fetch_pull_log(host, container),
    }


def _validate_host_container(host: str, container: str) -> None:
    if host not in vault_config.list_configured_hosts():
        raise HTTPException(status_code=404, detail="Host not found")
    if container not in vault_config.read_containers(host):
        raise HTTPException(status_code=404, detail="Container not found")


@router.get("/api/hosts/{host}/containers/{container}/snapshots")
async def list_container_snapshots(host: str, container: str, current_user=Depends(get_current_user)):
    """Every available snapshot for one container, newest first - the
    picklist for restoring/downloading a specific point in time rather than
    just whatever the latest pull happened to produce."""
    host = unquote(host)
    container = unquote(container)
    _validate_host_container(host, container)
    dataset = _dataset_for(host, container)
    snaps = vault_zfs.list_snapshots(dataset)  # oldest-first
    return [
        {"name": s["name"].split("@", 1)[1], "creation_epoch": s["creation_epoch"]}
        for s in reversed(snaps)
    ]


def _resolve_snapshot_path(host: str, container: str, snapshot: str | None) -> tuple[str, str]:
    """Dataset -> chosen snapshot name -> its .zfs/snapshot/<name>/ dir on
    disk, shared by the archive-download, browse, and single-file-download
    endpoints. Returns (chosen_snapshot_name, absolute_path)."""
    dataset = _dataset_for(host, container)
    snaps = vault_zfs.list_snapshots(dataset)
    if not snaps:
        raise HTTPException(status_code=404, detail="No snapshots available for this container")
    snap_names = [s["name"].split("@", 1)[1] for s in snaps]
    chosen = snapshot or snap_names[-1]
    if chosen not in snap_names:
        raise HTTPException(status_code=400, detail="Unknown snapshot")

    mountpoint = vault_zfs.dataset_mountpoint(dataset)
    if not mountpoint:
        raise HTTPException(status_code=500, detail="Could not resolve dataset mountpoint")
    snap_path = os.path.join(mountpoint, ".zfs", "snapshot", chosen)
    if not os.path.isdir(snap_path):
        raise HTTPException(status_code=404, detail="Snapshot directory not found on disk")
    return chosen, snap_path


@router.get("/api/admin/hosts/{host}/containers/{container}/browse")
async def browse_snapshot(
    request: Request,
    host: str,
    container: str,
    snapshot: str | None = None,
    path: str = "",
    offset: int = 0,
    limit: int = 500,
    current_user=Depends(get_current_admin),
    db=Depends(get_db),
):
    """Lists one directory inside a chosen snapshot - a read-only file
    browser so recovering a single file doesn't require downloading (and
    decompressing) the whole container, and doesn't require shell/SSH
    access to the vault host, which the people actually using this UI may
    not have or be allowed. See vault_archive.resolve_safe_path for why
    `path` can't just be joined onto the snapshot dir without validation -
    a symlink inside the container's own filesystem could otherwise be used
    to read arbitrary files on the vault host itself."""
    host = unquote(host)
    container = unquote(container)
    _validate_host_container(host, container)
    chosen, snap_path = _resolve_snapshot_path(host, container, snapshot)

    try:
        listing = vault_archive.list_snapshot_dir(snap_path, path, offset, limit)
    except vault_archive.PathEscapeError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except NotADirectoryError as e:
        raise HTTPException(status_code=400, detail=str(e))

    vault_audit.log_action(
        db, current_user.username, "browse", host, container,
        snapshot=chosen, path=path or "/", client_ip=request.client.host if request.client else None,
    )
    return {"snapshot": chosen, "path": path, "offset": offset, "limit": limit, **listing}


@router.get("/api/admin/hosts/{host}/containers/{container}/browse-download")
async def download_snapshot_file(
    request: Request,
    host: str,
    container: str,
    path: str,
    snapshot: str | None = None,
    current_user=Depends(get_current_admin_from_query_token),
    db=Depends(get_db),
):
    """Downloads a single file out of a chosen snapshot - the query-token
    auth variant (see download_container_archive above for why), since this
    is also a native browser download rather than a fetch() call."""
    host = unquote(host)
    container = unquote(container)
    _validate_host_container(host, container)
    chosen, snap_path = _resolve_snapshot_path(host, container, snapshot)

    try:
        file_path = vault_archive.resolve_safe_path(snap_path, path)
    except vault_archive.PathEscapeError as e:
        raise HTTPException(status_code=403, detail=str(e))
    if not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="Not a file")

    vault_audit.log_action(
        db, current_user.username, "download_file", host, container,
        snapshot=chosen, path=path, client_ip=request.client.host if request.client else None,
    )
    return FileResponse(file_path, filename=os.path.basename(file_path))


@router.get("/api/admin/hosts/{host}/containers/{container}/download")
async def download_container_archive(
    request: Request,
    host: str,
    container: str,
    snapshot: str | None = None,
    compression: str = "zstd",
    current_user=Depends(get_current_admin_from_query_token),
    db=Depends(get_db),
):
    """Streams a tar (optionally zstd/gzip-compressed) of one container's
    snapshot straight from its read-only .zfs/snapshot/<name>/ mount - never
    the whole archive materialized on disk or in memory first, since
    containers have been seen at 13GB+ in this project. Restoring the
    result onto the source host stays a deliberate manual step (scp the
    download over, extract it there) - this app never writes to a source
    host itself, only the vault's own local files (see CLAUDE.md
    Architecture section)."""
    host = unquote(host)
    container = unquote(container)
    _validate_host_container(host, container)

    if compression not in ("zstd", "gzip", "none"):
        raise HTTPException(status_code=400, detail="Invalid compression (use zstd, gzip, or none)")
    if not vault_archive.compressor_available(compression):
        raise HTTPException(status_code=500, detail=f"'{compression}' is not installed on the vault")

    chosen, snap_path = _resolve_snapshot_path(host, container, snapshot)
    filename = vault_archive.archive_filename(container, chosen, compression)
    vault_audit.log_action(
        db, current_user.username, "download_archive", host, container,
        snapshot=chosen, detail=compression, client_ip=request.client.host if request.client else None,
    )
    return StreamingResponse(
        vault_archive.stream_archive(snap_path, compression),
        media_type=vault_archive.archive_media_type(compression),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/api/admin/hosts/{host}/containers/{container}/acknowledge-ransomware")
async def acknowledge_ransomware(
    request: Request,
    host: str,
    container: str,
    data: AcknowledgeRansomware,
    current_user=Depends(get_current_admin),
    db=Depends(get_db),
):
    """Confirms a suspected-ransomware event was reviewed and releases the
    zfs hold pull.sh placed on the last known-good snapshot, so future pulls
    for this container resume (see pull.sh's PAUSE_MARKER check). Does NOT
    itself clear ransomware_suspected in the state JSON - that only happens
    once a fresh pull actually reruns the zfs-diff check, so the UI keeps
    showing the container as suspect (just no longer "paused") until that
    next pull confirms it's resolved."""
    host = unquote(host)
    container = unquote(container)
    _validate_host_container(host, container)

    marker = vault_state.read_pause_marker(host, container)
    if marker is None:
        raise HTTPException(status_code=404, detail="No paused/suspected state for this container")

    vault_zfs.release_hold(marker["dataset"], marker["snap"])
    vault_state.pause_marker_path(host, container).unlink(missing_ok=True)

    vault_audit.log_action(
        db, current_user.username, "acknowledge_ransomware", host, container,
        snapshot=marker.get("snap"), detail=data.note,
        client_ip=request.client.host if request.client else None,
    )
    return {"host": host, "container": container, "acknowledged": True}


@router.put("/api/admin/hosts/{host}/containers/{container}/ransomware-threshold")
async def set_container_ransomware_threshold(
    request: Request,
    host: str,
    container: str,
    data: RansomwareThresholdUpdate,
    current_user=Depends(get_current_admin),
    db=Depends(get_db),
):
    """Per-container override of the ransomware-detection diff threshold -
    lets one container (e.g. a developer environment that legitimately
    rewrites tens of thousands of files per pull) use its own number
    instead of the fleet-wide default, without weakening detection for
    every other container. threshold=null clears the override, reverting
    to the global default."""
    host = unquote(host)
    container = unquote(container)
    _validate_host_container(host, container)
    if data.threshold is not None and data.threshold < 0:
        raise HTTPException(status_code=400, detail="threshold must be >= 0")

    vault_config.write_container_ransomware_threshold(host, container, data.threshold)
    vault_audit.log_action(
        db, current_user.username, "set_ransomware_threshold", host, container,
        detail=str(data.threshold) if data.threshold is not None else "default",
        client_ip=request.client.host if request.client else None,
    )
    return {"host": host, "container": container, "threshold": data.threshold}


@router.get("/api/settings/gfs")
async def get_gfs_settings(current_user=Depends(get_current_user)):
    return vault_config.read_gfs_conf()


@router.put("/api/admin/settings/gfs")
async def update_gfs_settings(data: GfsSettings, current_user=Depends(get_current_admin)):
    vault_config.write_gfs_conf(data.model_dump())
    return vault_config.read_gfs_conf()


@router.get("/api/settings/notify")
async def get_notify_settings(current_user=Depends(get_current_user)):
    return vault_config.read_notify_conf()


@router.get("/api/admin/settings/notify")
async def get_notify_settings_admin(current_user=Depends(get_current_admin)):
    """Admin-only edit view: secrets are masked with '********' when set,
    same convention as GET /api/admin/ldap - never returned in plaintext."""
    return vault_config.read_notify_conf_masked()


@router.put("/api/admin/settings/notify")
async def update_notify_settings(data: NotifySettingsMasked, current_user=Depends(get_current_admin)):
    try:
        vault_config.write_notify_conf(data.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return vault_config.read_notify_conf_masked()


@router.post("/api/admin/settings/notify/test-email")
async def test_email_admin(data: TestEmailRequest, current_user=Depends(get_current_admin)):
    """Sends one real email right now via the currently-saved SMTP relay
    config, so setting up email alerts doesn't mean waiting for a real
    dead-man's-switch trigger to find out the relay config was wrong."""
    try:
        vault_config.validate_email(data.to)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return vault_email.send_test_email(data.to)


@router.get("/api/admin/hosts")
async def list_hosts_admin(current_user=Depends(get_current_admin)):
    """Configuration view (which hosts/containers are set up to be pulled,
    is the timer on) - distinct from GET /api/hosts, which is about pull
    STATUS and is available to any authenticated user."""
    hosts = []
    for host in vault_config.list_configured_hosts():
        hosts.append({
            "host": host,
            "containers": vault_config.read_containers(host),
            "extra_paths": vault_config.list_extra_paths(host),
            "emails": vault_config.read_host_emails(host),
            "admin_contact": vault_config.read_host_admin_contact(host),
            "language": vault_config.read_host_language(host),
            "timer_enabled": vault_systemd.timer_enabled(f"nspawn-vault-pull@{host}.timer"),
        })
    return hosts


@router.get("/api/admin/vault-key")
async def get_vault_public_key(current_user=Depends(get_current_admin)):
    """Not gated for any security reason - a public key has no secrecy
    requirement - just kept admin-only for consistency with the rest of the
    source-host management endpoints. Lets an admin copy it straight from
    here for a new source host's authorized_keys line, instead of SSHing
    into the vault to read /root/.ssh/nspawn-vault.pub by hand."""
    return vault_ssh.get_public_key()


@router.post("/api/admin/hosts/{host}/extra-paths", status_code=201)
async def create_extra_path_admin(host: str, data: ExtraPathCreate, request: Request, current_user=Depends(get_current_admin), db=Depends(get_db)):
    """Guided setup for one "extra path" (see bind-mounted-storage.md): a
    host-level directory outside any container's own rootfs, typically data
    reachable only via a systemd-nspawn Bind= mount and therefore invisible
    to a normal container pull. Generates a brand-new, dedicated SSH key
    (never the vault's shared one - see vault_ssh.create_extra_path_key),
    adds the label to the host's containers file (same dashboard/
    staleness/ransomware-threshold handling as a real container), and hands
    back the authorized_keys line to paste onto the SOURCE host - this
    process never SSHes there itself, same boundary as every other
    source-host install step in this app."""
    host = unquote(host)
    if host not in vault_config.list_configured_hosts():
        raise HTTPException(status_code=404, detail="Host not found")
    try:
        vault_config.validate_container_name(data.label)
        if data.label in vault_config.read_containers(host):
            raise ValueError(f"already configured: {data.label}")
        result = vault_ssh.create_extra_path_key(host, data.label, data.remote_path)
        vault_config.add_extra_path_entry(host, data.label)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    vault_audit.log_action(
        db, current_user.username, "create_extra_path", host, data.label,
        detail=data.remote_path,
        client_ip=request.client.host if request.client else None,
    )
    return result


@router.post("/api/admin/hosts/{host}/extra-paths/{label}/test-connection")
async def test_extra_path_connection_admin(host: str, label: str, current_user=Depends(get_current_admin)):
    host = unquote(host)
    label = unquote(label)
    if label not in vault_config.list_extra_paths(host):
        raise HTTPException(status_code=404, detail="Extra path not found")
    return vault_ssh.test_extra_path_connection(host, label)


@router.get("/api/admin/audit-log")
async def get_audit_log(offset: int = 0, limit: int = 100, current_user=Depends(get_current_admin), db=Depends(get_db)):
    """Who has accessed actual container data (downloads/browsing) and
    when - see models.AuditLog. Newest first."""
    return vault_audit.list_entries(db, offset, limit)


@router.post("/api/admin/hosts/test-connection")
async def test_host_connection_admin(data: HostConnectionTest, current_user=Depends(get_current_admin)):
    """Tests SSH reachability of a source host. Takes a bare hostname, not a
    reference to an already-configured host, so this works both before a
    host has been added (testing what's typed into the add-host form) and
    later against an already-configured one."""
    try:
        vault_config.validate_hostname(data.host)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return vault_ssh.test_connection(data.host)


@router.post("/api/admin/hosts", status_code=201)
async def create_host_admin(data: HostCreate, current_user=Depends(get_current_admin)):
    try:
        vault_config.create_host(data.host, data.containers)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"host": data.host, "containers": data.containers, "timer_enabled": False}


@router.delete("/api/admin/hosts/{host}")
async def delete_host_admin(host: str, current_user=Depends(get_current_admin)):
    host = unquote(host)
    try:
        if vault_systemd.timer_enabled(f"nspawn-vault-pull@{host}.timer"):
            vault_systemd.disable_pull_timer(host)
        vault_config.delete_host(host)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"deleted": host}


@router.put("/api/admin/hosts/{host}/containers")
async def update_containers_admin(host: str, data: ContainersUpdate, current_user=Depends(get_current_admin)):
    host = unquote(host)
    if host not in vault_config.list_configured_hosts():
        raise HTTPException(status_code=404, detail="Host not found")
    try:
        vault_config.write_containers(host, data.containers)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"host": host, "containers": data.containers}


@router.put("/api/admin/hosts/{host}/notify-settings")
async def update_host_notify_settings_admin(host: str, data: HostNotifySettingsUpdate, current_user=Depends(get_current_admin)):
    """Who gets emailed (in addition to the global Pushover/Slack alerts)
    when THIS source host's dead-man's-switch fires, split into "admin"
    (today's technical alert) and "user" (a friendlier message naming the
    affected container(s) plus who to contact for help) categories, and
    the per-host admin-contact/language that back that customer-facing
    email - check-stale.sh reads these same files directly, not through
    this app."""
    host = unquote(host)
    if host not in vault_config.list_configured_hosts():
        raise HTTPException(status_code=404, detail="Host not found")
    try:
        vault_config.write_host_emails(host, [e.model_dump() for e in data.emails])
        vault_config.write_host_admin_contact(host, data.admin_contact_name, data.admin_contact_info)
        vault_config.write_host_language(host, data.language)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "host": host,
        "emails": vault_config.read_host_emails(host),
        "admin_contact": vault_config.read_host_admin_contact(host),
        "language": vault_config.read_host_language(host),
    }


@router.put("/api/admin/hosts/{host}/timer")
async def update_timer_admin(host: str, data: TimerUpdate, current_user=Depends(get_current_admin)):
    host = unquote(host)
    if host not in vault_config.list_configured_hosts():
        raise HTTPException(status_code=404, detail="Host not found")
    try:
        if data.enabled:
            vault_systemd.enable_pull_timer(host)
        else:
            vault_systemd.disable_pull_timer(host)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"host": host, "timer_enabled": data.enabled}


@router.put("/api/admin/hosts/{host}/downtime")
async def set_host_downtime_admin(host: str, data: HostDowntimeUpdate, current_user=Depends(get_current_admin)):
    """Declares a maintenance window for a host known to be down (see
    vault_config.write_host_downtime) - suppresses outbound alerts and the
    web UI's loud stale banner for it until `until`, without stopping pull
    attempts or changing its containers' real status."""
    host = unquote(host)
    if host not in vault_config.list_configured_hosts():
        raise HTTPException(status_code=404, detail="Host not found")
    try:
        vault_config.write_host_downtime(host, data.until, data.reason)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"host": host, "downtime": vault_config.read_host_downtime(host)}


@router.delete("/api/admin/hosts/{host}/downtime")
async def clear_host_downtime_admin(host: str, current_user=Depends(get_current_admin)):
    host = unquote(host)
    if host not in vault_config.list_configured_hosts():
        raise HTTPException(status_code=404, detail="Host not found")
    vault_config.clear_host_downtime(host)
    return {"host": host, "downtime": None}


@router.post("/api/admin/hosts/{host}/trigger-pull")
async def trigger_pull_admin(host: str, current_user=Depends(get_current_admin)):
    """Starts a pull for this host right now instead of waiting for its
    timer. Returns as soon as the systemd job is queued (--no-block, see
    vault_systemd.trigger_pull_now) - it does not wait for the pull itself
    to finish, which can take anywhere from seconds to over an hour."""
    host = unquote(host)
    if host not in vault_config.list_configured_hosts():
        raise HTTPException(status_code=404, detail="Host not found")
    try:
        vault_systemd.trigger_pull_now(host)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"host": host, "triggered": True}


@router.post("/api/admin/prune/trigger-now")
async def trigger_prune_admin(current_user=Depends(get_current_admin)):
    """Starts nspawn-vault-prune.service right now instead of waiting for
    its daily 04:00 timer - handy right after changing GFS settings, or to
    reclaim space proactively rather than waiting overnight. Returns as
    soon as the job is queued (--no-block), does not wait for the prune
    itself to finish."""
    try:
        vault_systemd.trigger_prune_now()
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"triggered": True}


@router.get("/api/admin/prune/status")
async def prune_status_admin(current_user=Depends(get_current_admin)):
    return {"running": vault_systemd.is_prune_running()}


@router.get("/api/vault/storage")
async def get_vault_storage(current_user=Depends(get_current_user)):
    status = vault_zfs.storage_status(vault_config.pool_name())
    if status is None:
        raise HTTPException(status_code=500, detail="Could not read pool capacity")
    return status


@router.get("/api/alerts/summary")
async def get_alerts_summary(current_user=Depends(get_current_user)):
    stale_hosts = []
    failed_hosts = []
    running_hosts = []
    ransomware_hosts = []
    downtime_hosts = []
    for host in vault_config.list_configured_hosts():
        if vault_systemd.is_pull_running(host):
            # A fresh pull is already in progress for this host right now -
            # don't alarm about its last recorded result (which could still
            # say "failed" from before this attempt started; the state JSON
            # only gets overwritten once the pull finishes). Surfaced
            # separately below instead, as a calmer "in progress" signal.
            running_hosts.append(host)
            continue
        if vault_config.is_downtime_active(host):
            # Known-down host with an admin-declared maintenance window
            # (vault_config.write_host_downtime) - don't feed its real
            # (possibly stale/failed) status into the loud dashboard
            # banners. check-stale.sh suppresses the matching Pushover/
            # Slack/email notifications the same way, see its
            # is_downtime_active(). Containers' real per-container status
            # is still shown as-is on the host's own detail page.
            downtime_hosts.append(host)
            continue
        statuses = []
        for container in vault_config.read_containers(host):
            dataset = _dataset_for(host, container)
            statuses.append(vault_state.compute_status(vault_state.read_state(dataset)))
        worst = _worst_status(statuses)
        if worst == "ransomware":
            ransomware_hosts.append(host)
        elif worst in ("failed", "unreadable"):
            # "unreadable" (a status file that exists but isn't valid
            # JSON - see vault_state.read_state()) has no dashboard bucket
            # of its own; folded into failed_hosts since it's at least as
            # much a problem worth surfacing, not something to silently
            # rank alongside "ok" (_STATUS_RANK gives it the same weight
            # as "failed" for exactly this reason).
            failed_hosts.append(host)
        elif worst == "stale":
            stale_hosts.append(host)
    zfs_status = vault_zfs.module_status()
    storage_status = vault_zfs.storage_status(vault_config.pool_name())
    storage_ok = storage_status is None or storage_status["ok"]
    return {
        "stale_hosts": stale_hosts,
        "failed_hosts": failed_hosts,
        "running_hosts": running_hosts,
        "ransomware_hosts": ransomware_hosts,
        "downtime_hosts": downtime_hosts,
        "zfs_module_status": zfs_status,
        "storage_status": storage_status,
        "has_alert": bool(stale_hosts or failed_hosts or ransomware_hosts or not zfs_status["ok"] or not storage_ok),
    }


# --- Public, unauthenticated downtime lookup (opt-in, see admin settings below) ---

_PUBLIC_API_MODE_KEY = "public_downtime_api_mode"
_PUBLIC_API_KEY_HASH_KEY = "public_downtime_api_key_hash"


@router.get("/api/admin/settings/public-api")
async def get_public_api_settings(current_user=Depends(get_current_admin), db=Depends(get_db)):
    """Admin-only read of the current mode - never returns the raw API key
    (it's hashed, same reasoning as a password: we only ever need to
    verify it, never show it again - see update below)."""
    mode = get_system_setting(db, _PUBLIC_API_MODE_KEY, "closed")
    return {
        "mode": mode,
        "key_set": bool(get_system_setting(db, _PUBLIC_API_KEY_HASH_KEY)),
    }


@router.put("/api/admin/settings/public-api")
async def update_public_api_settings(data: PublicApiSettingsUpdate, current_user=Depends(get_current_admin), db=Depends(get_db)):
    """Controls GET /api/public/downtime, an unauthenticated-by-default-off
    endpoint meant for an external monitoring tool (Naemon or anything
    else) to ask "is this host's absence expected right now" without
    needing a JWT. Three modes: closed (default - endpoint always 404s),
    key (requires X-API-Key to match), open (no check at all - only sane
    on a LAN-only deployment, see CLAUDE.md's deployment-target section).
    `regenerate=true` creates a brand-new key and returns it ONCE in the
    raw - like a GitHub PAT, it's never retrievable again after this
    response; only a hash is stored. Losing it means generating a new one."""
    set_system_setting(db, _PUBLIC_API_MODE_KEY, data.mode)
    result = {"mode": data.mode, "key_set": bool(get_system_setting(db, _PUBLIC_API_KEY_HASH_KEY))}
    if data.regenerate:
        raw_key = secrets.token_urlsafe(32)
        set_system_setting(db, _PUBLIC_API_KEY_HASH_KEY, get_password_hash(raw_key))
        result["api_key"] = raw_key
        result["key_set"] = True
    return result


@router.get("/api/public/downtime")
async def get_public_downtime(x_api_key: str | None = Header(default=None), db=Depends(get_db)):
    mode = get_system_setting(db, _PUBLIC_API_MODE_KEY, "closed")
    if mode == "closed":
        raise HTTPException(status_code=404)
    if mode == "key":
        key_hash = get_system_setting(db, _PUBLIC_API_KEY_HASH_KEY)
        if not key_hash or not x_api_key or not verify_password(x_api_key, key_hash):
            raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key")
    result = []
    for host in vault_config.list_configured_hosts():
        info = vault_config.read_host_downtime(host)
        if info and vault_config.is_downtime_active(host):
            result.append({"host": host, "until": info["until"], "reason": info["reason"]})
    return result

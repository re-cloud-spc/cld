"""createvm: build the server payload, reserve a static IP, create the server,
optionally assign a floating IP. Data volumes are intentionally NOT handled here
-- attach them separately with `cld attachstorage` (this keeps a transient Cinder
failure from ever rolling back a healthy, ACTIVE server; see rc3 issue #112).
"""

import base64

from openstack import exceptions as os_exc
from openstack import resource
from openstack.compute.v2 import server as _server

from cld import audit
from cld.disks import short_ids
from cld.steps import next_available_ip
from cld.ui import (out, header, warn, err, render_table, confirm,
                    confirm_destructive)


class PinnedServer(_server.Server):
    """Server that also sends Nova's 2.74 `host` field on create.

    The SDK's Server has no writable `host` (compute_host maps to the read-only
    OS-EXT-SRV-ATTR:host), so a plain create_server(host=...) silently drops it
    and the VM lands wherever the scheduler likes. The SDK negotiates up to 2.91,
    so the field is accepted; the scheduler still filters and claims Placement
    for the requested host, so a full host fails cleanly (admin only).
    """
    requested_host = resource.Body("host")


def key_names(security):
    """The selected SSH keypair names as a list, tolerating a legacy single
    `key_name` (str) from specs saved before multi-key support."""
    names = security.get("key_names")
    if names is None:
        legacy = security.get("key_name")
        names = [legacy] if legacy else []
    return [n for n in names if n]


def _keypair_user_data(conn, names):
    """Base64 #cloud-config that authorizes the given keypairs' public keys.

    Nova injects only one keypair at boot (`key_name`), so the *extra* keys are
    delivered via cloud-init. Returns None if there are no keys or none have a
    readable public key.
    """
    keys = []
    for n in names:
        try:
            kp = conn.compute.get_keypair(n)
            pub = getattr(kp, "public_key", None)
            if pub:
                keys.append(pub.strip())
        except Exception as e:  # noqa: BLE001
            warn(f"could not read public key for keypair '{n}': {e}")
    if not keys:
        return None
    body = "\n".join(["#cloud-config", "ssh_authorized_keys:"]
                     + [f"  - {k}" for k in keys]) + "\n"
    return base64.b64encode(body.encode()).decode()


def build_payload(spec, conn=None, port_id=None):
    net = spec["network"]
    if port_id:
        networks = [{"port": port_id}]
    elif net.get("fixed_ip"):
        # dry-run display only; real creates reserve a dedicated port instead
        networks = [{"uuid": net["network_id"], "fixed_ip": net["fixed_ip"]}]
    else:
        networks = [{"uuid": net["network_id"]}]
    payload = {
        "name": spec["name"],
        "image_id": spec["image_id"],
        "flavor_id": spec["flavor_id"],
        "networks": networks,
    }
    if spec.get("az"):
        payload["availability_zone"] = spec["az"]
    if spec.get("host"):
        payload["requested_host"] = spec["host"]
    names = key_names(spec["security"])
    if names:
        # First key -> Nova keypair (keeps the Horizon/CLI association); any
        # remaining keys -> cloud-init user_data. Needs conn to read public keys.
        payload["key_name"] = names[0]
        if len(names) > 1 and conn is not None:
            user_data = _keypair_user_data(conn, names[1:])
            if user_data:
                payload["user_data"] = user_data
    if spec["security"].get("security_groups") and not port_id:
        # Only meaningful when Nova creates the port itself. With a reserved
        # port (the normal static-IP path) Nova IGNORES this field and the
        # port's own groups govern -- they are set in _reserve_port instead.
        payload["security_groups"] = [
            {"name": n} for n in spec["security"]["security_groups"]]
    return payload


class SGResolveError(Exception):
    """A security group the operator chose could not be resolved to an ID."""

    def __init__(self, missing, available):
        self.missing = missing
        self.available = available
        super().__init__(
            f"security group(s) not found in this project: {', '.join(missing)}"
            + (f" (available: {', '.join(available)})" if available else
               " (no groups readable -- check the credential's scope)"))


def _resolve_sg_ids(conn, spec):
    """Resolve the spec's security-group NAMES to IDs in the current project.

    This exists because a reserved port carries its own groups and Nova ignores
    the payload's `security_groups` whenever a port is supplied. Without this,
    the port is created bare and Neutron silently attaches the project's
    `default` group -- which on this cluster is world-open -- while the summary
    table still printed the operator's choice.

    Returns (ids, names) in the operator's order. Raises SGResolveError rather
    than falling back: creating a VM in an unintended group is the exposure we
    are preventing, so this path fails closed.
    """
    names = list(spec["security"].get("security_groups") or [])
    if not names:
        return [], []
    project_id = getattr(conn, "current_project_id", None)
    found = {}
    try:
        for sg in conn.network.security_groups():
            # Same project filter as steps.security_review: a foreign group is
            # never usable here (there is no shared SG).
            if project_id and getattr(sg, "project_id", None) not in (
                    project_id, None):
                continue
            found.setdefault(sg.name, sg.id)
    except Exception as e:  # noqa: BLE001
        raise SGResolveError(names, []) from e
    missing = [n for n in names if n not in found]
    if missing:
        raise SGResolveError(missing, sorted(found))
    return [found[n] for n in names], names


def _verify_security_groups(conn, server, want):
    """Confirm the live server carries exactly the groups the operator chose.

    Reporting a posture that was not applied is worse than failing, so this
    re-reads the server instead of trusting the create call.
    """
    if not want:
        return
    try:
        fresh = conn.compute.get_server(server.id)
        got = sorted({g["name"] for g in (fresh.security_groups or [])})
    except Exception as e:  # noqa: BLE001
        warn(f"could not verify security groups: {e}")
        audit.warn("server.sg.unverified", id=server.id, error=str(e))
        return
    if got == sorted(want):
        out(f"[dim]security groups verified: {', '.join(got)}[/dim]")
        return
    err(f"security groups DO NOT match the plan: asked for "
        f"{', '.join(sorted(want))}, server has {', '.join(got) or '(none)'}")
    warn("Do not hand this VM over until the port's groups are corrected; "
         "'default' is world-open on this cluster.")
    audit.warn("server.sg.mismatch", id=server.id,
               want=",".join(sorted(want)), got=",".join(got))


def _reserve_port(conn, spec, sg_ids=None):
    """Reserve the next free internal IP as a dedicated port, retrying on race.

    `sg_ids` are attached to the port at creation: Nova ignores the payload's
    security_groups once a port is supplied, so this is the ONLY place the
    operator's choice can take effect on the static-IP path.

    Returns the port, or None if no IP could be reserved (caller falls back to
    Neutron auto-assignment).
    """
    net = spec["network"]
    ip = net.get("fixed_ip")
    if not ip:
        return None
    subnet = conn.network.get_subnet(net["subnet_id"])
    tried = set()
    for _ in range(5):
        if not ip:
            break
        try:
            kwargs = {}
            if sg_ids:
                kwargs["security_group_ids"] = list(sg_ids)
            port = conn.network.create_port(
                network_id=net["network_id"], name=f"{spec['name']}-port",
                fixed_ips=[{"subnet_id": net["subnet_id"], "ip_address": ip}],
                **kwargs)
            out(f"[green]Reserved port:[/green] {port.id} (fixed IP {ip})")
            audit.audit("port.reserve", id=port.id, ip=ip,
                        name=f"{spec['name']}-port",
                        groups=len(sg_ids or []))
            return port
        except os_exc.SDKException as e:  # IP already allocated / race
            warn(f"IP {ip} unavailable ({e}); recomputing next free address")
            tried.add(ip)
            ip = next_available_ip(conn, subnet, exclude=tried)
    warn("could not reserve a static IP; Neutron will auto-assign.")
    return None


def create_vm(conn, spec):
    # Resolve the chosen groups BEFORE anything is created: an unknown group
    # must abort the create, never degrade to Neutron's default.
    try:
        sg_ids, sg_names = _resolve_sg_ids(conn, spec)
    except SGResolveError as e:
        err(str(e))
        audit.warn("server.create.aborted", name=spec["name"],
                   reason="unresolved security groups",
                   groups=",".join(e.missing))
        return None
    port = _reserve_port(conn, spec, sg_ids)
    payload = build_payload(spec, conn=conn, port_id=port.id if port else None)
    out()
    out("[bold]Creating server...[/bold]")
    try:
        if spec.get("host"):
            server = PinnedServer.new(**payload).create(conn.compute)
        else:
            server = conn.compute.create_server(**payload)
        audit.audit("server.create", id=server.id, name=spec["name"],
                    keys=len(key_names(spec["security"])),
                    host=spec.get("host") or "scheduler")
    except Exception as e:  # noqa: BLE001
        err(f"server create failed: {e}")
        audit.warn("server.create.failed", name=spec["name"], error=str(e))
        _offer_rollback(conn, None, port)
        return None
    try:
        server = conn.compute.wait_for_server(server, wait=600)
        landed = getattr(server, "compute_host", None)
        out(f"[green]Server ACTIVE:[/green] {server.name} ({server.id})"
            + (f" on {landed}" if landed else ""))
        audit.audit("server.active", id=server.id, name=server.name,
                    host=landed or "?")
        if spec.get("host") and landed and landed != spec["host"]:
            warn(f"asked for host {spec['host']} but the server is on {landed}")
        _verify_security_groups(conn, server, sg_names)
    except Exception as e:  # noqa: BLE001
        err(f"server did not become active: {e}")
        audit.warn("server.active.failed", id=server.id, error=str(e))
        _offer_rollback(conn, server, port)
        return None

    if spec["security"].get("floating_ip"):
        try:
            out("[bold]Assigning floating IP...[/bold]")
            ip = conn.add_auto_ip(server, wait=True)
            out(f"[green]Floating IP:[/green] {ip}")
            audit.audit("floatingip.assign", server=server.id, ip=ip)
        except Exception as e:  # noqa: BLE001
            # The server is healthy; a floating-IP failure never rolls it back.
            err(f"floating IP assignment failed (server still running): {e}")
            audit.warn("floatingip.failed", server=server.id, error=str(e))

    out()
    out(f"[bold green]Done.[/bold green] Server {server.id}")
    cloud = spec.get("cloud")
    cloud_flag = f"--cloud {cloud} " if cloud else ""
    if not spec.get("disks"):  # planned disks get their own lines (cli)
        out(f"[dim]To add a data volume, run:[/dim]\n"
            f"  cld attachstorage {cloud_flag}--serverid {server.id}")
    return server


def _offer_rollback(conn, server, port=None):
    """Offer to delete partially-created resources. Defaults to KEEPING them.

    Reached only when server create/wait FAILED, so any `server` here is not a
    healthy ACTIVE VM. Pressing Enter keeps everything for inspection
    (default=False) -- the tool never deletes on an unattended keystroke
    (rc3 issue #112). Quitting here (q/Ctrl-D) also keeps them: confirm_destructive
    maps an Abort to False rather than letting it unwind past the cleanup (#116).
    """
    if not confirm_destructive("Roll back (delete the partially-created resources)?",
                               default=False):
        warn("Leaving resources in place for inspection.")
        return
    # Delete the server first so it releases the port, then the port.
    if server is not None:
        try:
            conn.compute.delete_server(server, ignore_missing=True)
            out("[dim]deleted server[/dim]")
            audit.audit("server.delete", id=getattr(server, "id", None),
                        reason="rollback")
        except Exception as e:  # noqa: BLE001
            warn(f"could not delete server: {e}")
    if port is not None:
        try:
            conn.network.delete_port(port, ignore_missing=True)
            out("[dim]deleted reserved port[/dim]")
            audit.audit("port.delete", id=getattr(port, "id", None),
                        reason="rollback")
        except Exception as e:  # noqa: BLE001
            warn(f"could not delete port: {e}")


def _disks_summary(disks):
    if not disks:
        return "(none)"
    sid = short_ids([d["id"] for d in disks])
    return ", ".join(f"{d.get('name') or '(unnamed)'} …{sid[d['id']]} "
                     f"{d.get('size', '?')} GB" + (" (bootable)" if d.get("bootable") else "")
                     for d in disks)


def print_summary(spec):
    header("Summary")
    rows = [
        ["name", spec["name"]],
        ["project", spec.get("project_name", "(current scope)")],
        ["availability zone", spec.get("az") or "(scheduler)"],
        ["compute host", spec.get("host") or "(scheduler)"],
        ["flavor", spec.get("flavor_name")],
        ["image", spec.get("image_name")],
        ["network/subnet", f"{spec['network']['network_name']} "
                           f"({'external' if spec['network']['external'] else 'tenant'})"],
        ["internal IP", spec["network"].get("fixed_ip") or "(auto-assigned)"],
        ["keypairs", ", ".join(key_names(spec["security"])) or "(none!)"],
        ["security groups", ", ".join(spec["security"].get("security_groups") or [])
                            or "(default)"],
        ["floating IP", "yes" if spec["security"].get("floating_ip") else "no"],
        ["data disks (after)", _disks_summary(spec.get("disks"))],
    ]
    render_table("VM to create", ["field", "value"], rows)

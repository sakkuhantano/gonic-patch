#!/usr/bin/env python3

import json
import subprocess
import time
import shutil
import os
import re
import signal
import tempfile
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


HOST = "127.0.0.1"
PORT = 8099

ASTERISK = shutil.which("asterisk") or "/usr/sbin/asterisk"
SUPERVISORCTL = shutil.which("supervisorctl") or "/usr/bin/supervisorctl"


# =============================================================
# Service yang boleh dikontrol dari Web UI
#
# Status Supervisor tetap menampilkan semua program.
# Tetapi START / STOP / RESTART hanya boleh untuk nama
# yang ada di whitelist ini.
# =============================================================

SERVICE_NAMES = {
    "asterisk",
    "aria2",
    "dsm",
    "slskd",
    "gonic",
    "adguardhome",
    "mitmproxy",
    "filebrowser",
    "nginx",
}



# =============================================================
# VPN MANAGER
# UI menggunakan backend yang sama dengan Container Services.
# Konfigurasi pilihan provider disimpan di /hostconfig agar
# tetap berlaku setelah container restart/recreate.
# =============================================================

ZEROTIER_ONE = shutil.which("zerotier-one") or "/usr/sbin/zerotier-one"
ZEROTIER_CLI = shutil.which("zerotier-cli") or "/usr/sbin/zerotier-cli"
TAILSCALED = shutil.which("tailscaled") or "/usr/sbin/tailscaled"
TAILSCALE_CLI = shutil.which("tailscale") or "/usr/bin/tailscale"
TAILSCALE_SOCKET = "/var/run/tailscale/tailscaled.sock"
VPN_CONFIG_FILE = os.environ.get(
    "VPN_MANAGER_CONFIG",
    "/var/lib/vpn-manager/vpn-manager.json"
)
VPN_PROVIDERS = ("zerotier", "tailscale", "none")

# QNAP host-network subnet-router rules.
# Keep these values aligned with the QNAP LAN and current ZeroTier network.
IPTABLES_LEGACY = shutil.which("iptables-legacy") or "iptables-legacy"
VPN_LAN_INTERFACE = "qvs0"
VPN_LAN_CIDR = "192.168.10.0/26"
VPN_LAN_IP = "192.168.10.2/32"
TAILSCALE_CLIENT_CIDR = "100.64.0.0/10"
ZEROTIER_CLIENT_CIDR = "10.147.20.0/24"
LEGACY_ZEROTIER_CLIENT_CIDR = "192.168.191.0/24"
ZEROTIER_RULE_PRIORITY = "20006"


def read_vpn_config():
    config = {
        "provider": str(os.environ.get("VPN_PROVIDER", "zerotier")).lower(),
        "zerotier_network_id": os.environ.get("ZEROTIER_NETWORK_ID", "").strip()
    }

    try:
        with open(VPN_CONFIG_FILE, "r") as handle:
            saved = json.load(handle)

        provider = str(saved.get("provider", config["provider"])).lower()
        if provider in VPN_PROVIDERS:
            config["provider"] = provider

        network_id = str(
            saved.get("zerotier_network_id", config["zerotier_network_id"])
        ).strip()

        if re.match(r"^[0-9a-fA-F]{16}$", network_id):
            config["zerotier_network_id"] = network_id
        else:
            config["zerotier_network_id"] = ""

    except FileNotFoundError:
        pass
    except Exception:
        # A damaged config must not prevent the rest of the container
        # or the management API from starting.
        pass

    if config["provider"] not in VPN_PROVIDERS:
        config["provider"] = "zerotier"

    return config


def write_vpn_config(provider, network_id):
    folder = os.path.dirname(VPN_CONFIG_FILE) or "."
    os.makedirs(folder, exist_ok=True)

    payload = {
        "provider": provider,
        "zerotier_network_id": network_id
    }

    fd, temporary = tempfile.mkstemp(
        prefix=".vpn-manager-",
        suffix=".tmp",
        dir=folder
    )

    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())

        os.chmod(temporary, 0o600)
        os.replace(temporary, VPN_CONFIG_FILE)

    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def run_command(args, timeout=10):
    try:
        result = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout
        )
        return {
            "returncode": result.returncode,
            "output": result.stdout.strip(),
            "error": result.stderr.strip()
        }
    except Exception as exc:
        return {
            "returncode": 1,
            "output": "",
            "error": str(exc)
        }


def find_process_ids(executable):
    found = []

    try:
        entries = os.listdir("/proc")
    except Exception:
        return found

    for entry in entries:
        if not entry.isdigit():
            continue

        try:
            with open(
                os.path.join("/proc", entry, "cmdline"),
                "rb"
            ) as handle:
                raw = handle.read()

            if not raw:
                continue

            argv = raw.decode("utf-8", "ignore").split("\x00")
            if not argv or not argv[0]:
                continue

            if os.path.basename(argv[0]) == executable:
                pid = int(entry)
                if pid != os.getpid():
                    found.append(pid)

        except Exception:
            continue

    return found


def stop_processes(executable):
    pids = find_process_ids(executable)

    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except Exception:
            pass

    deadline = time.time() + 10

    while time.time() < deadline:
        alive = [
            pid for pid in pids
            if os.path.exists("/proc/%s" % pid)
        ]

        if not alive:
            return

        time.sleep(0.2)

    for pid in pids:
        if os.path.exists("/proc/%s" % pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass


def tailscale_command(args, timeout=15):
    return run_command(
        [TAILSCALE_CLI, "--socket=" + TAILSCALE_SOCKET] + list(args),
        timeout
    )


def stop_vpn_provider(provider):
    if provider == "tailscale":
        tailscale_command(["down"], 10)
        stop_processes("tailscaled")

        try:
            if os.path.exists(TAILSCALE_SOCKET):
                os.unlink(TAILSCALE_SOCKET)
        except Exception:
            pass

    elif provider == "zerotier":
        # Stopping the daemon removes the ZeroTier virtual interface.
        # The node identity and memberships remain in the persistent
        # /var/lib/zerotier-one bind mount.
        stop_processes("zerotier-one")


def prepare_zerotier_tun_device():
    """
    Make /dev/net/tun accessible to the ZeroTier service before launch.

    The container entrypoint runs as root. Debian/Ubuntu ZeroTier packages
    may then drop the daemon privileges to the dedicated zerotier-one user.
    Use that account's actual primary GID instead of hard-coding UID/GID 999.
    """
    tun_device = "/dev/net/tun"

    if not os.path.exists(tun_device):
        return False, "%s tidak ditemukan; pastikan device di-mount ke container." % tun_device

    service_user = run_command(["id", "-u", "zerotier-one"], 3)

    if service_user["returncode"] == 0:
        service_group = run_command(["id", "-g", "zerotier-one"], 3)
        group_id = service_group["output"].strip()

        if not re.match(r"^[0-9]+$", group_id):
            return False, (
                "Tidak bisa membaca GID akun zerotier-one: " +
                (service_group["error"] or service_group["output"])
            )

        group_change = run_command(["chgrp", group_id, tun_device], 3)
        if group_change["returncode"] != 0:
            return False, (
                "Gagal mengatur group %s pada %s: %s" % (
                    group_id,
                    tun_device,
                    group_change["error"] or group_change["output"]
                )
            )

        permission_change = run_command(["chmod", "0660", tun_device], 3)
        if permission_change["returncode"] != 0:
            return False, (
                "Gagal mengatur permission %s: %s" % (
                    tun_device,
                    permission_change["error"] or permission_change["output"]
                )
            )

        return True, (
            "TUN device siap untuk akun zerotier-one (GID %s, mode 0660)." %
            group_id
        )

    # If the package has no dedicated service account, zerotier-one remains
    # root. Restrict the device to root rather than making it world-writable.
    owner_change = run_command(["chown", "root:root", tun_device], 3)
    if owner_change["returncode"] != 0:
        return False, (
            "Gagal mengatur owner root pada %s: %s" % (
                tun_device,
                owner_change["error"] or owner_change["output"]
            )
        )

    permission_change = run_command(["chmod", "0600", tun_device], 3)
    if permission_change["returncode"] != 0:
        return False, (
            "Gagal mengatur permission root pada %s: %s" % (
                tun_device,
                permission_change["error"] or permission_change["output"]
            )
        )

    return True, "TUN device siap untuk ZeroTier yang berjalan sebagai root (mode 0600)."


def start_zerotier(network_id):
    if not os.path.isfile(ZEROTIER_ONE) or not os.path.isfile(ZEROTIER_CLI):
        return {
            "ok": False,
            "error": "Binary ZeroTier tidak ditemukan. Rebuild image terlebih dahulu."
        }

    tun_ready, tun_message = prepare_zerotier_tun_device()
    if not tun_ready:
        return {
            "ok": False,
            "error": tun_message
        }

    os.makedirs("/var/lib/zerotier-one", exist_ok=True)

    if not find_process_ids("zerotier-one"):
        log = open("/var/log/app_logs/zerotier-one.log", "a")
        try:
            subprocess.Popen(
                [ZEROTIER_ONE, "-d"],
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True
            )
        finally:
            log.close()

    info = {"returncode": 1, "output": "", "error": ""}
    for _ in range(30):
        info = run_command([ZEROTIER_CLI, "info"], 3)
        if info["returncode"] == 0:
            break
        time.sleep(1)

    if info["returncode"] != 0:
        return {
            "ok": False,
            "error": info["error"] or "ZeroTier daemon belum merespons."
        }

    join_result = None

    if network_id:
        join_result = run_command(
            [ZEROTIER_CLI, "join", network_id],
            15
        )

        if join_result["returncode"] != 0:
            message = join_result["error"] or join_result["output"]
            if "already" not in message.lower():
                return {
                    "ok": False,
                    "error": message or "Gagal join network ZeroTier.",
                    "info": info["output"]
                }

    return {
        "ok": True,
        "provider": "zerotier",
        "message": "Daemon ZeroTier aktif. " + tun_message,
        "tun_device": tun_message,
        "info": info["output"],
        "join": (
            (join_result["output"] or join_result["error"])
            if join_result else ""
        )
    }


def start_tailscale():
    if not os.path.isfile(TAILSCALED) or not os.path.isfile(TAILSCALE_CLI):
        return {
            "ok": False,
            "error": "Binary Tailscale tidak ditemukan. Rebuild image terlebih dahulu."
        }

    os.makedirs("/var/lib/tailscale", exist_ok=True)
    os.makedirs("/var/run/tailscale", exist_ok=True)

    if not find_process_ids("tailscaled"):
        log = open("/var/log/app_logs/tailscaled.log", "a")
        try:
            subprocess.Popen(
                [
                    TAILSCALED,
                    "--state=/var/lib/tailscale/tailscaled.state",
                    "--socket=" + TAILSCALE_SOCKET,
                    "--tun=tun"
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True
            )
        finally:
            log.close()

    ready = False
    for _ in range(30):
        check = tailscale_command(["status"], 3)
        check_text = (check["error"] + " " + check["output"]).lower()
        if (
            check["returncode"] == 0
            or "needs login" in check_text
            or "logged out" in check_text
            or (
                os.path.exists(TAILSCALE_SOCKET)
                and bool(find_process_ids("tailscaled"))
            )
        ):
            ready = True
            break
        time.sleep(1)

    if not ready:
        return {
            "ok": False,
            "error": check["error"] or "tailscaled belum siap."
        }

    hostname = os.environ.get(
        "TAILSCALE_HOSTNAME",
        "qnap-ubuntu-services"
    ).strip() or "qnap-ubuntu-services"

    up_args = [
        "up",
        "--hostname=" + hostname,
        "--accept-dns=false",
        "--advertise-routes=192.168.10.0/26"
    ]

    authkey = os.environ.get("TAILSCALE_AUTHKEY", "").strip()
    if authkey:
        up_args.append("--authkey=" + authkey)

    up = tailscale_command(up_args, 60)

    # A daemon that is running but still needs browser authentication
    # is a valid state. Return the login URL/output to the UI.
    status = tailscale_command(["status", "--json"], 10)
    backend_state = ""

    if status["returncode"] == 0:
        try:
            status_json = json.loads(status["output"])
            backend_state = str(status_json.get("BackendState", ""))
        except Exception:
            pass

    login_url = ""
    match = re.search(
        r"https://login\.tailscale\.com/[^\s\"']+",
        up["output"] + "\n" + up["error"]
    )
    if match:
        login_url = match.group(0).rstrip(".,)")

    daemon_ready = bool(find_process_ids("tailscaled"))
    needs_login = (
        backend_state.lower() in ("needslogin", "needs login")
        or bool(login_url)
    )

    if up["returncode"] != 0 and not needs_login:
        return {
            "ok": False,
            "error": up["error"] or up["output"] or "Perintah tailscale up gagal."
        }

    if not daemon_ready:
        return {
            "ok": False,
            "error": "tailscaled tidak berjalan setelah perintah start."
        }

    return {
        "ok": daemon_ready,
        "provider": "tailscale",
        "message": (
            "Tailscale aktif, menunggu autentikasi."
            if needs_login else "Tailscale daemon aktif."
        ),
        "backend_state": backend_state,
        "login_url": login_url,
        "output": up["output"],
        "error": up["error"] if up["returncode"] != 0 else ""
    }



def _iptables_nat_rule_exists(rule):
    check = run_command(
        [IPTABLES_LEGACY, "-t", "nat", "-C", "POSTROUTING"] + list(rule),
        5
    )
    return check["returncode"] == 0


def _ensure_iptables_nat_rule(rule, description):
    if _iptables_nat_rule_exists(rule):
        return True, description + " sudah ada."

    result = run_command(
        [IPTABLES_LEGACY, "-t", "nat", "-I", "POSTROUTING", "1"] + list(rule),
        5
    )
    if result["returncode"] == 0:
        return True, description + " dipasang."

    return False, (
        "Gagal memasang " + description + ": " +
        (result["error"] or result["output"] or "iptables-legacy error")
    )


def _remove_iptables_nat_rule(rule, description):
    removed = 0

    # Bounded cleanup also removes duplicates left by older manual commands.
    for _ in range(16):
        if not _iptables_nat_rule_exists(rule):
            if removed:
                return True, description + " dihapus (%s rule)." % removed
            return True, description + " tidak aktif."

        result = run_command(
            [IPTABLES_LEGACY, "-t", "nat", "-D", "POSTROUTING"] + list(rule),
            5
        )
        if result["returncode"] != 0:
            return False, (
                "Gagal menghapus " + description + ": " +
                (result["error"] or result["output"] or "iptables-legacy error")
            )
        removed += 1

    if _iptables_nat_rule_exists(rule):
        return False, description + " masih memiliki duplikasi setelah 16 percobaan."

    return True, description + " dihapus (%s rule)." % removed


def _zerotier_policy_rule_exists():
    result = run_command(["ip", "-4", "rule", "show"], 5)
    if result["returncode"] != 0:
        return False

    marker = (
        "from 192.168.10.2 to 10.147.20.0/24 lookup main"
    )
    return any(
        line.strip().startswith(ZEROTIER_RULE_PRIORITY + ":") and marker in line
        for line in result["output"].splitlines()
    )


def _ensure_zerotier_policy_rule():
    if _zerotier_policy_rule_exists():
        return True, "ZeroTier policy-routing exception sudah ada."

    result = run_command(
        [
            "ip", "-4", "rule", "add",
            "priority", ZEROTIER_RULE_PRIORITY,
            "from", VPN_LAN_IP,
            "to", ZEROTIER_CLIENT_CIDR,
            "lookup", "main"
        ],
        5
    )
    if result["returncode"] == 0:
        run_command(["ip", "route", "flush", "cache"], 5)
        return True, "ZeroTier policy-routing exception dipasang."

    # The rule may have been added by another concurrent call.
    if _zerotier_policy_rule_exists():
        return True, "ZeroTier policy-routing exception sudah ada."

    return False, (
        "Gagal memasang ZeroTier policy-routing exception: " +
        (result["error"] or result["output"] or "ip rule error")
    )


def _remove_zerotier_policy_rule():
    removed = 0
    command = [
        "ip", "-4", "rule", "del",
        "priority", ZEROTIER_RULE_PRIORITY,
        "from", VPN_LAN_IP,
        "to", ZEROTIER_CLIENT_CIDR,
        "lookup", "main"
    ]

    # Bounded cleanup avoids leaving duplicate copies of this exact rule.
    for _ in range(8):
        if not _zerotier_policy_rule_exists():
            if removed:
                run_command(["ip", "route", "flush", "cache"], 5)
                return True, "ZeroTier policy-routing exception dihapus."
            return True, "ZeroTier policy-routing exception tidak aktif."

        result = run_command(command, 5)
        if result["returncode"] != 0:
            if not _zerotier_policy_rule_exists():
                break
            return False, (
                "Gagal menghapus ZeroTier policy-routing exception: " +
                (result["error"] or result["output"] or "ip rule error")
            )
        removed += 1

    if _zerotier_policy_rule_exists():
        return False, "ZeroTier policy-routing exception masih tersisa."

    if removed:
        run_command(["ip", "route", "flush", "cache"], 5)
    return True, "ZeroTier policy-routing exception dihapus."


def sync_vpn_network_rules(force_none=False, lan_wait_seconds=15):
    """
    Apply only the subnet-router rules for the VPN daemon that is running.

    force_none=True is used when the Web UI explicitly selects Disabled.
    It removes all VPN rules even if a daemon is slow to exit or qvs0 is
    temporarily unavailable.
    """
    if force_none:
        tailscale_running = False
        zerotier_running = False
    else:
        tailscale_running = bool(find_process_ids("tailscaled"))
        zerotier_running = bool(find_process_ids("zerotier-one"))

    if tailscale_running and zerotier_running:
        return {
            "ok": False,
            "provider": "conflict",
            "error": (
                "Tailscale dan ZeroTier terdeteksi berjalan bersamaan. "
                "Network rules tidak diubah untuk menghindari routing bercampur."
            )
        }

    provider = (
        "tailscale" if tailscale_running
        else "zerotier" if zerotier_running
        else "none"
    )

    # qvs0 is needed only when installing an active provider's LAN rule.
    # Cleanup must still work if the interface is temporarily unavailable.
    if provider != "none":
        lan_ready = False
        try:
            wait_seconds = max(1, min(int(lan_wait_seconds), 180))
        except (TypeError, ValueError):
            wait_seconds = 15

        for _ in range(wait_seconds):
            check = run_command(["ip", "link", "show", VPN_LAN_INTERFACE], 3)
            if check["returncode"] == 0:
                lan_ready = True
                break
            time.sleep(1)

        if not lan_ready:
            return {
                "ok": False,
                "provider": provider,
                "error": "Interface QNAP %s belum tersedia." % VPN_LAN_INTERFACE
            }

    tailscale_nat = [
        "-s", TAILSCALE_CLIENT_CIDR,
        "-d", VPN_LAN_CIDR,
        "-o", VPN_LAN_INTERFACE,
        "-j", "MASQUERADE"
    ]
    zerotier_nat = [
        "-s", ZEROTIER_CLIENT_CIDR,
        "-d", VPN_LAN_CIDR,
        "-o", VPN_LAN_INTERFACE,
        "-j", "MASQUERADE"
    ]
    legacy_zerotier_nat = [
        "-s", LEGACY_ZEROTIER_CLIENT_CIDR,
        "-d", VPN_LAN_CIDR,
        "-o", VPN_LAN_INTERFACE,
        "-j", "MASQUERADE"
    ]

    messages = []
    errors = []

    # Always remove the obsolete NAT rule from the retired ZeroTier network.
    ok, message = _remove_iptables_nat_rule(
        legacy_zerotier_nat, "Legacy ZeroTier subnet NAT"
    )
    messages.append(message)
    if not ok:
        errors.append(message)

    if provider == "tailscale":
        ok, message = _remove_iptables_nat_rule(
            zerotier_nat, "ZeroTier subnet NAT"
        )
        messages.append(message)
        if not ok:
            errors.append(message)

        ok, message = _remove_zerotier_policy_rule()
        messages.append(message)
        if not ok:
            errors.append(message)

        ok, message = _ensure_iptables_nat_rule(
            tailscale_nat, "Tailscale subnet NAT"
        )
        messages.append(message)
        if not ok:
            errors.append(message)

    elif provider == "zerotier":
        ok, message = _remove_iptables_nat_rule(
            tailscale_nat, "Tailscale subnet NAT"
        )
        messages.append(message)
        if not ok:
            errors.append(message)

        ok, message = _ensure_iptables_nat_rule(
            zerotier_nat, "ZeroTier subnet NAT"
        )
        messages.append(message)
        if not ok:
            errors.append(message)

        ok, message = _ensure_zerotier_policy_rule()
        messages.append(message)
        if not ok:
            errors.append(message)

    else:
        # Disabled: explicitly remove every VPN rule, including the
        # special ZeroTier policy-routing exception and legacy NAT rule.
        ok, message = _remove_iptables_nat_rule(
            tailscale_nat, "Tailscale subnet NAT"
        )
        messages.append(message)
        if not ok:
            errors.append(message)

        ok, message = _remove_iptables_nat_rule(
            zerotier_nat, "ZeroTier subnet NAT"
        )
        messages.append(message)
        if not ok:
            errors.append(message)

        ok, message = _remove_zerotier_policy_rule()
        messages.append(message)
        if not ok:
            errors.append(message)

    return {
        "ok": not errors,
        "provider": provider,
        "output": " ".join(messages),
        "error": "; ".join(errors)
    }


def get_vpn_status():
    config = read_vpn_config()

    zerotier_running = bool(find_process_ids("zerotier-one"))
    tailscale_running = bool(find_process_ids("tailscaled"))

    zerotier_info = ""
    zerotier_networks = ""
    if zerotier_running:
        info = run_command([ZEROTIER_CLI, "info"], 5)
        zerotier_info = info["output"] or info["error"]

        networks = run_command([ZEROTIER_CLI, "listnetworks"], 5)
        zerotier_networks = networks["output"] or networks["error"]

    tailscale_state = ""
    tailscale_ips = []
    tailscale_self = {}
    if tailscale_running:
        status = tailscale_command(["status", "--json"], 5)
        if status["returncode"] == 0:
            try:
                status_json = json.loads(status["output"])
                tailscale_state = str(status_json.get("BackendState", ""))
                tailscale_self = status_json.get("Self") or {}
                tailscale_ips = tailscale_self.get("TailscaleIPs") or []
            except Exception:
                tailscale_state = status["output"]
        else:
            tailscale_state = status["error"]

    active = (
        "tailscale" if tailscale_running
        else "zerotier" if zerotier_running
        else "none"
    )

    return {
        "ok": True,
        "provider": config["provider"],
        "zerotier_network_id": config["zerotier_network_id"],
        "active": active,
        "zerotier": {
            "running": zerotier_running,
            "info": zerotier_info,
            "networks": zerotier_networks
        },
        "tailscale": {
            "running": tailscale_running,
            "state": tailscale_state,
            "hostname": tailscale_self.get("HostName", ""),
            "ips": tailscale_ips
        }
    }


def apply_vpn_provider(provider, network_id):
    provider = str(provider or "").lower().strip()
    network_id = str(network_id or "").strip()

    if provider not in VPN_PROVIDERS:
        return {
            "ok": False,
            "error": "Provider tidak valid. Pilih ZeroTier, Tailscale, atau Disabled."
        }

    if provider == "zerotier":
        if network_id and not re.match(r"^[0-9a-fA-F]{16}$", network_id):
            return {
                "ok": False,
                "error": "Network ID ZeroTier harus tepat 16 karakter heksadesimal."
            }
    else:
        # The ZeroTier network ID is retained when switching to another
        # provider so it does not need to be typed again later.
        network_id = read_vpn_config()["zerotier_network_id"]

    # Persist the requested selection before stopping the current VPN.
    # If the config volume is unavailable, keep the existing connection up.
    try:
        write_vpn_config(provider, network_id)
    except Exception as exc:
        return {
            "ok": False,
            "error": "Gagal menyimpan konfigurasi VPN: " + str(exc)
        }

    # Always stop both daemons first so only one VPN remains active.
    stop_vpn_provider("tailscale")
    stop_vpn_provider("zerotier")

    if provider == "none":
        result = {
            "ok": True,
            "provider": "none",
            "message": "VPN dinonaktifkan."
        }
    elif provider == "zerotier":
        result = start_zerotier(network_id)
    else:
        result = start_tailscale()

    # Apply/clean subnet-router rules on every switch, based on the daemon
    # that is actually running (not only the saved provider selection).
    rules = sync_vpn_network_rules(force_none=(provider == "none"))
    result["network_rules_ok"] = bool(rules.get("ok"))

    rule_output = rules.get("output", "")
    if not rules.get("ok"):
        rule_error = rules.get("error") or "unknown error"
        rule_output = "WARNING: network rules belum lengkap: " + rule_error
        result["ok"] = False
        existing_error = str(result.get("error", "")).strip()
        result["error"] = (
            existing_error + " | " + rule_error
            if existing_error else rule_error
        )

    if rule_output:
        existing_output = str(result.get("output", "")).strip()
        result["output"] = (
            existing_output + " | " + rule_output
            if existing_output else rule_output
        )

    return result


def initialize_vpn_from_config():
    config = read_vpn_config()

    if config["provider"] == "none":
        rules = sync_vpn_network_rules(force_none=True)
        if rules.get("ok"):
            print("[VPN] Disabled: %s" % rules.get("output", "network rules cleaned"))
        else:
            print("[VPN] DISABLED RULE CLEANUP ERROR: %s" % (
                rules.get("error", "Unknown error")
            ))
        return

    if config["provider"] == "zerotier":
        result = start_zerotier(config["zerotier_network_id"])
    else:
        result = start_tailscale()

    if result.get("ok"):
        print("[VPN] %s: %s" % (
            config["provider"],
            result.get("message", "started")
        ))
    else:
        print("[VPN] ERROR: %s" % result.get("error", "Unknown error"))



# =============================================================
# Asterisk
# =============================================================

def run_asterisk(command):
    try:
        p = subprocess.run(
            [ASTERISK, "-rx", command],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=5
        )

        output = p.stdout.strip()
        error = p.stderr.strip()

        if p.returncode != 0:
            return "", error or (
                "asterisk exit code %s" % p.returncode
            )

        return output, ""

    except Exception as e:
        return "", str(e)


# =============================================================
# PJSIP Endpoint Parser
# =============================================================

def parse_pjsip_endpoints(text):
    result = []
    current = None

    for raw_line in text.splitlines():

        line = raw_line.strip()

        if not line:
            continue

        # -----------------------------------------------------
        # Endpoint
        # -----------------------------------------------------

        if line.startswith("Endpoint:"):

            parts = line.split()

            if len(parts) < 3:
                continue

            endpoint = parts[1]

            # Buang header tabel
            if endpoint.startswith("<"):
                continue

            state_parts = parts[2:]

            # Contoh:
            #
            # Endpoint: 210  Not in use  0 of inf
            #
            # Buang angka sebelum "of"
            if "of" in state_parts:
                idx = state_parts.index("of")

                if idx > 0:
                    state_parts = state_parts[:idx - 1]

            state = " ".join(state_parts).strip()

            if not state:
                state = "Unknown"

            current = {
                "endpoint": endpoint,
                "available": False,
                "state": state,
                "contact": "",
                "transport": ""
            }

            result.append(current)

            continue

        # -----------------------------------------------------
        # Contact
        # -----------------------------------------------------

        if line.startswith("Contact:") and current:

            contact_value = line[len("Contact:"):].strip()

            # Contoh:
            #
            # 203/sip:203@192.168.10.20:xxxxx
            #
            # atau:
            #
            # 202/sip:202@192.168.10.20:xxxxx;transport=tcp

            if "/sip:" in contact_value:

                contact = contact_value.split("/", 1)[1]

                current["contact"] = contact

                # -------------------------------------------------
                # Deteksi transport dari Contact URI
                # -------------------------------------------------

                contact_lower = contact.lower()

                if ";transport=tcp" in contact_lower:

                    current["transport"] = "TCP"

                elif ";transport=udp" in contact_lower:

                    current["transport"] = "UDP"

                elif ";transport=tls" in contact_lower:

                    current["transport"] = "TLS"

                elif not current["transport"]:

                    # SIP URI tanpa transport parameter:
                    # default = UDP
                    current["transport"] = "UDP"

            continue

        # -----------------------------------------------------
        # Transport
        # -----------------------------------------------------

        if line.startswith("Transport:") and current:

            transport_value = line[len("Transport:"):].strip()

            # Contoh:
            #
            # transport-udp 0.0.0.0:5060
            # transport-tcp 0.0.0.0:5060

            first = (
                transport_value.split()[0]
                if transport_value
                else ""
            )

            if first.startswith("transport-"):

                transport = first[
                    len("transport-"):
                ].upper()

            else:

                transport = first.upper()

            # Transport dari endpoint menjadi fallback.
            # Kalau Contact sudah memberikan transport aktual,
            # jangan menimpanya.

            if not current["transport"]:

                current["transport"] = transport

            continue

    return result


# =============================================================
# PJSIP Contact Parser
# =============================================================

def parse_pjsip_contacts(text):
    result = []

    for line in text.splitlines():

        line = line.strip()

        if not line:
            continue

        if line.startswith("Contact:"):
            line = line[len("Contact:"):].strip()

        if line.startswith("Objects found:"):
            continue

        parts = line.split()

        if len(parts) < 2:
            continue

        contact = parts[0]

        if "/sip:" not in contact:
            continue

        endpoint = contact.split("/", 1)[0]

        status = "Unknown"
        latency = None

        for i, part in enumerate(parts[1:], start=1):

            value = part.lower()

            if value in (
                "avail",
                "unavail",
                "unknown",
                "unreachable",
                "lagged"
            ):

                status = part

                # Format:
                #
                # Avail 6.878
                #

                if value == "avail" and i + 1 < len(parts):

                    try:
                        latency = float(parts[i + 1])
                    except ValueError:
                        latency = None

                break

        available = status.lower() == "avail"

        # -----------------------------------------------------
        # Detect transport from runtime Contact
        # -----------------------------------------------------

        contact_lower = contact.lower()

        if ";transport=tcp" in contact_lower:

            transport = "TCP"

        elif ";transport=udp" in contact_lower:

            transport = "UDP"

        else:

            # SIP URI without transport parameter uses UDP
            # as the default transport.

            transport = "UDP"

        result.append({
            "endpoint": endpoint,
            "contact": contact,
            "available": available,
            "status": status,
            "latency": latency,
            "transport": transport
        })

    return result


# =============================================================
# chan_sip Peer Parser
# =============================================================

def parse_sip_peers(text):
    result = []

    for line in text.splitlines():

        line = line.strip()

        if not line:
            continue

        if line.startswith("Name/username"):
            continue

        if line.startswith("---"):
            continue

        if line.startswith("sip peers"):
            continue

        if line.startswith("objects found"):
            continue

        parts = line.split()

        if len(parts) < 2:
            continue

        name = parts[0]

        # Skip summary / non-peer lines
        if "/" not in name:
            continue

        result.append({
            "peer": name,
            "host": parts[1] if len(parts) > 1 else "",
            "status": parts[-1] if parts else ""
        })

    return result


# =============================================================
# Channel Parser
# =============================================================

def parse_channels(text):
    result = []

    for line in text.splitlines():

        line = line.strip()

        if not line:
            continue

        if line.startswith("Channel"):
            continue

        if line.startswith("---"):
            continue

        if (
            " active channel" in line
            or " active channels" in line
        ):
            continue

        parts = line.split()

        if len(parts) < 2:
            continue

        channel = parts[0]

        if not (
            channel.startswith("PJSIP/")
            or channel.startswith("SIP/")
            or channel.startswith("Local/")
        ):
            continue

        result.append({
            "channel": channel,
            "state": parts[1] if len(parts) > 1 else "",
            "application": parts[4] if len(parts) > 4 else ""
        })

    return result


# =============================================================
# Supervisor Service Status
# =============================================================

def get_service_status():

    try:

        p = subprocess.run(
            [SUPERVISORCTL, "status"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=10
        )

        output = p.stdout.strip()
        error = p.stderr.strip()

        services = []

        for line in output.splitlines():

            line = line.strip()

            if not line:
                continue

            parts = line.split(None, 3)

            if len(parts) < 2:
                continue

            name = parts[0]
            state = parts[1]

            info = ""

            if len(parts) >= 4:
                info = parts[3]

            services.append({
                "name": name,
                "state": state,
                "info": info,
                "allowed": name in SERVICE_NAMES
            })

        return {
            "ok": True,
            "supervisorctl": SUPERVISORCTL,
            "services": services,
            "vpn": get_vpn_status(),
            "error": error
        }

    except Exception as e:

        return {
            "ok": False,
            "supervisorctl": SUPERVISORCTL,
            "services": [],
            "error": str(e)
        }


# =============================================================
# Supervisor Service Control
# =============================================================

def control_service(action, service):

    # ---------------------------------------------------------
    # Validasi action
    # ---------------------------------------------------------

    if action not in (
        "start",
        "stop",
        "restart"
    ):

        return {
            "ok": False,
            "error": "Action tidak diizinkan"
        }


    # ---------------------------------------------------------
    # Validasi service
    # ---------------------------------------------------------

    if service not in SERVICE_NAMES:

        return {
            "ok": False,
            "error": "Service tidak diizinkan: %s" % service
        }


    # ---------------------------------------------------------
    # Jalankan supervisorctl
    # ---------------------------------------------------------

    try:

        p = subprocess.run(
            [
                SUPERVISORCTL,
                action,
                service
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=30
        )

        output = p.stdout.strip()
        error = p.stderr.strip()

        return {
            "ok": p.returncode == 0,
            "service": service,
            "action": action,
            "output": output,
            "error": error
        }

    except subprocess.TimeoutExpired:

        return {
            "ok": False,
            "service": service,
            "action": action,
            "error": "Supervisor command timeout"
        }

    except Exception as e:

        return {
            "ok": False,
            "service": service,
            "action": action,
            "error": str(e)
        }


# =============================================================
# Asterisk Status
# =============================================================

def get_status():

    endpoint_text, endpoint_error = run_asterisk(
        "pjsip show endpoints"
    )

    contact_text, contact_error = run_asterisk(
        "pjsip show contacts"
    )

    sip_text, sip_error = run_asterisk(
        "sip show peers"
    )

    channel_text, channel_error = run_asterisk(
        "core show channels"
    )

    pjsip = parse_pjsip_endpoints(endpoint_text)

    contacts = parse_pjsip_contacts(contact_text)

    sip = parse_sip_peers(sip_text)

    channels = parse_channels(channel_text)


    # =========================================================
    # Endpoint availability ditentukan dari PJSIP Contact.
    #
    # Contact Avail  -> endpoint Available
    # Tidak ada Avail -> endpoint Offline
    #
    # Latency TIDAK ditempelkan ke Endpoint.
    # Latency tetap berada di Contact.
    # =========================================================

    contact_status = {}
    contact_transport = {}


    for contact in contacts:

        endpoint = contact["endpoint"]


        # -----------------------------------------------------
        # Availability
        # -----------------------------------------------------

        if endpoint not in contact_status:
            contact_status[endpoint] = False

        if contact["available"]:
            contact_status[endpoint] = True


        # -----------------------------------------------------
        # Transport
        #
        # Ambil dari runtime PJSIP Contact.
        # Ini lebih reliable daripada:
        # "pjsip show endpoints"
        # karena Contact URI di sana bisa terpotong.
        # -----------------------------------------------------

        transport = contact.get(
            "transport",
            ""
        )

        if transport:
            contact_transport[endpoint] = transport


    # =========================================================
    # Merge ke PJSIP endpoint
    # =========================================================

    for endpoint in pjsip:

        name = endpoint["endpoint"]


        # Availability
        endpoint["available"] = contact_status.get(
            name,
            False
        )


        # Transport
        endpoint["transport"] = contact_transport.get(
            name,
            ""
        )


    # =========================================================
    # Errors
    # =========================================================

    errors = {}


    if endpoint_error:
        errors["pjsip_endpoints"] = endpoint_error

    if contact_error:
        errors["pjsip_contacts"] = contact_error

    if sip_error:
        errors["sip"] = sip_error

    if channel_error:
        errors["channels"] = channel_error


    return {
        "ok": True,
        "timestamp": int(time.time()),
        "asterisk_binary": ASTERISK,

        "pjsip": pjsip,

        "contacts": contacts,

        "sip": sip,

        "channels": channels,

        "errors": errors
    }


# =============================================================
# HTTP Handler
# =============================================================

class Handler(BaseHTTPRequestHandler):

    # ---------------------------------------------------------
    # Helper JSON response
    # ---------------------------------------------------------

    def send_json(self, data, status=200):

        body = json.dumps(
            data,
            ensure_ascii=False
        ).encode("utf-8")


        self.send_response(status)

        self.send_header(
            "Content-Type",
            "application/json; charset=utf-8"
        )

        self.send_header(
            "Content-Length",
            str(len(body))
        )

        self.send_header(
            "Cache-Control",
            "no-cache"
        )

        self.end_headers()

        self.wfile.write(body)


    # ---------------------------------------------------------
    # GET
    # ---------------------------------------------------------

    def do_GET(self):

        path = self.path.split("?", 1)[0]


        # =====================================================
        # Existing Asterisk API
        # =====================================================

        if path in (
            "/api/status",
            "/asterisk-api/api/status"
        ):

            data = get_status()

            self.send_json(data)

            return


        # =====================================================
        # Service Status
        # =====================================================

        if path in (
            "/services/status",
            "/asterisk-api/services/status"
        ):

            data = get_service_status()

            self.send_json(data)

            return


        # =====================================================
        # VPN Status
        # =====================================================

        if path in (
            "/vpn/status",
            "/services/vpn/status",
            "/asterisk-api/vpn/status"
        ):

            self.send_json(get_vpn_status())

            return


        # =====================================================
        # 404
        # =====================================================

        self.send_response(404)
        self.end_headers()


    # ---------------------------------------------------------
    # POST
    # ---------------------------------------------------------

    def do_POST(self):

        path = self.path.split("?", 1)[0]


        # =====================================================
        # Service Control
        # =====================================================

        if path in (
            "/services/control",
            "/asterisk-api/services/control"
        ):

            try:

                content_length = int(
                    self.headers.get(
                        "Content-Length",
                        "0"
                    )
                )


                if content_length <= 0:

                    self.send_json(
                        {
                            "ok": False,
                            "error": "Request body kosong"
                        },
                        400
                    )

                    return


                # Safety limit
                if content_length > 4096:

                    self.send_json(
                        {
                            "ok": False,
                            "error": "Request terlalu besar"
                        },
                        413
                    )

                    return


                raw = self.rfile.read(
                    content_length
                )


                data = json.loads(
                    raw.decode("utf-8")
                )


                action = str(
                    data.get(
                        "action",
                        ""
                    )
                ).lower().strip()


                service = str(
                    data.get(
                        "service",
                        ""
                    )
                ).strip()


                if service == "vpn":
                    if action not in ("apply", "switch"):
                        result = {
                            "ok": False,
                            "error": "Action VPN tidak diizinkan"
                        }
                    else:
                        result = apply_vpn_provider(
                            data.get("provider"),
                            data.get("network_id", "")
                        )
                else:
                    result = control_service(
                        action,
                        service
                    )


                self.send_json(
                    result,
                    200 if result.get("ok") else 400
                )

                return


            except json.JSONDecodeError:

                self.send_json(
                    {
                        "ok": False,
                        "error": "JSON tidak valid"
                    },
                    400
                )

                return


            except Exception as e:

                self.send_json(
                    {
                        "ok": False,
                        "error": str(e)
                    },
                    400
                )

                return


        # =====================================================
        # VPN Control
        # =====================================================

        if path in (
            "/vpn/control",
            "/services/vpn/control",
            "/asterisk-api/vpn/control"
        ):

            try:

                content_length = int(
                    self.headers.get("Content-Length", "0")
                )

                if content_length <= 0:
                    self.send_json(
                        {"ok": False, "error": "Request body kosong"},
                        400
                    )
                    return

                if content_length > 4096:
                    self.send_json(
                        {"ok": False, "error": "Request terlalu besar"},
                        413
                    )
                    return

                raw = self.rfile.read(content_length)
                data = json.loads(raw.decode("utf-8"))

                provider = str(data.get("provider", "")).lower().strip()
                network_id = str(data.get("network_id", "")).strip()

                result = apply_vpn_provider(provider, network_id)

                self.send_json(
                    result,
                    200 if result.get("ok") else 400
                )
                return

            except json.JSONDecodeError:
                self.send_json(
                    {"ok": False, "error": "JSON tidak valid"},
                    400
                )
                return

            except Exception as exc:
                self.send_json(
                    {"ok": False, "error": str(exc)},
                    400
                )
                return


        # =====================================================
        # 404
        # =====================================================

        self.send_response(404)
        self.end_headers()


    # ---------------------------------------------------------
    # Logging dimatikan
    # ---------------------------------------------------------

    def log_message(self, format, *args):
        return


# =============================================================
# Main
# =============================================================

if __name__ == "__main__":

    if "--init-vpn" in sys.argv:
        initialize_vpn_from_config()
        sys.exit(0)

    if "--sync-vpn-rules" in sys.argv:
        saved_provider = read_vpn_config()["provider"]
        result = sync_vpn_network_rules(
            force_none=(saved_provider == "none"),
            lan_wait_seconds=120
        )
        if result.get("ok"):
            print("[VPN] %s: %s" % (
                result.get("provider", "unknown"),
                result.get("output", "network rules synchronized")
            ))
            sys.exit(0)

        print("[VPN] NETWORK RULE ERROR: %s" % (
            result.get("error", "Unknown error")
        ))
        sys.exit(1)

    print(
        "[Asterisk Monitor] Starting..."
    )

    print(
        "[Asterisk Monitor] Binary:",
        ASTERISK
    )

    print(
        "[Asterisk Monitor] Supervisor:",
        SUPERVISORCTL
    )

    print(
        "[Asterisk Monitor] HTTP:",
        HOST,
        PORT
    )

    print(
        "[Asterisk Monitor] Service control:",
        ", ".join(sorted(SERVICE_NAMES))
    )


    server = HTTPServer(
        (HOST, PORT),
        Handler
    )

    server.serve_forever()
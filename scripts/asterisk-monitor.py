#!/usr/bin/env python3

import json
import subprocess
import time
import shutil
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
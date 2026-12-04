"""Re-issue the webhook TLS certificate for THIS PC's LAN IP, and open the
firewall so the phone can deliver incoming-SMS webhooks.

WHY YOU NEED THIS
-----------------
Sending uses an OUTGOING call from this PC to the phone, so it works anywhere.
Receiving a reply is the opposite: the phone's SMS Gateway app pushes the
incoming SMS to this PC over HTTPS. For that it must (a) reach this PC on the
webhook port through the firewall, and (b) trust the TLS certificate, which is
only valid for ONE specific IP. The certificate shipped in the package was
issued for the PC it was built on - on any other PC (a different IP) the phone
refuses the connection and replies never arrive.

Run this ONCE on each PC where the tool is installed, and again if the PC's IP
changes (a DHCP reservation on the router avoids that). It will:
  1. Work out this PC's LAN IP on the route to the phone (from config.json).
  2. Generate a fresh server.key + CSR for that IP.
  3. Get it signed by the SMS Gate CA and save server.crt.
  4. Open the Windows firewall for the webhook port.

Usage:
  python setup_webhook.py            # do it for real
  python setup_webhook.py --dry-run  # show the IP + CSR, don't contact the CA
"""

import ipaddress
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

BASE_DIR = Path(__file__).resolve().parent
CONFIG = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
GATEWAY = CONFIG["gateway"]
WEBHOOK_PORT = int(CONFIG["webhook"]["port"])
CERT_FILE = BASE_DIR / CONFIG["webhook"].get("certfile", "server.crt")
KEY_FILE = BASE_DIR / CONFIG["webhook"].get("keyfile", "server.key")
CSR_FILE = BASE_DIR / "server.csr"

CA_URL = "https://ca.sms-gate.app/api/v1/csr"
POLL_SECONDS = 3
POLL_TRIES = 30  # ~90s


def detect_ip():
    """This PC's LAN IP on the route to the phone (falls back to the primary)."""
    host = GATEWAY.get("host") or ""
    port = int(GATEWAY.get("port") or 80)
    targets = []
    if host:
        targets.append((host, port))
    targets.append(("8.8.8.8", 80))  # any external host -> primary LAN adapter
    for target in targets:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(target)
                ip = s.getsockname()[0]
            finally:
                s.close()
            if ip and not ip.startswith("127."):
                return ip
        except OSError:
            continue
    return None


def make_key_and_csr(ip):
    """Generate an RSA key + a CSR with CN=ip and subjectAltName IP:ip."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ip)]))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    csr_pem = csr.public_bytes(serialization.Encoding.PEM).decode()
    return key_pem, csr_pem


def request_certificate(csr_pem):
    """Submit the CSR to the SMS Gate CA and return the signed certificate PEM."""
    print(f"Submitting CSR to {CA_URL} ...")
    r = requests.post(CA_URL, json={"content": csr_pem}, timeout=30)
    if r.status_code >= 400:
        sys.exit(f"ERROR: CA rejected the CSR ({r.status_code}): {r.text}")
    data = r.json()
    request_id = data.get("request_id")
    status = data.get("status")
    if data.get("certificate") and status == "approved":
        return data["certificate"]
    if not request_id:
        sys.exit(f"ERROR: CA response had no request_id: {data}")
    print(f"Request id {request_id}, status '{status}'. Waiting for approval ...")

    for _ in range(POLL_TRIES):
        if status == "approved" and data.get("certificate"):
            return data["certificate"]
        if status == "denied":
            sys.exit(f"ERROR: CA denied the request: {data.get('message')}")
        time.sleep(POLL_SECONDS)
        g = requests.get(f"{CA_URL}/{request_id}", timeout=30)
        if g.status_code >= 400:
            print(f"  (status check returned {g.status_code}, retrying)")
            continue
        data = g.json()
        status = data.get("status")
        print(f"  status: {status}")
    if data.get("certificate"):
        return data["certificate"]
    sys.exit("ERROR: timed out waiting for the CA to approve the certificate. "
             "Private-IP certs are usually instant - check your internet "
             "connection and try again.")


def open_firewall():
    """Allow inbound TCP on the webhook port (best effort; needs admin)."""
    name = "sms-tool webhook"
    try:
        subprocess.run(
            ["netsh", "advfirewall", "firewall", "delete", "rule", f"name={name}"],
            capture_output=True, text=True,
        )
        res = subprocess.run(
            ["netsh", "advfirewall", "firewall", "add", "rule", f"name={name}",
             "dir=in", "action=allow", "protocol=TCP", f"localport={WEBHOOK_PORT}"],
            capture_output=True, text=True,
        )
        if res.returncode == 0:
            print(f"Firewall: inbound TCP {WEBHOOK_PORT} is now allowed.")
        else:
            print(f"Firewall rule could not be added automatically "
                  f"({res.stdout.strip() or res.stderr.strip()}).")
            print(f"  Run this ONCE in an ADMIN PowerShell:\n"
                  f'  netsh advfirewall firewall add rule name="{name}" '
                  f"dir=in action=allow protocol=TCP localport={WEBHOOK_PORT}")
    except Exception as e:
        print(f"Firewall step skipped: {e}")


def main():
    dry = "--dry-run" in sys.argv
    ip = detect_ip()
    if not ip:
        sys.exit("ERROR: could not detect this PC's LAN IP. Make sure "
                 "config.json's gateway.host is set to the phone's IP and the "
                 "phone is on the same Wi-Fi.")
    try:
        is_private = ipaddress.ip_address(ip).is_private
    except ValueError:
        is_private = False
    print(f"This PC's LAN IP (route to phone {GATEWAY.get('host') or '?'}): {ip}")
    if not is_private:
        print("WARNING: that does not look like a private LAN IP - the SMS Gate "
              "CA only issues certificates for private IPs. Check your network.")

    key_pem, csr_pem = make_key_and_csr(ip)

    if dry:
        print("\n--dry-run: not contacting the CA. Generated CSR:\n")
        print(csr_pem)
        return

    cert_pem = request_certificate(csr_pem)

    # Back up the old pair, then write the new key + cert.
    for f in (CERT_FILE, KEY_FILE):
        if f.exists():
            f.replace(f.with_suffix(f.suffix + ".bak"))
    KEY_FILE.write_text(key_pem, encoding="utf-8")
    CERT_FILE.write_text(cert_pem if cert_pem.endswith("\n") else cert_pem + "\n",
                         encoding="utf-8")
    CSR_FILE.write_text(csr_pem, encoding="utf-8")
    print(f"Saved {KEY_FILE.name} and {CERT_FILE.name} for IP {ip} "
          f"(old files kept as *.bak).")

    open_firewall()

    print("\nDone. Now (re)start the tool / click Start, and the phone's replies "
          "will be delivered. If the PC's IP later changes, run this again.")


if __name__ == "__main__":
    main()

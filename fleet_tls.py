"""
A private certificate authority for the fleet (uses the `openssl` command, built into macOS and Linux).

    python router.py tls-setup                 # once, on the main router: creates the fleet CA and
                                               # this router's certificate; prints the CA fingerprint
    python router.py tls-issue NAME --san IP   # a certificate for a second router or the witness,
                                               # written to tls-issued/NAME/; copy it there yourself
    python router.py tls-fingerprint           # print the CA fingerprint again

Trust is bootstrapped OUT OF BAND: an agent is given either the CA file (fleet_ca.pem next to
agent.py) or just its fingerprint (fleet_ca_sha256.txt or FLEET_CA_SHA256), through a channel an
attacker on the network cannot change: the install package handed over by IT or MDM, a USB stick,
or reading the fingerprint off the router's screen. From the first connection on, the agent then
accepts only certificates signed by that CA. Routers and the witness use mutual TLS: each side
must present a certificate from the same CA.

The CA private key (tls/ca-key.pem) stays on the main router and is owner-only (0600). Anyone
holding it can mint fleet certificates, so keep it out of backups that others can read.
"""
import hashlib
import os
import ssl
import subprocess

TLS_DIR = "tls"
CA_CERT, CA_KEY = os.path.join(TLS_DIR, "ca.pem"), os.path.join(TLS_DIR, "ca-key.pem")


def _run(args):
    r = subprocess.run(["openssl", *args], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("openssl " + " ".join(args[:2]) + " failed: " + r.stderr[-400:])


def fingerprint(pem_path):
    der = ssl.PEM_cert_to_DER_cert(open(pem_path).read())
    return hashlib.sha256(der).hexdigest()


def pretty(fp):
    return "-".join(fp[i:i + 4] for i in range(0, 32, 4)).upper() + "..." + fp[-8:].upper()


def ensure_ca():
    os.makedirs(TLS_DIR, exist_ok=True)
    if os.path.exists(CA_CERT) and os.path.exists(CA_KEY):
        return False
    old = os.umask(0o077)
    try:
        _run(["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", CA_KEY])
    finally:
        os.umask(old)
    os.chmod(CA_KEY, 0o600)
    cnf = os.path.join(TLS_DIR, "ca.cnf")
    with open(cnf, "w") as f:
        f.write("[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=v3\n[dn]\nCN=Private AI Fleet CA\n"
                "[v3]\nbasicConstraints=critical,CA:TRUE,pathlen:0\nkeyUsage=critical,keyCertSign,cRLSign\n"
                "subjectKeyIdentifier=hash\n")
    _run(["req", "-x509", "-new", "-key", CA_KEY, "-sha256", "-days", "3650", "-out", CA_CERT, "-config", cnf])
    return True


def issue(name, sans, out_dir, days=825):
    """Key + certificate signed by the fleet CA, usable as both TLS server and TLS client."""
    os.makedirs(out_dir, exist_ok=True)
    key, csr, crt = (os.path.join(out_dir, x) for x in ("key.pem", "req.csr", "cert.pem"))
    old = os.umask(0o077)
    try:
        _run(["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", key])
    finally:
        os.umask(old)
    os.chmod(key, 0o600)
    alt = ",".join(("IP:" if s.replace(".", "").isdigit() or ":" in s else "DNS:") + s for s in sans)
    cnf = os.path.join(out_dir, "leaf.cnf")
    with open(cnf, "w") as f:
        f.write(f"[req]\ndistinguished_name=dn\nprompt=no\n[dn]\nCN={name}\n"
                f"[v3]\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyAgreement\n"
                f"extendedKeyUsage=serverAuth,clientAuth\nsubjectAltName={alt}\n")
    _run(["req", "-new", "-key", key, "-out", csr, "-config", cnf])
    _run(["x509", "-req", "-in", csr, "-CA", CA_CERT, "-CAkey", CA_KEY, "-CAcreateserial", "-sha256",
          "-days", str(days), "-out", crt, "-extfile", cnf, "-extensions", "v3"])
    os.remove(csr)
    dest = os.path.join(out_dir, "ca.pem")
    if os.path.abspath(dest) != os.path.abspath(CA_CERT):     # never truncate the CA itself
        ca = open(CA_CERT).read()
        with open(dest, "w") as f:
            f.write(ca)
    return crt, key


def client_context(cafile, certfile=None, keyfile=None):
    """Verifies the peer against the fleet CA. Host names are not checked (addresses change on
    DHCP networks); the private CA itself is the identity: only fleet components hold its certs."""
    ctx = ssl.create_default_context(cafile=cafile)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if certfile:
        ctx.load_cert_chain(certfile, keyfile)
    return ctx

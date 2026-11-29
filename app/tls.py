"""HTTPS certificate handling: a self-signed certificate on first start, or the user's own cert + key.

The live SSL context is kept here so a new certificate applies to new connections right away
(no restart needed)."""
import datetime
import ipaddress
import shutil
import socket
import ssl
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from config import DATA_DIR

CERT_DIR = DATA_DIR / "certs"
CERT = CERT_DIR / "cert.pem"
KEY = CERT_DIR / "key.pem"
CONTEXT = None  # set by run.py once the server's SSLContext exists


def ensure():
    """Make sure a certificate exists; create a self-signed one if not."""
    if CERT.exists() and KEY.exists():
        return
    self_signed()


def self_signed():
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    host = socket.gethostname()
    names = [x509.DNSName("localhost"), x509.DNSName("waveline.local"), x509.DNSName(host),
             x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Waveline SDR (self-signed)")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subj).issuer_name(subj).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName(names), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    _write(cert.public_bytes(serialization.Encoding.PEM),
           key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()))


def _write(cert_pem, key_pem):
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    if CERT.exists():  # keep the previous pair in case the new one is wrong
        shutil.copy2(CERT, CERT.with_suffix(".pem.prev"))
        shutil.copy2(KEY, KEY.with_suffix(".pem.prev"))
    KEY.write_bytes(key_pem)
    KEY.chmod(0o600)
    CERT.write_bytes(cert_pem)


def install(cert_pem: str, key_pem: str):
    """Validate a user-supplied certificate (+ chain) and private key, store them and apply them."""
    cb, kb = cert_pem.strip().encode(), key_pem.strip().encode()
    try:
        certs = x509.load_pem_x509_certificates(cb)
    except ValueError:
        raise ValueError("The certificate isn't a PEM certificate (-----BEGIN CERTIFICATE-----)")
    try:
        key = serialization.load_pem_private_key(kb, password=None)
    except TypeError:
        raise ValueError("The private key is password-protected; export it without a passphrase")
    except ValueError:
        raise ValueError("The key isn't a PEM private key (-----BEGIN PRIVATE KEY-----)")
    pub = lambda k: k.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    if pub(certs[0].public_key()) != pub(key.public_key()):
        raise ValueError("The key doesn't belong to this certificate (put the server certificate first)")
    # final check with OpenSSL itself before we touch anything
    tmpc, tmpk = CERT_DIR / "check-cert.pem", CERT_DIR / "check-key.pem"
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    tmpc.write_bytes(cb + b"\n")
    tmpk.write_bytes(kb + b"\n")
    try:
        ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(tmpc, tmpk)
    except ssl.SSLError as e:
        raise ValueError(f"OpenSSL rejected the pair: {e.reason or e}")
    finally:
        tmpc.unlink(missing_ok=True)
        tmpk.unlink(missing_ok=True)
    _write(cb + b"\n", kb + b"\n")
    apply()


def reset():
    self_signed()
    apply()


CURRENT = None  # context built from the newest certificate; handed to each new connection


def attach(ctx):
    """Hook the server's SSLContext so every new connection is switched to the newest certificate.
    (Reloading into the same context isn't enough: OpenSSL keeps one certificate per key type, so an RSA
    certificate added next to the EC one would never be chosen.)"""
    global CONTEXT
    CONTEXT = ctx

    def pick(sslobj, server_name, _ctx):
        if CURRENT is not None:
            sslobj.context = CURRENT

    ctx.sni_callback = pick


def apply():
    global CURRENT
    if CONTEXT is None:
        return
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(CERT), str(KEY))
    CURRENT = ctx


def info():
    try:
        certs = x509.load_pem_x509_certificates(CERT.read_bytes())
    except (OSError, ValueError):
        return {"present": False}
    c = certs[0]
    try:
        san = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = [str(n) for n in san.get_values_for_type(x509.DNSName)] + \
                [str(n) for n in san.get_values_for_type(x509.IPAddress)]
    except x509.ExtensionNotFound:
        names = []
    exp = c.not_valid_after_utc
    return {"present": True, "enabled": CONTEXT is not None,
            "subject": c.subject.rfc4514_string(), "issuer": c.issuer.rfc4514_string(),
            "self_signed": c.subject == c.issuer, "names": names, "chain": len(certs),
            "expires": exp.timestamp(), "days_left": int((exp.timestamp() - time.time()) // 86400),
            "fingerprint": c.fingerprint(hashes.SHA256()).hex(":").upper()}

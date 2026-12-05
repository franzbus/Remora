"""Container entrypoint: run the relay, optionally serving TLS itself.

Why: Nebius's managed endpoint URLs only accept TLS 1.3, but the board's TLS stack (ESP32
Arduino core 2.0, fixed by the atech SDK) only speaks TLS 1.2. With TLS_SELF_SIGNED=true the
container terminates TLS itself (Python's ssl accepts TLS 1.2 and 1.3) on a public IP.

The certificate is self-signed and generated fresh at every start, so no private key is ever
baked into the image. Boards don't verify certificates (BACKEND_TLS uses setInsecure), so the link
is encrypted but not authenticated. A proxy with a real domain/certificate is the long-term fix.

Environment:
  PORT             listen port (default 8000)
  TLS_SELF_SIGNED  "true" to serve wss:// with a self-signed certificate (default false)
"""
import datetime
import os
from pathlib import Path

import uvicorn


def make_self_signed(directory: Path) -> tuple[str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    directory.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())          # P-256: fast handshakes on the ESP32
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "remora-backend")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=825))
        .sign(key, hashes.SHA256())
    )
    key_path, cert_path = directory / "key.pem", directory / "cert.pem"
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    key_path.chmod(0o600)
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return str(key_path), str(cert_path)


if __name__ == "__main__":
    tls = {}
    if os.getenv("TLS_SELF_SIGNED", "false").lower() == "true":
        key, cert = make_self_signed(Path("/tmp/remora-tls"))
        tls = {"ssl_keyfile": key, "ssl_certfile": cert}
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), **tls)

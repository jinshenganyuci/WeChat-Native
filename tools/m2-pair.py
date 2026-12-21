#!/usr/bin/env python3
"""Provision one isolated lab pairing for HERMES_PHONE_IP.

Set HERMES_PHONE_ALT_IP to add a second IPv4 address to the server certificate.
The signing key is ephemeral and never exported.
"""
import datetime as dt
import hashlib
import ipaddress
import os
from pathlib import Path
import secrets

def configured_ip(name):
    try:
        return ipaddress.IPv4Address(os.environ.get(name, ""))
    except ValueError:
        raise SystemExit(f"Set {name} to the phone IPv4 address.") from None

addresses = [configured_ip("HERMES_PHONE_IP")]
if os.environ.get("HERMES_PHONE_ALT_IP"):
    addresses.append(configured_ip("HERMES_PHONE_ALT_IP"))

from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

os.umask(0o077)
dest=Path(__file__).resolve().parents[1]/"out/m2-lab"
dest.mkdir(mode=0o700,parents=True,exist_ok=False)
def key():
    return ec.generate_private_key(ec.SECP256R1())
def name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,cn)])
now=dt.datetime.now(dt.timezone.utc)
ca_key=key()
issuer=name("Hermes u999 lab")
def cert(subject,k,usage=None):
    b=(x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
       .public_key(k.public_key()).serial_number(x509.random_serial_number())
       .not_valid_before(now-dt.timedelta(minutes=10)).not_valid_after(now+dt.timedelta(days=30))
       .add_extension(x509.BasicConstraints(ca=usage is None,path_length=None if usage else 0),True)
       .add_extension(x509.KeyUsage(True,False,False,False,False,usage is None,usage is None,False,False),True))
    if usage:
        b=b.add_extension(x509.ExtendedKeyUsage([usage]),False)
    if usage==ExtendedKeyUsageOID.SERVER_AUTH:
        b=b.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip) for ip in addresses]),False)
    return b.sign(ca_key,hashes.SHA256())
def write(filename,data):
    with (dest/filename).open("xb") as out:
        out.write(data)
write("ca.pem",cert(issuer,ca_key).public_bytes(ser.Encoding.PEM))
for side,use in [("server",ExtendedKeyUsageOID.SERVER_AUTH),("client",ExtendedKeyUsageOID.CLIENT_AUTH)]:
    k=key()
    c=cert(name(side),k,use)
    write(side+".pem",c.public_bytes(ser.Encoding.PEM))
    write(side+".key",k.private_bytes(ser.Encoding.PEM,ser.PrivateFormat.PKCS8,ser.NoEncryption()))
    pin=hashlib.sha256(c.public_bytes(ser.Encoding.DER)).digest()
    if side=="client":
        write("client.sha256",pin.hex().encode("ascii"))
    else:
        token=secrets.token_bytes(32)
        write("ipc.key",token)
        write("clone.pair",pin+token)
write("install.id",secrets.token_hex(16).encode("ascii"))
print("Lab credentials created. Expiry",c.not_valid_after_utc.isoformat())

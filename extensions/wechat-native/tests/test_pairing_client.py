"""Enrollment and renewal against a disposable, local TLS peer."""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from nas_modes import nas_file_modes
from wechat_native import pairing_client as pairing


HOST = str(ipaddress.IPv4Address(0x0A030201))
BINDING = {"ledger_id": "fixture-ledger", "installation_id": "fixture-install",
           "account_id": "fixture-account", "binding_epoch": 2}


def base64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def token(port, pin):
    return f"WN1.{port}.{base64url(pin)}.{base64url(secrets.token_bytes(32))}"


class ValidationTests(unittest.TestCase):
    def test_rejects_unsafe_addresses_without_contacting_peer(self):
        bad = [None, "localhost", "8.8.8.8", "127.0.0.1", "169.254.4.4", "100.64.3.5", "0177.0.0.1",
               "[::1]", HOST + ":65536", HOST + ":00001", f"https://{HOST}", f"{HOST}:1",
               f"{HOST}@192.0.2.1", f"{HOST}/admin", f"{HOST}%2f", f"{HOST}\n:9"]
        with patch.object(pairing, "_post") as network:
            for address in bad:
                with self.subTest(address=address), self.assertRaises(pairing.PairingError) as exc:
                    pairing.enroll(address, token(38445, secrets.token_bytes(32)), Path("."))
                self.assertEqual(exc.exception.code, "invalid_address")
            network.assert_not_called()

    def test_canonical_token_encoding_and_matching_ports(self):
        pin = secrets.token_bytes(32)
        created = token(38445, pin)
        self.assertEqual(pairing._parameters(f" {HOST} ", f" {created}\n"), (HOST, 38445, pin, created))
        self.assertEqual(pairing._parameters(f"{HOST}:38445", created)[1], 38445)
        # Raw base64url for 32 bytes leaves two zero padding bits in the last digit.
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        alternate = alphabet[alphabet.index(created[-1]) + 1]
        for value in (created[:-1] + alternate, created + "=", created.replace("38445", "65536"),
                      created[:3] + "\n" + created[3:], object()):
            with self.assertRaises(pairing.PairingError) as exc:
                pairing._parameters(HOST, value)
            self.assertEqual(exc.exception.code, "invalid_token")


class TLSFixture:
    def __init__(self, root):
        self.x509, self.hashes, self.ser, self.ec, _ = pairing._crypto()
        self.ca_key = self.key()
        self.ca = self.issue("fixture root", self.ca_key.public_key(), 365, usage="ca")
        server_key = self.key()
        self.server = self.issue("fixture service", server_key.public_key(), 30, usage="server")
        (root / "tls-cert.pem").write_bytes(self.pem(self.server))
        (root / "tls-key.pem").write_bytes(server_key.private_bytes(self.ser.Encoding.PEM,
            self.ser.PrivateFormat.PKCS8, self.ser.NoEncryption()))
        self.pin = self.server.fingerprint(self.hashes.SHA256())
        self.calls = []
        self.peer_key = None
        self.identity = "fixture lease"
        self.response = None
        self.renewal = None
        self.initial_days = 2
        self.peer = HTTPServer(("127.0.0.1", 0), self.handler())
        self.port = self.peer.server_address[1]
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        # Hermes injects client-side truststore globally. Its verification
        # hook assumes the peer sent a certificate even on the initial POST.
        # Use the stdlib server socket for this fixture only, with the same CA.
        if type(ctx).__module__.startswith("truststore."):
            ctx._ctx.sslsocket_class = ssl.SSLSocket
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(root / "tls-cert.pem", root / "tls-key.pem")
        ctx.load_verify_locations(cadata=self.pem(self.ca).decode())
        ctx.verify_mode = ssl.CERT_OPTIONAL
        self.peer.socket = ctx.wrap_socket(self.peer.socket, server_side=True)
        self.thread = threading.Thread(target=self.peer.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def close(self):
        self.peer.shutdown()
        self.peer.server_close()
        self.thread.join(timeout=1)

    def key(self):
        return self.ec.generate_private_key(self.ec.SECP256R1())

    def pem(self, cert):
        return cert.public_bytes(self.ser.Encoding.PEM)

    def issue(self, name, pub, days, *, usage):
        x509 = self.x509
        label = x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, name)])
        now = datetime.now(timezone.utc)
        root = usage == "ca"
        b = (x509.CertificateBuilder().issuer_name(label if root else self.ca.subject).subject_name(label)
             .public_key(pub).serial_number(x509.random_serial_number())
             .not_valid_before(now - timedelta(minutes=3)).not_valid_after(now + timedelta(days=days))
             .add_extension(x509.BasicConstraints(ca=root, path_length=0 if root else None), True)
             .add_extension(x509.KeyUsage(not root, False, False, False, False, root, False, False, False), True)
             .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), False))
        if not root:
            purposes = x509.oid.ExtendedKeyUsageOID
            b = (b.add_extension(x509.ExtendedKeyUsage([purposes.SERVER_AUTH if usage == "server"
                                                         else purposes.CLIENT_AUTH]), False)
                 .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.ca_key.public_key()), False))
        if usage == "server":
            b = b.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address(HOST))]), False)
        return b.sign(self.ca_key, self.hashes.SHA256())

    def handler(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                peer = self.connection.getpeercert()
                fixture.calls.append((self.path, bool(peer)))
                status = 200
                if fixture.response is not None:
                    status, raw = fixture.response
                elif self.path == "/pair/v1/enroll" and set(body) == {"token", "csr_pem", "label"}:
                    csr = fixture.x509.load_pem_x509_csr(body["csr_pem"].encode())
                    if not csr.is_signature_valid or body["label"] != "Hermes":
                        raise AssertionError("invalid client proof")
                    fixture.peer_key = csr.public_key()
                    cert = fixture.issue(fixture.identity, fixture.peer_key, fixture.initial_days, usage="client")
                    raw = json.dumps({"ca_pem": fixture.pem(fixture.ca).decode(),
                                      "client_pem": fixture.pem(cert).decode(), "binding": BINDING,
                                      "delivery_key": secrets.token_hex(32), "cursor": 73}).encode()
                elif self.path == "/pair/v1/renew" and body == {} and peer:
                    renewed = fixture.renewal or fixture.issue(fixture.identity, fixture.peer_key, 90, usage="client")
                    raw = json.dumps({"client_pem": fixture.pem(renewed).decode()}).encode()
                elif self.path in ("/pair/v1/revoke", "/pair/v1/pause") and body == {} and peer:
                    raw = b'{"ok": true}'
                elif self.path == "/pair/v1/resume" and body == {} and peer:
                    raw = b'{"ok": true, "cursor": 112}'
                else:
                    status, raw = 401, b'{"code": "forbidden"}'
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ssl.SSLEOFError):
                    pass

        return Handler


class PairingTransportTests(unittest.TestCase):
    def setUp(self):
        try:
            pairing._crypto()
            pairing._ssl_client(enrollment=True)
        except pairing.PairingError:
            if os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1":
                self.fail("cryptography and TLS 1.3 must be present in the tested Hermes runtime")
            self.skipTest("cryptography or TLS 1.3 is unavailable outside Hermes")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.device = root / "device"
        self.device.mkdir(mode=0o700)
        self.peer = TLSFixture(root)
        self.addCleanup(self.peer.close)
        direct = socket.create_connection

        def local_only(address, *args, **kwargs):
            self.assertEqual(address, (HOST, self.peer.port))
            return direct(("127.0.0.1", self.peer.port), *args, **kwargs)

        mock = patch.object(socket, "create_connection", side_effect=local_only)
        mock.start()
        self.addCleanup(mock.stop)

    def enroll(self):
        return pairing.enroll(HOST, token(self.peer.port, self.peer.pin), self.device)

    def test_pin_is_checked_before_request_or_credential_file_write(self):
        with self.assertRaises(pairing.PairingError) as exc:
            pairing.enroll(HOST, token(self.peer.port, hashlib.sha256(b"fixture wrong peer").digest()), self.device)
        self.assertEqual(exc.exception.code, "pin_mismatch")
        self.assertEqual(self.peer.calls, [])
        self.assertEqual(list(self.device.iterdir()), [])

    def test_enrollment_renewal_and_revocation_use_correct_peer_credentials(self):
        endpoint, binding, cursor = self.enroll()
        self.assertEqual((endpoint, binding, cursor), (f"https://{HOST}:{self.peer.port}", BINDING, 73))
        files = {p.name: stat.S_IMODE(p.stat().st_mode) for p in self.device.iterdir()}
        self.assertEqual(files, dict.fromkeys(("ca.pem", "client.pem", "client.key", "delivery.key", "binding.json"), 0o600))
        certificate = self.device / "client.pem"
        old_inode = certificate.stat().st_ino
        old_key = (self.device / "client.key").read_bytes()
        self.assertTrue(pairing.renew(endpoint, self.device))
        self.assertNotEqual(old_inode, certificate.stat().st_ino)
        self.assertEqual((self.device / "client.key").read_bytes(), old_key)
        self.assertFalse(pairing.renew(endpoint, self.device))
        pairing.revoke(endpoint, self.device)
        self.assertEqual(self.peer.calls, [("/pair/v1/enroll", False), ("/pair/v1/renew", True),
                                           ("/pair/v1/revoke", True)])

    def test_wrong_renewal_key_does_not_replace_current_leaf(self):
        endpoint, _, _ = self.enroll()
        certificate = self.device / "client.pem"
        old = certificate.read_bytes()
        self.peer.renewal = self.peer.issue(self.peer.identity, self.peer.key().public_key(), 90, usage="client")
        with self.assertRaises(pairing.PairingError) as exc:
            pairing.renew(endpoint, self.device)
        self.assertEqual(exc.exception.code, "invalid_response")
        self.assertEqual(certificate.read_bytes(), old)
        self.assertEqual(list(self.device.glob(".renew-*")), [])

    def test_nas_credentials_and_renewal_are_private(self):
        with nas_file_modes():
            endpoint, _, _ = self.enroll()
            self.assertTrue(pairing.renew(endpoint, self.device))
        modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in self.device.iterdir()}
        self.assertEqual(modes, dict.fromkeys(("ca.pem", "client.pem", "client.key", "delivery.key", "binding.json"), 0o600))

    def test_unsafe_mount_rejected_before_consuming_token(self):
        with nas_file_modes(), patch.object(os, "fchmod", return_value=None):
            with self.assertRaises(pairing.PairingError) as exc:
                self.enroll()
        self.assertEqual(exc.exception.code, "unsafe_storage")
        self.assertEqual(self.peer.calls, [])
        self.assertEqual(list(self.device.iterdir()), [])

    def test_nas_renewal_mode_failure_preserves_existing_cert(self):
        endpoint, _, _ = self.enroll()
        certificate = self.device / "client.pem"
        previous = certificate.read_bytes()
        with nas_file_modes(), patch.object(os, "fchmod", side_effect=PermissionError):
            with self.assertRaises(pairing.PairingError) as exc:
                pairing.renew(endpoint, self.device)
        self.assertEqual(exc.exception.code, "unsafe_storage")
        self.assertEqual(certificate.read_bytes(), previous)
        self.assertEqual(list(self.device.glob(".renew-*")), [])

    def test_renewal_starts_in_the_final_seven_days_and_cleans_up_a_failed_replace(self):
        self.peer.initial_days = 8
        endpoint, _, _ = self.enroll()
        self.assertFalse(pairing.renew(endpoint, self.device))
        self.assertEqual(self.peer.calls, [("/pair/v1/enroll", False)])
        certificate = self.device / "client.pem"
        expiring = self.peer.issue(self.peer.identity, self.peer.peer_key, 7, usage="client")
        certificate.write_bytes(self.peer.pem(expiring))
        with patch.object(os, "replace", side_effect=OSError("fixture replace failed")):
            with self.assertRaises(pairing.PairingError) as exc:
                pairing.renew(endpoint, self.device)
        self.assertEqual(exc.exception.code, "unsafe_storage")
        self.assertEqual(certificate.read_bytes(), self.peer.pem(expiring))
        self.assertEqual(list(self.device.glob(".renew-*")), [])
        self.assertTrue(pairing.renew(endpoint, self.device))

    def test_handoff_uses_mtls_and_checks_the_cursor(self):
        endpoint, _, _ = self.enroll()
        with self.assertRaises(pairing.PairingError) as exc:
            pairing.resume(endpoint + "/elsewhere", self.device)
        self.assertEqual(exc.exception.code, "invalid_address")
        self.assertEqual(self.peer.calls, [("/pair/v1/enroll", False)])
        self.assertIsNone(pairing.pause(endpoint, self.device))
        self.assertEqual(pairing.resume(endpoint, self.device), 112)
        self.assertEqual(self.peer.calls[-2:], [("/pair/v1/pause", True), ("/pair/v1/resume", True)])
        for invalid in (True, -1, 2**63, "112"):
            self.peer.response = 200, json.dumps({"ok": True, "cursor": invalid}).encode()
            with self.assertRaises(pairing.PairingError) as exc:
                pairing.resume(endpoint, self.device)
            self.assertEqual(exc.exception.code, "invalid_response")
        self.peer.response = 409, b'{"code": "other_active", "client": "fixture private name"}'
        with self.assertRaises(pairing.PairingError) as exc:
            pairing.resume(endpoint, self.device)
        self.assertEqual(exc.exception.code, "other_active")
        self.assertNotIn("fixture private name", str(exc.exception))
        self.peer.response = 409, b'{"code": "not_paused"}'
        with self.assertRaises(pairing.PairingError) as exc:
            pairing.resume(endpoint, self.device)
        self.assertEqual(exc.exception.code, "not_paused")

    def test_limits_json_and_does_not_echo_peer_content(self):
        for raw in (b'{"cursor": 0, "cursor": 1}', b"!" * (pairing._MAX_RESPONSE + 1), b'[]'):
            self.peer.response = 200, raw
            with self.assertRaises(pairing.PairingError) as exc:
                self.enroll()
            self.assertEqual(exc.exception.code, "invalid_response")
        secret_error = "fixture-private-response"
        self.peer.response = 401, json.dumps({"code": secret_error}).encode()
        with self.assertRaises(pairing.PairingError) as exc:
            self.enroll()
        self.assertNotIn(secret_error, str(exc.exception))
        self.assertEqual(list(self.device.iterdir()), [])

    def test_cannot_follow_a_credentials_symlink(self):
        endpoint, _, _ = self.enroll()
        original = self.device / "client.key"
        moved = self.device / "moved.key"
        original.rename(moved)
        original.symlink_to(moved)
        with self.assertRaises(pairing.PairingError) as exc:
            pairing.revoke(endpoint, self.device)
        self.assertEqual(exc.exception.code, "unsafe_storage")
        self.assertEqual(self.peer.calls, [("/pair/v1/enroll", False)])

    def test_refuses_to_overwrite_credentials_or_write_into_shared_directory(self):
        with (self.device / "client.key").open("w") as f:
            f.write("fixture-existing-local-state")
        with self.assertRaises(pairing.PairingError) as exc:
            self.enroll()
        self.assertEqual(exc.exception.code, "unsafe_storage")
        (self.device / "client.key").unlink()
        self.device.chmod(0o750)
        with self.assertRaises(pairing.PairingError) as exc:
            self.enroll()
        self.assertEqual(exc.exception.code, "unsafe_storage")
        self.assertEqual(self.peer.calls, [])


if __name__ == "__main__":
    unittest.main()

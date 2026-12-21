"""First-use certificate pinning and credential enrollment for one local phone."""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import stat
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .phone import _valid_binding
from .private_file import prepare_private_file

_TOKEN = re.compile(r"WN1\.([1-9][0-9]{0,4})\.([a-zA-Z0-9_-]{43})\.([a-zA-Z0-9_-]{43})")
_ADDRESS = re.compile(r"([0-9.]{7,15})(?::([1-9][0-9]{0,4}))?")
_LOCAL_NETWORKS = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
_CERTIFICATE = re.compile(rb"-----BEGIN CERTIFICATE-----\r?\n(?:[A-Za-z0-9+/=]{1,80}\r?\n)+-----END CERTIFICATE-----\r?\n?")
_MAX_PEM = 8192
_MAX_RESPONSE = 32768
_RENEW_BEFORE = timedelta(days=7)
_ERRORS = {
    "invalid_address": "请输入手机 App 显示的局域网 IPv4 地址。",
    "invalid_token": "配对码无效或已过期，请在手机 App 重新生成。",
    "pin_mismatch": "手机证书与配对码不一致，请核对地址并重新生成配对码。",
    "wechat_not_ready": "手机上的微信尚未就绪。",
    "rate_limited": "尝试过于频繁，请稍后再试。",
    "unsupported": "手机服务不支持此配对操作，请核对地址和手机端版本。",
    "forbidden": "手机未授权此连接，可能已经解绑，请重新配对。",
    "pair_limit": "手机已绑定两台 Hermes，请先解除一个绑定。",
    "not_paused": "请先刷新连接状态。",
    "other_active": "已有另一台 Hermes 正在接收微信。请先暂停那台，再回来继续。",
    "expired_cert": "配对证书已过期，请在手机 App 生成新配对码后重新连接。",
    "unreachable": "无法与手机建立安全连接，请检查局域网和手机服务状态。",
    "invalid_response": "手机返回的配对信息无效，连接设置未保存。",
    "unsafe_storage": "设备凭据目录不可用，无法安全地保存或读取配对。",
    "dependency_missing": "当前镜像缺少配对组件，请升级 Docker-Hermes。",
}


class PairingError(Exception):
    """Expose a stable safe code and message without echoing user or peer data."""

    def __init__(self, code: str):
        self.code = code if code in _ERRORS else "invalid_response"
        super().__init__(_ERRORS[self.code])


def _require(condition, code="invalid_response"):
    if not condition:
        raise PairingError(code)


def _address(value: str) -> tuple[str, int | None]:
    match = _ADDRESS.fullmatch(value.strip()) if isinstance(value, str) and len(value) <= 32 else None
    _require(match is not None, "invalid_address")
    host, port = match.groups()
    try:
        ip = ipaddress.IPv4Address(host)
    except ValueError:
        raise PairingError("invalid_address") from None
    _require(any(ip in net for net in _LOCAL_NETWORKS), "invalid_address")
    number = int(port) if port is not None else None
    _require(number is None or 1 <= number <= 65535, "invalid_address")
    return str(ip), number


def _decode_32(s: str) -> bytes:
    raw = base64.b64decode(s + "=", altchars=b"-_", validate=True)
    _require(len(raw) == 32 and base64.urlsafe_b64encode(raw).rstrip(b"=") == s.encode(), "invalid_token")
    return raw


def _parameters(address: str, token: str) -> tuple[str, int, bytes, str]:
    host, given_port = _address(address)
    clean = token.strip() if isinstance(token, str) and len(token) <= 110 else ""
    match = _TOKEN.fullmatch(clean)
    _require(match is not None, "invalid_token")
    port = int(match[1])
    _require(1 <= port <= 65535, "invalid_token")
    _require(given_port is None or given_port == port, "invalid_address")
    _decode_32(match[3])
    return host, port, _decode_32(match[2]), clean


def _endpoint(value: str) -> tuple[str, int]:
    _require(isinstance(value, str) and value.startswith("https://"), "invalid_address")
    host, port = _address(value.removeprefix("https://"))
    _require(port is not None and value == f"https://{host}:{port}", "invalid_address")
    return host, port


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _valid_cursor(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


class _PinnedHTTPS(http.client.HTTPSConnection):
    """Check every connection, including an implicit reconnect, before any POST."""

    def __init__(self, host, port, context, pin):
        super().__init__(host, port, timeout=4, context=context)
        self.set_debuglevel(0)
        self.pin = pin

    def connect(self):
        super().connect()
        if self.pin is not None:
            leaf = self.sock.getpeercert(binary_form=True)
            if not leaf or not hmac.compare_digest(hashlib.sha256(leaf).digest(), self.pin):
                self.close()
                raise PairingError("pin_mismatch")


def _interrupt(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _post(host, port, path, payload, context, *, pin=None):
    con = _PinnedHTTPS(host, port, context, pin)
    timer = None
    try:
        con.connect()
        leaf = con.sock.getpeercert(binary_form=True)
        # Socket inactivity timeouts alone do not bound a slow HTTP response.
        timer = threading.Timer(9, _interrupt, (con.sock,))
        timer.daemon = True
        timer.start()
        con.request("POST", path, body=json.dumps(payload, separators=(",", ":")).encode("ascii"),
                    headers={"Accept": "application/json", "Content-Type": "application/json", "Connection": "close"})
        with con.getresponse() as response:
            if response.status == 404:
                raise PairingError("unsupported")
            _require(response.status in (200, 400, 401, 403, 409, 429, 503))
            _require(len(response.headers.get_all("Content-Type") or []) == 1
                     and response.headers.get_content_type() == "application/json"
                     and not response.headers.get_all("Content-Encoding"))
            lengths = response.headers.get_all("Content-Length") or []
            transfers = response.headers.get_all("Transfer-Encoding") or []
            _require(len(lengths) <= 1 and (not transfers or (transfers == ["chunked"] and not lengths)))
            if lengths:
                _require(re.fullmatch(r"[0-9]{1,5}", lengths[0]) and int(lengths[0]) <= _MAX_RESPONSE)
            raw = response.read(_MAX_RESPONSE + 1)
            _require(0 < len(raw) <= _MAX_RESPONSE and (not lengths or int(lengths[0]) == len(raw)))
            obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
            _require(type(obj) is dict)
            if response.status != 200:
                code = obj.get("code")
                allowed = {
                    401: ("invalid_token", "forbidden"), 403: ("forbidden",),
                    409: ("forbidden", "wechat_not_ready", "other_active", "pair_limit", "not_paused"),
                    429: ("rate_limited",),
                    503: ("wechat_not_ready",),
                }
                raise PairingError(code if isinstance(code, str) and code in allowed.get(response.status, ())
                                   else "invalid_response")
            return obj, leaf
    except (OSError, EOFError, http.client.HTTPException):
        raise PairingError("unreachable") from None
    except (UnicodeError, ValueError, TypeError, RecursionError, OverflowError):
        raise PairingError("invalid_response") from None
    finally:
        if timer is not None:
            timer.cancel()
        con.close()


def _crypto():
    try:
        from cryptography import x509
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
    except ImportError:
        raise PairingError("dependency_missing") from None
    return x509, hashes, serialization, ec, (InvalidSignature, UnsupportedAlgorithm, ValueError, TypeError)


def _pem(value):
    _require(isinstance(value, str) and len(value) <= _MAX_PEM)
    _require(value.isascii())
    raw = value.encode("ascii")
    _require(_CERTIFICATE.fullmatch(raw) is not None)
    return raw


def _bounds(cert):
    try:
        return cert.not_valid_before_utc, cert.not_valid_after_utc
    except AttributeError:
        return (cert.not_valid_before.replace(tzinfo=timezone.utc),
                cert.not_valid_after.replace(tzinfo=timezone.utc))


def _check_certificates(ca_pem, client_pem, key, *, server_leaf=None, host=None, prior=None, force=False):
    x509, hashes, ser, ec, crypto_errors = _crypto()
    now = datetime.now(timezone.utc)

    def check(cert, issuer, trust_root=False):
        _require(cert.issuer == issuer.subject)
        pub = cert.public_key()
        signing_key = issuer.public_key()
        _require(isinstance(pub, ec.EllipticCurvePublicKey) and isinstance(pub.curve, ec.SECP256R1))
        before, after = _bounds(cert)
        _require(before <= now < after)
        constraints = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        _require(constraints.ca == trust_root and (not trust_root or constraints.path_length == 0))
        usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
        _require(usage.key_cert_sign == trust_root and usage.digital_signature != trust_root)
        _require(isinstance(cert.signature_hash_algorithm, hashes.SHA256))
        signing_key.verify(cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(hashes.SHA256()))

    try:
        ca = x509.load_pem_x509_certificate(_pem(ca_pem))
        client = x509.load_pem_x509_certificate(_pem(client_pem))
        check(ca, ca, True)
        check(client, ca)
        _require(client.public_key().public_numbers() == key.public_key().public_numbers())
        _require(tuple(client.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) ==
                 (x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH,))
        _require(_bounds(client)[1] <= _bounds(ca)[1])
        if prior is not None:
            previous, updated = _bounds(prior)[1], _bounds(client)[1]
            _require(prior.subject == client.subject and prior.serial_number != client.serial_number
                     and (updated > previous or (force and updated == previous)))
        if server_leaf is not None:
            server = x509.load_der_x509_certificate(server_leaf)
            check(server, ca)
            san = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            _require(ipaddress.IPv4Address(host) in san.get_values_for_type(x509.IPAddress))
            _require(x509.oid.ExtendedKeyUsageOID.SERVER_AUTH in
                     server.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value)
        return ca.public_bytes(ser.Encoding.PEM), client.public_bytes(ser.Encoding.PEM)
    except (*crypto_errors, x509.ExtensionNotFound, x509.DuplicateExtension, AttributeError):
        raise PairingError("invalid_response") from None


def _ssl_client(*, enrollment=False):
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    except (ValueError, ssl.SSLError):
        raise PairingError("dependency_missing") from None
    if enrollment:
        # The short-lived token carries the exact peer certificate fingerprint.
        # _PinnedHTTPS authenticates it before sending any request bytes.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


@contextmanager
def _directory(path: Path):
    fd = None
    try:
        path = Path(path)
        _require(path.is_absolute() and path.resolve(strict=True) == path, "unsafe_storage")
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(fd)
        _require(info.st_uid == os.geteuid() and not (info.st_mode & 0o077), "unsafe_storage")
        yield fd
    except (OSError, RuntimeError):
        raise PairingError("unsafe_storage") from None
    finally:
        if fd is not None:
            os.close(fd)


def _write(fd: int, name: str, data: bytes, created: list[str]):
    with os.fdopen(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                            0o600, dir_fd=fd), "wb") as stream:
        created.append(name)
        prepare_private_file(stream.fileno())
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _cleanup(fd, files):
    for name in files:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass


@contextmanager
def _read(fd: int, name: str):
    own = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(own, "rb") as stream:
        info = os.fstat(own)
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
                 and not (info.st_mode & 0o077) and 0 < info.st_size <= _MAX_PEM, "unsafe_storage")
        data = stream.read(_MAX_PEM + 1)
        _require(len(data) == info.st_size, "unsafe_storage")
        yield own, data


def enroll(address: str, token: str, device: Path) -> tuple[str, dict, int]:
    """Populate an empty private staging directory and return its validated identity."""
    host, port, pin, clean_token = _parameters(address, token)
    x509, hashes, ser, ec, _ = _crypto()
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, "Hermes")]))
           .sign(key, hashes.SHA256()).public_bytes(ser.Encoding.PEM).decode("ascii"))
    with _directory(device) as fd:
        _require(not os.listdir(fd), "unsafe_storage")
        # A successful enrollment consumes the one-use token. Check this
        # mount's actual file modes before asking the phone to issue a lease.
        probe = []
        try:
            _write(fd, ".check-mode", b"", probe)
        finally:
            _cleanup(fd, probe)
        result, leaf = _post(host, port, "/pair/v1/enroll",
                             {"token": clean_token, "csr_pem": csr, "label": "Hermes"},
                             _ssl_client(enrollment=True), pin=pin)
        _require(set(result) == {"ca_pem", "client_pem", "binding", "delivery_key", "cursor"})
        binding, delivery_key, cursor = result["binding"], result["delivery_key"], result["cursor"]
        _require(_valid_binding(binding) and _valid_cursor(cursor))
        _require(isinstance(delivery_key, str) and (delivery_key == "" or re.fullmatch(r"[a-f0-9]{64}", delivery_key)))
        ca, client = _check_certificates(result["ca_pem"], result["client_pem"], key, server_leaf=leaf, host=host)
        private_key = key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
        files = {"ca.pem": ca, "client.pem": client, "client.key": private_key,
                 "binding.json": (json.dumps(binding, ensure_ascii=True, sort_keys=True) + "\n").encode("ascii")}
        if delivery_key:
            files["delivery.key"] = (delivery_key + "\n").encode("ascii")
        created = []
        try:
            for name, data in files.items():
                _write(fd, name, data, created)
            os.fsync(fd)
        except OSError:
            _cleanup(fd, created)
            raise
    return f"https://{host}:{port}", binding, cursor


@contextmanager
def _paired(device: Path):
    with _directory(device) as fd, _read(fd, "ca.pem") as (_, ca), \
            _read(fd, "client.pem") as (certfd, client), _read(fd, "client.key") as (keyfd, key):
        x509, _, ser, ec, crypto_errors = _crypto()
        try:
            parsed = x509.load_pem_x509_certificate(client)
            _require(datetime.now(timezone.utc) < _bounds(parsed)[1], "expired_cert")
            private_key = ser.load_pem_private_key(key, password=None)
            _require(isinstance(private_key, ec.EllipticCurvePrivateKey)
                     and isinstance(private_key.curve, ec.SECP256R1), "unsafe_storage")
            ctx = _ssl_client()
            ctx.load_verify_locations(cadata=ca.decode("ascii"))
            # The validated files stay open until OpenSSL has loaded them.
            fd_path = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
            ctx.load_cert_chain(f"{fd_path}/{certfd}", f"{fd_path}/{keyfd}", password=b"")
        except (*crypto_errors, ssl.SSLError, UnicodeError):
            raise PairingError("unsafe_storage") from None
        yield fd, ca, parsed, private_key, ctx


def renew(endpoint: str, device: Path, *, force=False) -> bool:
    """Refresh a lease within its final week. Swap the validated leaf atomically."""
    host, port = _endpoint(endpoint)
    with _paired(device) as (fd, ca, prior, key, ctx):
        if not force and _bounds(prior)[1] - datetime.now(timezone.utc) > _RENEW_BEFORE:
            return False
        result, _ = _post(host, port, "/pair/v1/renew", {}, ctx)
        _require(set(result) == {"client_pem"})
        _, client = _check_certificates(ca.decode("ascii"), result["client_pem"], key, prior=prior, force=force)
        name = ".renew-" + secrets.token_hex(12)
        created = []
        try:
            _write(fd, name, client, created)
            os.replace(name, "client.pem", src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            _cleanup(fd, created)
    return True


def _control(endpoint: str, device: Path, path: str):
    host, port = _endpoint(endpoint)
    with _paired(device) as (_, _, _, _, ctx):
        result, _ = _post(host, port, path, {}, ctx)
    _require(result.get("ok") is True)
    return result


def pause(endpoint: str, device: Path) -> None:
    """Pause this Hermes consumer without revoking its enrolled identity."""
    _require(_control(endpoint, device, "/pair/v1/pause").keys() == {"ok"})


def resume(endpoint: str, device: Path) -> int:
    """Resume this consumer. The returned handoff cursor must never rewind local progress."""
    result = _control(endpoint, device, "/pair/v1/resume")
    _require(result.keys() == {"ok", "cursor"} and _valid_cursor(result["cursor"]))
    return result["cursor"]


def revoke(endpoint: str, device: Path) -> None:
    """Ask the phone to revoke the current credentials. Local state is caller-owned."""
    _require(_control(endpoint, device, "/pair/v1/revoke").keys() == {"ok"})

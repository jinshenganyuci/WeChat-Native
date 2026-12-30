import json
import os
import secrets
import shutil
import subprocess
from pathlib import Path

import yaml

os.umask(0o077)
tmp = Path("tmp").resolve()
home = Path("build/lab/data").resolve()
assert (home / "config.yaml").is_file()
os.chdir(tmp)


def ssl(*cmd):
    subprocess.run(["openssl", *cmd], check=True, stderr=subprocess.DEVNULL)


ssl(
    "req",
    "-x509",
    "-newkey",
    "rsa:2048",
    "-nodes",
    "-days",
    "3",
    "-keyout",
    "ca.key",
    "-out",
    "ca.pem",
    "-subj",
    "/CN=local-audit-ca",
)
for typ in ["server", "client"]:
    Path("ext").write_text("subjectAltName=IP:10.233.115.1\nextendedKeyUsage=" + typ + "Auth\n")
    ssl(
        "req",
        "-nodes",
        "-newkey",
        "rsa:2048",
        "-keyout",
        typ + ".key",
        "-out",
        typ + ".csr",
        "-subj",
        "/CN=" + typ,
    )
    ssl(
        "x509",
        "-req",
        "-in",
        typ + ".csr",
        "-CA",
        "ca.pem",
        "-CAkey",
        "ca.key",
        "-CAcreateserial",
        "-days",
        "3",
        "-out",
        typ + ".pem",
        "-extfile",
        "ext",
    )
Path("binding.json").write_text(
    json.dumps(
        dict(ledger_id="lab-ledger", installation_id="lab-install", account_id="lab-account", binding_epoch=1)
    )
)
root = home / "wechat-native-private"
folder = "pair-" + secrets.token_hex(16)
dev = root / folder / "device"
dev.mkdir(parents=True)
(dev.parent / "state").mkdir()
for f in ["binding.json", "client.key", "client.pem", "ca.pem"]:
    shutil.copyfile(f, dev / f)
(root / "managed.json").write_text(
    json.dumps(
        dict(
            folder=folder,
            state_folder=folder,
            endpoint="https://10.233.115.1:38445",
            enabled=True,
            generation=secrets.token_hex(16),
            cursor=0,
        )
    )
)
for p in [root, *root.rglob("*")]:
    os.chown(p, 10000, 10000)
cfg = home / "config.yaml"
c = yaml.safe_load(cfg.read_text())
services = {
    "tg_channels": (18876, "TG_CHANNELS_TOKEN", 45),
    "shiyun_quark": (18892, "SHIYUN_QUARK_HERMES_TOKEN", 90),
    "shiyun_uc": (8766, "SHIYUN_UC_HERMES_TOKEN", 90),
    "video2gif": (18796, "VIDEO2GIF_TOKEN", 300),
}
servers = {}
for name, (port, key, timeout) in services.items():
    scheme = "https" if name == "tg_channels" else "http"
    servers[name] = dict(url=f"{scheme}://10.233.115.1:{port}/mcp", enabled=True, timeout=timeout,
                         strict_redirect_headers=True, headers={"Authorization": "Bearer $" + "{" + key + "}"})
bridge = home / "scripts" / "alist_mcp.py"
bridge.parent.mkdir(exist_ok=True, mode=0o700)
bridge.write_text('HOST = "10.233.115.1"\nif False:\n    http.client.HTTPConnection(HOST, 5279, timeout=5)\n')
ca = home / "tg" / "tg-ca.crt"
ca.parent.mkdir(mode=0o700)
shutil.copyfile("ca.pem", ca)
for file in (bridge, ca):
    os.chown(file.parent, 10000, 10000)
    os.chown(file, 10000, 10000)
servers["tg_channels"]["headers"]["Cache-Control"] = "no-store"
servers["tg_channels"].update(protocol="legacy", ssl_verify="/opt/data/tg/tg-ca.crt",
                              tools={"include": ["list_channels", "search_messages", "get_message", "search_files",
                                                 "download_file", "download_status", "cancel_download"]})
servers["video2gif"]["connect_timeout"] = 20
servers["alist"] = dict(command="/opt/hermes/.venv/bin/python3", args=["-IBu", "/opt/data/scripts/alist_mcp.py"],
                        enabled=True, timeout=300, tools={"include": ["fs_list", "fs_delete"]})
servers["tg_delivery"] = dict(command="python3", args=["-c", "pass"],
                              env={"TG_CHANNELS_TOKEN": "$" + "{TG_CHANNELS_TOKEN}"})
for n, private in enumerate(("private_memory", "company_memory", "yundian_nas", "playwright_vps")):
    servers[private] = dict(url=f"http://10.233.115.1:{18000 + n}/mcp", tools={"include": ["search_resources"]})
c.update(
    gateway={"multiplex_profiles": True},
    mcp_servers=servers,
    plugins={**c.get("plugins", {}), "enabled": c.get("plugins", {}).get("enabled", []) + ["wechat_native"]},
    platforms={"wechat_native": {"enabled": True}},
    model={"provider": "custom:lab", "default": "lab-standard", "context_length": 65536, "streaming": False},
    providers={
        "lab": {
            "base_url": "http://10.233.115.1:18444/v1",
            "key_env": "LAB_API_KEY",
            "transport": "chat_completions",
            "models": {"lab-standard": {}, "lab-economy": {}, "lab-tiny": {}},
        }
    },
)
cfg.write_text(yaml.safe_dump(c, allow_unicode=True))
with (home / ".env").open("a") as f:
    f.write("\nLAB_API_KEY=" + secrets.token_hex(24) + "\n")
    if os.getenv("WN_PUBLIC_FIXTURE"):
        f.write("OPENAI_API_KEY=" + secrets.token_hex(24) + "\nOPENAI_BASE_URL=https://lab.openai.example.org/v1\n")
    for _, key, _ in services.values():
        f.write(key + "=" + secrets.token_hex(24) + "\n")
os.chmod(home / ".env", 0o600)
os.chown(home / ".env", 10000, 10000)
print("seeded isolated paired state and custom model")

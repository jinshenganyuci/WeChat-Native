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
c.update(
    gateway={"multiplex_profiles": True},
    mcp_servers={
        "alist": {"url": "http://10.233.115.1:5248/mcp",
                  "headers": {"Authorization": "Bearer " + "$" + "{ALIST_TOKEN}"}},
        "shiyun_uc": {"url": "http://10.233.115.1:8766/mcp",
                      "headers": {"Authorization": "Bearer " + "$" + "{SHIYUN_UC_TOKEN}"}},
        "private_memory": {"url": "http://10.233.115.1:18000/mcp"},
    },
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
    for key in ("SHIYUN_UC_TOKEN", "ALIST_TOKEN"):
        f.write(key + "=" + secrets.token_hex(24) + "\n")
os.chmod(home / ".env", 0o600)
os.chown(home / ".env", 10000, 10000)
print("seeded isolated paired state and custom model")

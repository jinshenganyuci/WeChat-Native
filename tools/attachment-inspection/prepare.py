"""Prepare an isolated, short-lived clone diagnostic build. Never edit the source checkout."""
from pathlib import Path
import re
import sys
import time


def build(root, selectors):
    if root.resolve() in Path(__file__).resolve().parents:
        raise ValueError("use a disposable Android build copy")
    entries = selectors.strip().split(";")
    if not 1 <= len(entries) <= 8 or not all(
            re.fullmatch("[1-9][0-9]{0,17}:(file|quote|native_gif):[a-f0-9]{64}", item) for item in entries):
        raise ValueError("invalid receipt selection")
    target = root / "app/src/main/java/cc/nanci/hermes/m1/adapter"
    def replace(path, before, after):
        src = path.read_text()
        if src.count(before) != 1:
            raise ValueError("unexpected source revision")
        path.write_text(src.replace(before, after))
    # The loader can see the verified administrator only after a successful
    # paired poll. No new IPC operation, runtime configuration or listener.
    marker = "String owner = verifiedOwner(self, people, ownerId);"
    replace(target / "NativeInbox.java", marker, marker +
            '\n            ReceiptInspection.once(loader, self, owner, "' + ";".join(entries)
            + '", ' + str(int(time.time() + 1800) * 1000) + 'L);')
    replace(target / "IncomingMedia.java", "private static Verified verify(", "static Verified verify(")
    marker = 'versionName "'
    replace(root / "app/build.gradle", marker, marker + 'inspection-')
    for file in ("ReceiptInspection.java", "ReceiptInspectionTest.java"):
        dest = target / file if "Test" not in file else root / "app/src/test/java/cc/nanci/hermes/m1/adapter" / file
        with dest.open("x") as output:
            output.write(Path(__file__).with_name(file).read_text())


if __name__ == "__main__":
    build(Path(sys.argv[1]), Path(sys.argv[2]).read_text())

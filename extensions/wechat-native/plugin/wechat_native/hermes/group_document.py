"""Read a bounded text preview of a verified group attachment without file tools."""
import os
from pathlib import Path
import subprocess
import sys


_LIMIT = 12 << 20
_FORMATS = {".docx", ".pptx", ".xlsx", ".pdf"}
UNAVAILABLE = "未能安全提取这份附件的正文。请说明文件可能是扫描件、加密、格式不支持或超出解析限制，不要猜测内容。"

# Keep the child inside the loaded plugin's verified code. Never look up a
# script beside __file__, which may not even exist with the signed loader.
# All imports precede the syscall filter. Only then read untrusted bytes.
_WORKER = r'''
import codecs
import ctypes as c
import io
import os
import re
import resource
import sys

for key, limit in ((resource.RLIMIT_CPU, 4), (resource.RLIMIT_AS, 320 << 20),
                   (resource.RLIMIT_FSIZE, 0), (resource.RLIMIT_CORE, 0)):
    resource.setrlimit(key, (limit, limit))

kind = sys.argv[1]
if kind == ".pdf":
    from pypdf import PdfReader
    for codec in ("cp1252", "mac_roman", "utf-16-be", "utf-16-le", "gb18030", "big5", "shift_jis"):
        codecs.lookup(codec)
else:
    from zipfile import ZipFile, ZIP_STORED, ZIP_DEFLATED
    from defusedxml.ElementTree import fromstring
    codecs.lookup("cp437")

def isolate():
    # Linux amd64, native BPF. No opens, filesystem lookups, networking,
    # process creation, exec or inherited descriptors beyond stdio.
    if sys.platform != "linux" or os.uname().machine != "x86_64":
        raise RuntimeError()
    class Insn(c.Structure):
        _fields_ = [("code", c.c_ushort), ("jt", c.c_ubyte), ("jf", c.c_ubyte), ("k", c.c_uint)]
    class Program(c.Structure):
        _fields_ = [("length", c.c_ushort), ("filter", c.POINTER(Insn))]
    load, equal, ret = 0x20, 0x15, 0x06
    kill, allow, denied = 0x80000000, 0x7fff0000, 0x50001
    ops = [Insn(load, 0, 0, 4), Insn(equal, 1, 0, 0xc000003e), Insn(ret, 0, 0, kill), Insn(load, 0, 0, 0)]
    # read, write, close, fstat, lseek, mmap/mprotect/munmap/brk, signals,
    # mremap, madvise, process identity, futex, clock, exit and getrandom.
    for number in (0, 1, 3, 5, 8, 9, 10, 11, 12, 13, 14, 15, 25, 28, 39, 60, 186, 202, 228, 231, 318):
        ops.extend((Insn(equal, 0, 1, number), Insn(ret, 0, 0, allow)))
    ops.append(Insn(ret, 0, 0, denied))
    program = Program(len(ops), (Insn * len(ops))(*ops))
    libc = c.CDLL(None)
    if libc.prctl(38, 1, 0, 0, 0) or libc.prctl(22, 2, c.byref(program), 0, 0):
        raise RuntimeError()

def local(node):
    return node.tag.rsplit("}", 1)[-1]

def office(data):
    with ZipFile(data) as archive:
        entries = archive.infolist()
        names = set(archive.namelist())
        if (len(entries) > 1024 or len(names) != len(entries)
                or sum(i.file_size for i in entries) > 32 << 20
                or any(i.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                       or i.flag_bits & 1 or i.filename.lower().endswith("vbaproject.bin")
                       for i in entries)):
            raise ValueError()
        def xml(name):
            if archive.getinfo(name).file_size > 8 << 20:
                raise ValueError()
            return fromstring(archive.read(name), forbid_dtd=True, forbid_entities=True, forbid_external=True)
        def chunks(node, tag):
            return "".join(v.text or "" for v in node.iter() if local(v) == tag)
        if kind == ".docx":
            for node in xml("word/document.xml").iter():
                if local(node) == "p":
                    yield chunks(node, "t")
            return
        pattern = r"ppt/slides/slide([1-9][0-9]{0,5})\.xml" if kind == ".pptx" else r"xl/worksheets/sheet([1-9][0-9]{0,5})\.xml"
        pages = sorted((int(m[1]), name) for name in names if (m := re.fullmatch(pattern, name)))
        if not 0 < len(pages) <= 80:
            raise ValueError()
        shared = []
        if kind == ".xlsx" and "xl/sharedStrings.xml" in names:
            shared = [chunks(n, "t") for n in xml("xl/sharedStrings.xml") if local(n) == "si"]
        for index, name in pages:
            root = xml(name)
            if kind == ".pptx":
                yield "幻灯片 " + str(index)
                for node in root.iter():
                    if local(node) == "p":
                        yield chunks(node, "t")
                continue
            yield "工作表 " + str(index)
            for row in root.iter():
                if local(row) != "row":
                    continue
                values = []
                for cell in row:
                    if local(cell) != "c":
                        continue
                    typ = cell.get("t")
                    value = chunks(cell, "t" if typ == "inlineStr" else "v")
                    if typ == "s":
                        if not value.isdecimal() or len(value) > 7:
                            raise ValueError()
                        value = shared[int(value)]
                    values.append(value[:4096])
                    if len(values) > 512:
                        raise ValueError()
                yield "\t".join(values)

def pdf(data):
    reader = PdfReader(data, strict=True)
    if reader.is_encrypted or len(reader.pages) > 80:
        raise ValueError()
    for page in reader.pages:
        yield page.extract_text()

isolate()
data = io.BytesIO(sys.stdin.buffer.read((12 << 20) + 1))
if len(data.getbuffer()) > 12 << 20:
    raise ValueError()
remaining = 24000
output = []
for line in (pdf(data) if kind == ".pdf" else office(data)):
    if line and line.strip():
        output.append(line[:remaining])
        remaining -= len(line) + 1
        if remaining <= 0:
            output.append("【正文已截断】")
            break
sys.stdout.buffer.write("\n".join(output).encode("utf-8"))
'''


def preview(path, filename, size):
    """Return text only. The child never receives a path or a model-chosen input."""
    kind = Path(filename).suffix.lower()
    if kind not in _FORMATS or not 0 < size <= _LIMIT:
        return UNAVAILABLE
    try:
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW)) as source:
            data = source.read(size + 1)
        if len(data) != size:
            return UNAVAILABLE
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-c", _WORKER, kind],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd="/", env={}, close_fds=True, timeout=7, check=True)
        text = result.stdout.decode("utf-8").strip()
        text = "".join(ch for ch in text if ch.isprintable() or ch in "\t\n")
        return text.strip() or UNAVAILABLE
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return UNAVAILABLE

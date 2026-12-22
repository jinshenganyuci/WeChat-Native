// Release maintenance only. No private key or binary distribution in the repository.
import { readFileSync, writeFileSync, lstatSync, renameSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { createPublicKey, sign } from 'node:crypto'
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

const cwd = fileURLToPath(new URL('../', import.meta.url))
const plugin = 'plugin/wechat_native'
const output = join(cwd, plugin, 'updates/manifest.json')
const keyPath = join(homedir(), '.config/wechat-native-release/release-ed25519.pem')
const info = lstatSync(keyPath)
if (!info.isFile() || info.nlink !== 1 || (info.mode & 0o077) || info.uid !== process.getuid()) throw Error('Unsafe signing key')
const key = readFileSync(keyPath)
const publicKey = createPublicKey(key)
const [expected, data] = execFileSync('python3', ['-I', '-B', '-c', String.raw`
import pathlib, sys, subprocess
sys.path.insert(0, "plugin/wechat_native/updates")
import package as p
paths = subprocess.check_output(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "plugin", "compat", "runtime", "ui"]).decode().split("\0")
files = {}
for path in filter(None, paths):
    f = pathlib.Path(path)
    p.require(f.is_file() and not f.is_symlink())
    files[path] = f.read_bytes()
doc, _ = p.describe(files)
print(p.KEY)
print(p.canonical(doc).decode())
`], { cwd, encoding: 'utf8' }).trim().split('\n')
if (publicKey.asymmetricKeyType !== 'ed25519' ||
    publicKey.export({ type: 'spki', format: 'der' }).subarray(-32).toString('hex') !== expected) {
  throw Error('Unexpected signing identity')
}
const manifest = JSON.parse(data)
manifest.signature = sign(null, Buffer.from('WeChat-Native/python-release/v1\0' + data), key).toString('hex')
writeFileSync(output + '.tmp', JSON.stringify(manifest, null, 2) + '\n', { flag: 'wx' })
renameSync(output + '.tmp', output)
console.log('Signed WeChat Native', manifest.version, manifest.payload)

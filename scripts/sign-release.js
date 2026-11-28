// Builds and signs the release zip that installed copies update from. Run on Julian's PC (needs Node and gh):
//   gh release create v1.3.2 --generate-notes        (bump VERSION in hush.py first, push the commit)
//   .venv\Scripts\python scripts/build.py            builds dist\Hush.exe for this version
//   node scripts/sign-release.js --upload            zips tag v<VERSION>, signs zip + exe, uploads them with their .sig
// Old copies still update from GitHub's source zip; this one adds hush-<tag>.zip and its .sig next to it.
// Key: Windows Hello by default (scripts/hello-sign.ps1, a fingerprint or PIN). --recovery (or RELEASE_RECOVERY=1) signs with
// the passphrase-locked ed25519 key instead: RELEASE_SIGNING_KEY (a file path) or ~/.release-keys/updates-ed25519(.enc).pem.
// Copies before 1.6.0 trust only that recovery key. Never in a repo, never printed.
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync, spawnSync } = require('child_process');

const root = path.join(__dirname, '..');
const src = fs.readFileSync(path.join(root, 'hush.py'), 'utf8');
const version = /^VERSION = "([^"]+)"/m.exec(src)[1];
const pub = /^PUBKEY = bytes\.fromhex\("([0-9a-f]{64})"\)/m.exec(src)[1];
const helloN = /^HELLO_N = int\("([0-9a-f]+)", 16\)/m.exec(src)[1];
const recovery = process.argv.includes('--recovery') || process.env.RELEASE_RECOVERY === '1';
const tag = `v${version}`;
const ref = process.env.HUSH_REF || tag; // HUSH_REF=HEAD for a dry run before the tag exists
const keyDir = path.join(os.homedir(), '.release-keys');
const keyFile = process.env.RELEASE_SIGNING_KEY ||
  ['updates-ed25519.pem', 'updates-ed25519.enc.pem'].map((f) => path.join(keyDir, f)).find(fs.existsSync);

fs.mkdirSync(path.join(root, 'dist'), { recursive: true });
const zip = path.join(root, 'dist', `hush-${tag}.zip`);
execFileSync('git', ['-C', root, 'archive', '--format=zip', '--prefix=hush/', '-o', zip, ref], { stdio: 'inherit' });
// The installed Windows app updates from hush-<tag>.exe, built by install.ps1 (or scripts/build.py) into dist\Hush.exe.
// An exe that reports an older version would see this release as new and reinstall itself forever, so check it.
const built = path.join(root, 'dist', 'Hush.exe');
if (!fs.existsSync(built)) throw new Error('no dist\\Hush.exe: run scripts/build.py from this tag first');
const exeVersion = execFileSync('powershell', ['-NoProfile', '-Command', `(Get-Item '${built}').VersionInfo.ProductVersion`]).toString().trim();
if (exeVersion !== version) throw new Error(`dist\\Hush.exe is ${exeVersion}, not ${version}: rebuild it`);
const exe = path.join(root, 'dist', `hush-${tag}.exe`);
fs.copyFileSync(built, exe);

// a line typed in the terminal, not shown, read as UTF-8. PowerShell's Read-Host handed the passphrase back in the
// console code page, so a passphrase with a non-ASCII character never matched.
function ask(question) {
  const i = process.stdin;
  if (!i.isTTY) throw new Error('the recovery key needs its passphrase: run this in a terminal');
  return new Promise((res) => {
    process.stdout.write(question);
    let t = '';
    i.setRawMode(true); i.resume();
    i.on('data', function on(buf) {
      for (const c of buf.toString('utf8')) {
        if (c === '\u0003') { i.setRawMode(false); process.exit(130); } // Ctrl+C
        if (c === '\r' || c === '\n') { i.setRawMode(false); i.pause(); i.removeListener('data', on); process.stdout.write('\n'); return res(t); }
        t = c === '\u007f' || c === '\b' ? t.slice(0, -1) : t + c;
      }
    });
  });
}

const helloSign = (text) => {
  const r = spawnSync('powershell', ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', path.join(__dirname, 'hello-sign.ps1'), 'sign'],
    { input: text, stdio: ['pipe', 'pipe', 'inherit'] });
  if (r.status !== 0) throw new Error('Windows Hello did not sign');
  return Buffer.from(r.stdout.toString().trim(), 'base64');
};

(async () => {
  let privateKey;
  if (recovery) {
    const pem = fs.readFileSync(keyFile, 'utf8');
    const passphrase = pem.includes('ENCRYPTED') ? await ask('Release key passphrase: ') : undefined;
    try { privateKey = crypto.createPrivateKey({ key: pem, passphrase }); } catch { throw new Error('wrong passphrase'); }
  }
  const key = recovery ? crypto.createPublicKey({ key: Buffer.from('302a300506032b6570032100' + pub, 'hex'), format: 'der', type: 'spki' })
    : crypto.createPublicKey({ key: { kty: 'RSA', n: Buffer.from(helloN, 'hex').toString('base64url'), e: 'AQAB' }, format: 'jwk' });
  for (const file of [zip, exe]) {
    const text = Buffer.from(`Hush ${version} ${crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex')}\n`);
    const sig = recovery ? crypto.sign(null, text, privateKey) : helloSign(text);
    if (!crypto.verify(recovery ? null : 'sha256', text, key, sig)) throw new Error('this key does not match ' + (recovery ? 'PUBKEY' : 'HELLO_N') + ' in hush.py');
    fs.writeFileSync(file + '.sig', sig.toString('base64') + '\n');
    console.log('signed ' + path.basename(file));
  }
  if (process.argv.includes('--upload')) execFileSync('gh', ['release', 'upload', tag, zip, zip + '.sig', exe, exe + '.sig', '--clobber', '-R', 'loupedesk/hush'], { stdio: 'inherit' });
})().catch((e) => { console.error(e.message); process.exit(1); });

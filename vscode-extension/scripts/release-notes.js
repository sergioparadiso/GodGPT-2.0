/**
 * Release notes for a GitHub release, from the repo's CHANGELOG.md.
 *
 *   node scripts/release-notes.js <version> [previousVersion] > notes.md
 *
 * Prints every CHANGELOG section newer than previousVersion up to and
 * including version (a release that skips versions lists them all), then an
 * Install footer. With one section its "## x.y.z" heading is left out: the
 * release title already names the version. Exits 1 when version has no
 * section, so a release is never published without notes.
 * Used by .github/workflows/release-vsix.yml.
 */
const fs = require('fs');
const path = require('path');

const [version, prev] = process.argv.slice(2);
if (!version) {
  console.error('usage: release-notes.js <version> [previousVersion]');
  process.exit(2);
}

const cmp = (a, b) => {
  const pa = a.split('.').map(Number);
  const pb = b.split('.').map(Number);
  for (let i = 0; i < 3; i++) {
    if ((pa[i] || 0) !== (pb[i] || 0)) {
      return (pa[i] || 0) - (pb[i] || 0);
    }
  }
  return 0;
};

const text = fs.readFileSync(path.resolve(__dirname, '..', '..', 'CHANGELOG.md'), 'utf8')
  .replace(/\r\n/g, '\n');
const sections = [];
let cur = null;
for (const line of text.split('\n')) {
  const m = /^## (\d+\.\d+\.\d+)\b/.exec(line);
  if (m) {
    cur = { version: m[1], heading: line, body: [] };
    sections.push(cur);
  } else if (/^## /.test(line)) {
    cur = null;   // "## Unreleased" and the like: never part of a release
  } else if (cur) {
    cur.body.push(line);
  }
}

const picked = sections.filter(s =>
  cmp(s.version, version) <= 0 && (prev ? cmp(s.version, prev) > 0 : s.version === version));
if (!picked.some(s => s.version === version)) {
  console.error(`release-notes: CHANGELOG.md has no "## ${version}" section`);
  process.exit(1);
}

const out = picked.map(s => {
  const body = s.body.join('\n').trim();
  return picked.length === 1 ? body : `${s.heading}\n\n${body}`;
}).join('\n\n');

const vsix = `godgpt2-${version}.vsix`;
process.stdout.write(`${out}\n\n### Install\n\nDownload \`${vsix}\` below, then in VS Code: ` +
  `Extensions → \`...\` → *Install from VSIX...*, or run \`code --install-extension ${vsix}\`. ` +
  `Installed copies 1.0.61 and later offer the update themselves ` +
  `(**GodGPT2: Check for Updates**).\n`);

/**
 * Copy the godgpt Python package from the repo into bundled/godgpt so the
 * packaged vsix carries its own backend (machines without a checkout then
 * just work — resolveRepo falls back to this copy).
 * Run automatically via the `prepackage` npm script.
 */
const fs = require('fs');
const path = require('path');

const src = path.resolve(__dirname, '..', '..', 'godgpt');
const dst = path.resolve(__dirname, '..', 'bundled', 'godgpt');

if (!fs.existsSync(path.join(src, '__main__.py'))) {
  console.error('bundle: godgpt package not found at ' + src);
  process.exit(1);
}

fs.rmSync(dst, { recursive: true, force: true });
fs.mkdirSync(dst, { recursive: true });

let n = 0;
function walk(rel) {
  for (const ent of fs.readdirSync(path.join(src, rel), { withFileTypes: true })) {
    if (ent.name === '__pycache__' || ent.name.endsWith('.pyc')) {
      continue;
    }
    const s = path.join(src, rel, ent.name);
    const d = path.join(dst, rel, ent.name);
    if (ent.isDirectory()) {
      fs.mkdirSync(d, { recursive: true });
      walk(path.join(rel, ent.name));
    } else if (ent.name.endsWith('.py') || ent.name.endsWith('.md') || ent.name.endsWith('.json')) {
      fs.copyFileSync(s, d);
      n++;
    }
  }
}
walk('');
console.log(`bundle: copied ${n} files -> ${dst}`);

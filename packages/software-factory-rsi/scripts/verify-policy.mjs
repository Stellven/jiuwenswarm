import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';

const root = new URL('../', import.meta.url);
const pins = JSON.parse(await readFile(new URL('./policy-sha256.json', import.meta.url), 'utf8'));
for (const [file, expected] of Object.entries(pins)) {
  const bytes = await readFile(new URL(file, root));
  const actual = createHash('sha256').update(bytes).digest('hex');
  if (actual !== expected) throw new Error(`Policy or skill digest differs: ${file}`);
}
console.log(`Verified ${Object.keys(pins).length} policy and skill files.`);

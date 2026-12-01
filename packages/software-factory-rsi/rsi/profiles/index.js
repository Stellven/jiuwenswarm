import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

export const DEFAULT_PROFILE = fileURLToPath(new URL('./runtime-profile.json', import.meta.url));

function fail(message) {
  const error = new Error(message);
  error.code = 'INVALID_PROFILE';
  throw error;
}

export function getPath(object, path) {
  return path.split('.').reduce((value, key) => value?.[key], object);
}

// Deliberately restricted data-only YAML reader. No tags, aliases, anchors,
// merges, executable constructors, implicit dates or multiline scalars.
// JSON is supported for arbitrary nested configuration.
function stripComment(line) {
  let quote = null;
  for (let i = 0; i < line.length; i++) {
    const char = line[i];
    if (quote) { if (char === quote && line[i - 1] !== '\\') quote = null; }
    else if (char === '"' || char === "'") quote = char;
    else if (char === '#' && (i === 0 || /\s/.test(line[i - 1]))) return line.slice(0, i);
  }
  return line;
}

function splitFlow(text) {
  let depth = 0, quote = null, start = 0;
  const parts = [];
  for (let i = 0; i < text.length; i++) {
    const char = text[i];
    if (quote) { if (char === quote && text[i - 1] !== '\\') quote = null; }
    else if (char === '"' || char === "'") quote = char;
    else if (char === '[' || char === '{') depth++;
    else if (char === ']' || char === '}') depth--;
    else if (char === ',' && depth === 0) { parts.push(text.slice(start, i).trim()); start = i + 1; }
    if (depth < 0) fail('Unbalanced flow collection');
  }
  if (quote || depth !== 0) fail('Unterminated flow value');
  if (text.slice(start).trim()) parts.push(text.slice(start).trim());
  return parts;
}

function pair(text) {
  const match = text.match(/^([^:]+):(?:\s+(.*)|$)/);
  if (!match) fail(`Expected a mapping entry: ${text}`);
  const key = match[1].trim().replace(/^(['"])(.*)\1$/, '$2');
  if (['__proto__', 'constructor', 'prototype', '<<'].includes(key)) fail('Unsafe configuration key');
  return [key, match[2] ?? ''];
}

function scalar(text) {
  text = text.trim();
  if (!text) return null;
  if (/^[!&*|>]/.test(text) || /<[^>]+>/.test(text)) fail(`Unresolved or unsupported value: ${text}`);
  if (text.startsWith('[')) {
    if (!text.endsWith(']')) fail('Unterminated array');
    return splitFlow(text.slice(1, -1)).map(scalar);
  }
  if (text.startsWith('{')) {
    if (!text.endsWith('}')) fail('Unterminated mapping');
    const result = {};
    for (const entry of splitFlow(text.slice(1, -1))) {
      const [key, value] = pair(entry);
      if (Object.hasOwn(result, key)) fail(`Duplicate key ${key}`);
      result[key] = scalar(value);
    }
    return result;
  }
  if (text.startsWith('"')) { try { return JSON.parse(text); } catch { fail('Invalid quoted value'); } }
  if (text.startsWith("'")) {
    if (!text.endsWith("'")) fail('Invalid quoted value');
    return text.slice(1, -1).replace(/''/g, "'");
  }
  if (text === 'null' || text === '~') return null;
  if (text === 'true') return true;
  if (text === 'false') return false;
  if (/^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$/.test(text)) {
    const number = Number(text);
    if (!Number.isFinite(number)) fail('Non-finite number');
    return number;
  }
  return text;
}

export function parseConfig(text, format = 'yaml') {
  text = text.replace(/^\uFEFF/, '');
  if (format === 'json' || /^[\s]*[\[{]/.test(text)) {
    try { return JSON.parse(text, (key, value) => {
      if (['__proto__', 'prototype', 'constructor'].includes(key)) fail('Unsafe configuration key');
      return value;
    }); } catch (error) { fail(`Invalid JSON: ${error.message}`); }
  }
  const lines = text.split(/\r?\n/).map((line, index) => {
    if (/^\s*\t/.test(line)) fail(`Tabs not supported at line ${index + 1}`);
    const clean = stripComment(line).trimEnd();
    return { indent: clean.length - clean.trimStart().length, text: clean.trimStart(), line: index + 1 };
  }).filter(line => line.text && line.text !== '---');
  let cursor = 0;
  function block(indent) {
    const list = lines[cursor]?.text.startsWith('- ');
    const result = list ? [] : {};
    while (cursor < lines.length && lines[cursor].indent === indent) {
      const current = lines[cursor++];
      if (list) {
        if (!current.text.startsWith('- ')) fail(`Mixed list/mapping at line ${current.line}`);
        result.push(scalar(current.text.slice(2)));
      } else {
        const [key, value] = pair(current.text);
        if (Object.hasOwn(result, key)) fail(`Duplicate key ${key}`);
        result[key] = value ? scalar(value) : (lines[cursor]?.indent > indent ? block(lines[cursor].indent) : null);
      }
      if (lines[cursor]?.indent > indent) fail(`Unsupported indentation at line ${lines[cursor].line}; use JSON for complex data`);
    }
    return result;
  }
  const result = lines.length ? block(lines[0].indent) : {};
  if (cursor !== lines.length) fail('Inconsistent indentation');
  return result;
}

export function readConfig(path) {
  return parseConfig(readFileSync(path, 'utf8'), String(path).endsWith('.json') ? 'json' : 'yaml');
}

const positive = [
  'autonomy.a2_needs_sound_diagnoses', 'autonomy.a3_needs_clean_admissions', 'autonomy.a4_needs_clean_promotions',
  'onboarding.inspection_wall_minutes', 'onboarding.refresh_wall_minutes', 'onboarding.max_files',
  'onboarding.max_file_bytes', 'onboarding.max_total_bytes', 'onboarding.max_findings', 'onboarding.max_quote_chars',
  'opportunity.min_runs', 'opportunity.min_distinct_tasks', 'diagnosis.min_competing_causes',
  'experiment.speed_repeats', 'experiment.paired_blocks_min', 'component_qualification.paired_rounds',
  'component_qualification.max_no_progress', 'factory_confirmation.min_fresh_tasks',
  'ledger.stall_window_sessions', 'ledger.retirement_window_sessions', 'improver.min_recurring_sessions',
  'improver.min_closed_opportunities', 'improver.max_concurrent_campaigns', 'workflow.max_cycles', 'trace_summary.max_chars'
];
const nonnegative = ['critic.max_repairs', 'experiment.invalid_reruns', 'component_qualification.warmup_batches', 'ledger.unmeasured_failures_shown'];
const fractions = ['opportunity.headroom_minimum', 'experiment.missing_limit', 'component_qualification.alpha',
  'component_qualification.min_pass_rate_gain', 'component_qualification.min_timing_gain', 'improver.budget_share'];

export function validateProfile(profile) {
  if (!profile || typeof profile !== 'object' || Array.isArray(profile)) fail('Profile must be a mapping');
  if (!profile.profile || !['proposed', 'calibrated'].includes(profile.status)) fail('Profile name and status required');
  for (const key of positive) {
    const value = getPath(profile, key);
    if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) fail(`Missing or invalid positive limit: ${key}`);
  }
  for (const key of nonnegative) {
    const value = getPath(profile, key);
    if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) fail(`Missing or invalid nonnegative limit: ${key}`);
  }
  for (const key of fractions) {
    const value = getPath(profile, key);
    if (typeof value !== 'number' || !Number.isFinite(value) || value < 0 || value > 1) fail(`Missing or invalid fraction: ${key}`);
  }
  if (profile.autonomy.start_level !== 'A0') fail('A new factory must start at A0');
  if (!Array.isArray(profile.autonomy.a4_allowed_effect_classes) || profile.autonomy.a4_allowed_effect_classes.includes('irreversible')) fail('A4 requires an explicit eligible effect-class list that excludes irreversible');
  if (profile.improver.max_concurrent_campaigns !== 1) fail('Policy permits only one improver campaign');
  if (!Array.isArray(profile.onboarding.excluded_directories) || !Array.isArray(profile.onboarding.text_extensions)) fail('Inspection scope lists required');
  return profile;
}

export function loadProfile(path = DEFAULT_PROFILE) {
  return validateProfile(readConfig(path));
}

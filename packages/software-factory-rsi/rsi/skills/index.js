import { readFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { ensure } from '../core/errors.js';
import { validateReference } from '../records/index.js';

export const SKILLS = Object.freeze(['inspect','maintain-map','observe','diagnose','design-experiment','make-change','critic','interpret-results','record']);
export const IMPROVABLE_SKILLS = Object.freeze(SKILLS.filter(name => name !== 'critic'));

const skillHash = bytes => createHash('sha256').update(bytes).digest('hex');

export function validateSkillVersion(content, expectedName) {
  const { name, version, sha256, text } = content ?? {};
  ensure(SKILLS.includes(name) && (expectedName === undefined || name === expectedName),
    'INVALID_SKILL_VERSION', 'Skill identity must match its authorized name');
  ensure(typeof version === 'string' && /^[1-9]\d*(?:\.(?:0|[1-9]\d*))*$/.test(version),
    'INVALID_SKILL_VERSION', 'Skill version must be a positive numeric version label');
  const [heading, blank, versionLine, ...instructions] = typeof text === 'string' ? text.split(/\r?\n/) : [];
  ensure(heading === `# RSI skill ${name}` && blank === '' && versionLine === `Version: ${version}` &&
    instructions.join('\n').trim().length > 0 && skillHash(text) === sha256,
    'INVALID_SKILL_VERSION', 'Skill text, name, version and content hash must agree');
  return Object.freeze({ name, version, sha256, text });
}

export function validateSkillRevision(parent, child) {
  const previous = validateSkillVersion(parent);
  const next = validateSkillVersion(child, previous.name);
  ensure(IMPROVABLE_SKILLS.includes(previous.name), 'PROTECTED_SKILL', 'The critic skill is protected');
  const instructions = skill => skill.text.split(/\r?\n/).slice(3).join('\n').trim();
  ensure(next.version !== previous.version && instructions(next) !== instructions(previous),
    'UNCHANGED_CHILD', 'Skill revision requires a new version and changed instructions');
  return next;
}

export function resolveSkillRef(store, ref, {factoryId, expectedName} = {}) {
  validateReference(ref);
  const record = store.resolve(ref);
  ensure(record.kind === 'artifact' && record.payload.artifact_type === 'rsi_skill' &&
    record.visibility === 'development' && (factoryId === undefined || record.factory_id === factoryId),
    'INVALID_SKILL_REF', 'Skill ref must identify a development skill artifact for this factory');
  return validateSkillVersion(record.payload.content, expectedName);
}

export function resolveSessionSkills(store, refs, factoryId) {
  ensure(Array.isArray(refs) && refs.length > 0, 'UNFROZEN_SESSION', 'Session skill refs are required');
  const skills = {};
  for (const ref of refs) {
    const skill = resolveSkillRef(store, ref, {factoryId});
    ensure(!Object.hasOwn(skills, skill.name), 'UNFROZEN_SESSION', `Session has multiple versions of ${skill.name}`);
    skills[skill.name] = skill;
  }
  return Object.freeze(skills);
}

// The controller supplies the active refs. An artifact's presence in the store
// cannot select it, and resolving a frozen session never consults active refs.
export function resolveActiveSkills(store, {baseline, activeRefs = {}, factoryId}) {
  const skills = new Map();
  for (const candidate of baseline) {
    const skill = validateSkillVersion(candidate);
    ensure(!skills.has(skill.name), 'INVALID_SKILL_VERSION', `Duplicate baseline skill ${skill.name}`);
    skills.set(skill.name, skill);
  }
  for (const [name, ref] of Object.entries(activeRefs)) {
    ensure(IMPROVABLE_SKILLS.includes(name) && skills.has(name), 'PROTECTED_SKILL',
      `Active skill selection cannot replace ${name}`);
    skills.set(name, resolveSkillRef(store, ref, {factoryId, expectedName:name}));
  }
  return Object.freeze([...skills.values()]);
}

export async function loadSkills({ version = '1' } = {}) {
  ensure(['1', '2', '3', '4'].includes(version), 'INVALID_SKILL_VERSION', 'Choose an available human-authored RSI skill release');
  const skills = await Promise.all(SKILLS.map(async name => {
    let revision = version;
    if (version === '3' || version === '4') {
      revision = name === 'observe' || (version === '4' && name === 'diagnose') ? '3' : '2';
    }
    const bytes = await readFile(new URL(`./${name}.v${revision}.md`, import.meta.url));
    return validateSkillVersion({name, version: revision, sha256:skillHash(bytes), text:bytes.toString('utf8')}, name);
  }));
  return Object.freeze(skills);
}
// Controller remains the authoritative visibility gate. The loader adds a narrow
// development-only context rather than allowing a caller to inject hidden records.
export function skillContext({skill,role,recordRefs,controller,sessionId,proposerIdentity,criticIdentity}) {
  skill = validateSkillVersion(skill);
  if (skill.name==='critic' && (!criticIdentity || criticIdentity===proposerIdentity || role!=='critic')) throw new Error('Critic requires independent identity and context');
  if (!controller || typeof controller.buildContext!=='function') throw new Error('Controller visibility gate required');
  if(!['orchestrator','proposer','critic'].includes(role))throw new Error('Skill contexts cannot acquire judge or custodian roles');
  if (sessionId) {
    const session = controller.status?.().sessions?.[sessionId];
    const pinned = resolveSessionSkills(controller.store,session?.improverRefs,controller.factoryId)[skill.name];
    ensure(pinned?.sha256 === skill.sha256, 'UNFROZEN_SESSION', 'Skill context must use its frozen session version');
    skill = pinned;
  }
  return Object.freeze({skill,records:controller.buildContext(role, recordRefs),sessionId});
}

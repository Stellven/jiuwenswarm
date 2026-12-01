export class RSIError extends Error {
  constructor(code, message, details = {}) { super(message); this.name = 'RSIError'; this.code = code; this.details = details; }
}
export function ensure(condition, code, message, details) { if (!condition) throw new RSIError(code, message, details); }

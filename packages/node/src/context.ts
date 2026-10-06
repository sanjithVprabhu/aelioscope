// Explicit case/session/prompt scopes propagated with AsyncLocalStorage.
import { AsyncLocalStorage } from 'node:async_hooks';
import { defaultRedact } from './redact.js';
import type { Scope } from './recorder.js';

const EMPTY: Scope = Object.freeze({ caseKey: null, sessionId: null, promptId: null, promptVersion: null });
const scopes = new AsyncLocalStorage<Scope>();
const suppression = new AsyncLocalStorage<boolean>();
const OPAQUE = /^[A-Za-z0-9_.:/@#+=-]{1,256}$/;

export class ScopeError extends Error {
  override name = 'ScopeError';
}

export function validateOpaque(kind: string, value: unknown): string {
  if (typeof value !== 'string' || !value) throw new ScopeError(`${kind} must be a non-empty string`);
  if (!OPAQUE.test(value)) throw new ScopeError(`${kind} must be an opaque identifier (letters, digits, _.:/@#+=-, max 256)`);
  if (defaultRedact(value) !== value) throw new ScopeError(`${kind} looks like it contains a secret or personal data; use an opaque identifier`);
  return value;
}

export function currentScope(): Scope {
  return scopes.getStore() ?? EMPTY;
}

function push<T>(changes: Partial<Scope>, fn: () => T): T {
  if (typeof fn !== 'function') throw new ScopeError('scope callback must be a function');
  return scopes.run(Object.freeze({ ...currentScope(), ...changes }), fn);
}

export function withCase<T>(key: string, fn: () => T): T {
  return push({ caseKey: validateOpaque('case key', key) }, fn);
}

export function withSession<T>(sessionId: string, fn: () => T): T {
  return push({ sessionId: validateOpaque('session id', sessionId) }, fn);
}

export function withPrompt<T>(promptId: string, version: string | null | undefined, fn: () => T): T {
  validateOpaque('prompt id', promptId);
  if (version !== null && version !== undefined) validateOpaque('prompt version', version);
  return push({ promptId, promptVersion: version ?? null }, fn);
}

export function suppressed(): boolean {
  return suppression.getStore() === true;
}

export function withSuppressed<T>(fn: () => T): T {
  return suppression.run(true, fn);
}

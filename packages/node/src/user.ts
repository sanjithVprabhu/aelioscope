// End-user attribution: withUser(id, fn) tags everything inside with aelio.user.hash, a keyed hash of the id.
import { createHmac } from 'node:crypto';
import { ConfigError } from './config.js';
import { push, ScopeError } from './context.js';
import { getRuntime } from './runtime.js';

const USER_HASH_VERSION = 'aelio.user.v1:';

/** HMAC-SHA256 of the user id under the service's secret key; stable per user, unreadable without the key. */
export function userHash(key: string, userId: string): string {
  return 'u_' + createHmac('sha256', Buffer.from(key, 'utf8')).update(USER_HASH_VERSION + userId, 'utf8').digest('hex').slice(0, 32);
}

/** Attribute everything inside to one end user, for repeat-contact and per-user views. Requires userHashKey. */
export function withUser<T>(userId: string, fn: () => T): T {
  if (typeof userId !== 'string' || !userId || userId.length > 1024) throw new ScopeError('user id must be a non-empty string of at most 1024 characters');
  const key = getRuntime()?.cfg.userHashKey;
  if (!key) throw new ConfigError('withUser() needs init({ userHashKey }) (or AELIO_USER_HASH_KEY): user ids are only sent as keyed hashes');
  return push({ userHash: userHash(key, userId) }, fn);
}

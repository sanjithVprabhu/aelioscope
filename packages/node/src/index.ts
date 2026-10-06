// Public API of @aelio/sdk. Importing has no side effects until init().
export { init, flush, shutdown, stats, instrumentFetch, getRuntime, type FlushResult, type LifecycleOptions } from './runtime.js';
export { withCase, withSession, withPrompt, ScopeError } from './context.js';
export { ConfigError, type InitOptions, type RedactModule } from './config.js';
export { VERSION } from './version.js';

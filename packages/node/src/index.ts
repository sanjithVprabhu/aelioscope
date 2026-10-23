// Public API of @aelio/sdk. Importing has no side effects until init().
export { init, flush, shutdown, stats, instrumentFetch, getRuntime, type FlushResult, type LifecycleOptions } from './runtime.js';
export { withCase, withSession, withPrompt, withWorkflow, ScopeError } from './context.js';
export { withStep, Step, type StepOptions } from './steps.js';
export { withUser } from './user.js';
export { Blocked, PolicyError } from './policy.js';
export { ConfigError, type InitOptions, type RedactModule, type WorkflowSpec } from './config.js';
export { VERSION } from './version.js';

// Manual spans for work the wire layer cannot see: agents, retrieval, guardrails, and tools the app runs itself.
//
//   await withStep('retrieval', 'vector_search', () => index.search(query));
//   await withStep('tool', 'skills_roadmap_build', async (step) => {
//     const r = await buildRoadmap();
//     step.charge(0.004); // what the tool itself cost, in USD
//     if (!r.ok) step.fail('build_rejected');
//     return r;
//   });
//   await withStep('tool', 'web_lookup', run, { callId: toolCall.id }); // executing a tool the model called
//   try {                                                                   // with init({ policy: 'policy/constraints.yaml' })
//     await withStep('tool', 'issue_refund', (s) => { if (s.warning) log(s.warning); return refund(); }, { values: { amount: 212.4 } });
//   } catch (e) {
//     if (e instanceof Blocked) return e.payload;                           // a rule in block mode refused the call
//     throw e;
//   }
//
// LLM calls and nested steps inside carry aelio.step.parent and join the step's case. A throw or rejection marks the
// span ERROR with the error's name and propagates unchanged. Inside an aelio scope, a tool step links to the last LLM
// call made before it in that flow (aelio.tool.requested_by).
import { newSpanId } from './cases.js';
import type { Execution } from './policy.js';
import type { StepJob } from './recorder.js';
import { FIELDS } from './contract.js';
import { currentScope, lastLlmCall, push, ScopeError, suppressed, validateOpaque } from './context.js';
import { Blocked } from './policy.js';
import { getRuntime } from './runtime.js';

const MANUAL_KINDS = new Set(FIELDS.enums.manual_span_kind);
const mono = (): bigint => process.hrtime.bigint();
const wallNs = (): bigint => BigInt(Math.round((performance.timeOrigin + performance.now()) * 1e6));

function errName(e: unknown): string {
  const name = e && typeof e === 'object' && typeof (e as { name?: unknown }).name === 'string' ? (e as { name: string }).name : 'Error';
  return /^[A-Za-z_][A-Za-z0-9_.]{0,63}$/.test(name) ? name : 'Error';
}

/** Handle for an open step; fail() records a failure that did not throw. */
export class Step {
  errorType: string | null = null;
  chargeUsd: number | null = null;
  /** Set when a policy rule in warn mode was broken by this call. */
  warning: string | null = null;
  readonly recorded: Record<string, unknown> = {};

  /** Record argument values of this tool call. Only fields allowlisted in init({ toolValues }) are exported. */
  values(fields: Record<string, unknown>): void {
    Object.assign(this.recorded, fields);
  }
  constructor(readonly kind: string, readonly name: string, readonly spanId: string) {}

  /** Report what this step itself cost, in US dollars. Repeated calls add up. */
  charge(usd: number): void {
    if (typeof usd !== 'number' || !Number.isFinite(usd) || usd < 0) throw new ScopeError('charge must be a finite, non-negative number of US dollars');
    this.chargeUsd = (this.chargeUsd ?? 0) + usd;
  }

  fail(errorType = 'error'): void {
    if (typeof errorType !== 'string' || !errorType) throw new ScopeError('errorType must be a non-empty string');
    this.errorType = errorType.slice(0, 128);
  }
}

export interface StepOptions {
  /** Tool steps: the id of the model's tool call this execution answers. */
  callId?: string;
  /** Tool steps: argument values, checked by the policy gate and exported when allowlisted. */
  values?: Record<string, unknown>;
}

export function withStep<T>(kind: string, name: string, fn: (step: Step) => T, options: StepOptions = {}): T {
  if (!MANUAL_KINDS.has(kind)) throw new ScopeError(`step kind must be one of ${[...MANUAL_KINDS].sort().join(', ')}; llm spans come from the wire`);
  validateOpaque('step name', name);
  if (typeof fn !== 'function') throw new ScopeError('step callback must be a function');
  const callId = options.callId ?? null;
  if (callId !== null) {
    if (kind !== 'tool') throw new ScopeError('callId is only for tool steps');
    validateOpaque('tool call id', callId);
  }
  if (options.values !== undefined && (kind !== 'tool' || options.values === null || typeof options.values !== 'object')) throw new ScopeError('values must be an object, and only for tool steps');
  const outer = currentScope();
  const requestedBy = kind === 'tool' ? lastLlmCall() : null;
  const step = new Step(kind, name, newSpanId());
  if (options.values) step.values(options.values);
  const startWallNs = wallNs();
  const startMonoNs = mono();
  const rt = getRuntime();
  const live = rt !== null && rt.accepting && !suppressed();
  let gate: StepJob['gate'] = null;
  let execution: Execution | null = null;
  if (live && kind === 'tool' && rt.gate) {
    const t0 = process.hrtime.bigint();
    const [d, ex, version] = rt.gate.check(outer.caseKey, name, { ...step.recorded });
    execution = ex;
    gate = { decision: d.decision, rule_id: d.rule_id, violations: d.violations, unscoped: d.unscoped, policy_version: version, latency_us: Number((process.hrtime.bigint() - t0) / 1000n) };
    if (d.decision === 'warn') step.warning = d.message;
    else if (d.decision === 'block') {
      rt.submitStep({ kind, name, spanId: step.spanId, scope: outer, startWallNs, startMonoNs, endMonoNs: mono(), errorType: 'gate_blocked', seq: 0, callId, requestedBy, values: { ...step.recorded }, gate });
      throw new Blocked(d.rule_id ?? '', d.message ?? 'blocked by policy');
    }
  }
  const finish = (failed: boolean, e?: unknown): void => {
    if (failed && step.errorType === null) step.fail(errName(e));
    if (execution) rt!.gate!.finish(execution);
    if (!live) return;
    rt.submitStep({ kind, name, spanId: step.spanId, scope: outer, startWallNs, startMonoNs, endMonoNs: mono(), errorType: step.errorType, seq: 0, callId, requestedBy, chargeUsd: step.chargeUsd, values: kind === 'tool' ? { ...step.recorded } : null, gate });
  };
  let result: T;
  try {
    result = push({ stepParent: step.spanId }, () => fn(step));
  } catch (e) {
    finish(true, e);
    throw e;
  }
  if (result !== null && typeof result === 'object' && typeof (result as { then?: unknown }).then === 'function') {
    return (result as unknown as PromiseLike<unknown>).then(
      (v) => {
        finish(false);
        return v;
      },
      (e: unknown) => {
        finish(true, e);
        throw e;
      },
    ) as T;
  }
  finish(false);
  return result;
}

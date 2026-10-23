// Convert one captured attempt into validated spans and content records.
import * as P from './providers.js';
import { canonicalize, CHAIN_ROOT, chainNext, explicitCaseId, pyLoads, rollingChain, sha32 } from './canonical.js';
import { CaseTracker, newSpanId, newTraceId, type Assignment, type PendingTool } from './cases.js';
import type { WorkflowSpec } from './config.js';
import type { Attrs, SpanRecord } from './schema.js';

export interface Scope {
  caseKey: string | null;
  sessionId: string | null;
  promptId: string | null;
  promptVersion: string | null;
  workflow: string | null;
  /** Span id of the enclosing withStep(), if any. */
  stepParent: string | null;
  /** Keyed hash of the end user's id; the raw id is never kept. */
  userHash: string | null;
}

/** One finished withStep() block, recorded as a manual span. */
export interface StepJob {
  kind: string;
  name: string;
  spanId: string;
  /** Snapshot at step start; scope.stepParent is the enclosing step. */
  scope: Scope;
  startWallNs: bigint;
  startMonoNs: bigint;
  endMonoNs: bigint;
  errorType: string | null;
  seq: number;
  /** Tool steps: the model's tool call this execution answers. */
  callId?: string | null;
  /** Tool steps: the last LLM call made before the step. */
  requestedBy?: string | null;
  chargeUsd?: number | null;
  /** Tool steps: argument values given by the app. */
  values?: Record<string, unknown> | null;
  /** Tool steps: the gate's decision, when a policy is loaded. */
  gate?: { decision: string; rule_id: string | null; violations: string[]; unscoped: boolean; policy_version: string; latency_us: number } | null;
}

/** One captured attempt transferred from the event loop to the worker. Times are bigint nanoseconds. */
export interface Job {
  route: P.Route;
  startWallNs: bigint;
  startMonoNs: bigint;
  requestBody: Uint8Array | null;
  retryAttempt: number | null;
  scope: Scope;
  endMonoNs: bigint;
  status: number | null;
  contentType: string;
  contentEncoding: string | null;
  chunks: [bigint, Uint8Array][];
  decoded: boolean;
  excType: string | null;
  cancelled: boolean;
  truncated: boolean;
  nbytes: number;
  seq: number;
  maxCaptureBytes?: number;
  /** Assigned when the request is sent, so app code can link to this call. */
  spanId?: string | null;
}

export interface Envelope {
  seq: number;
  spans: SpanRecord[];
  contents: P.Content[];
  failed?: boolean;
}

export interface StatsSink {
  add(name: string, n?: number): void;
}

const wall = (job: Job, mono: bigint): bigint => job.startWallNs + (mono > job.startMonoNs ? mono - job.startMonoNs : 0n);
const maxBig = (a: bigint, b: bigint): bigint => (a > b ? a : b);

function concat(chunks: [bigint, Uint8Array][]): Uint8Array {
  return Buffer.concat(chunks.map(([, c]) => c));
}

export class Recorder {
  /** A tool may belong to several workflows: tool -> [workflow, role][]. */
  private readonly toolWorkflow = new Map<string, [string, 'step' | 'reply' | 'terminal'][]>();

  private readonly toolValues: Map<string, string[]>;

  constructor(
    readonly tracker: CaseTracker,
    readonly norm: P.Normalizer,
    readonly serviceName: string,
    readonly environment: string | null,
    readonly stats: StatsSink,
    workflows: WorkflowSpec[] = [],
    toolValues: [string, string[]][] = [],
    /** (caseKey, tokens): feeds the gate's per-case token count. */
    readonly onTokens: ((caseKey: string, n: number) => void) | null = null,
  ) {
    this.toolValues = new Map(toolValues);
    for (const w of workflows) {
      for (const t of w.tools) {
        const list = this.toolWorkflow.get(t) ?? [];
        list.push([w.name, t === w.terminal ? 'terminal' : w.reply?.includes(t) ? 'reply' : 'step']);
        this.toolWorkflow.set(t, list);
      }
    }
  }

  /** Allowlisted argument fields as canonical JSON: numbers, booleans and redacted strings up to 256 chars. */
  private values(tool: string, raw: unknown): string | null {
    const fields = this.toolValues.get(tool);
    if (!fields || raw === null || typeof raw !== 'object' || Array.isArray(raw)) return null;
    const out: Record<string, unknown> = {};
    for (const f of fields) {
      const v = (raw as Record<string, unknown>)[f];
      if (typeof v === 'boolean' || (typeof v === 'number' && Number.isFinite(v))) out[f] = v;
      else if (typeof v === 'string') out[f] = [...this.norm.r.text(v)[0]].slice(0, 256).join('');
    }
    return Object.keys(out).length ? canonicalize(out) : null;
  }

  private callArgs(msg: P.Content | undefined, callId: string): unknown {
    if (!msg) return null;
    try {
      for (const part of (JSON.parse(msg.body) as { parts: Record<string, unknown>[] }).parts) {
        if (part.type === 'tool_call' && part.id === callId) return JSON.parse(part.args as string);
      }
    } catch {
      return null;
    }
    return null;
  }

  /**
   * Pick the tool's workflow: the enclosing withWorkflow() scope if the tool belongs to it, else the tool's only
   * workflow. A shared tool outside a matching scope is ambiguous and gets no role; the backend can resolve it from
   * the aelio.workflows resource attribute. Otherwise the scope (if any) names the feature.
   */
  private workflowAttrs(a: Attrs, toolName: string | null, scopeWorkflow: string | null | undefined, failed: boolean, observed = true): void {
    const cands = (toolName ? this.toolWorkflow.get(toolName) : undefined) ?? [];
    const declared = cands.find((c) => c[0] === scopeWorkflow) ?? (cands.length === 1 ? cands[0] : undefined);
    if (declared) {
      a['aelio.workflow.name'] = declared[0];
      a['aelio.workflow.role'] = declared[1];
      if (declared[1] === 'terminal') a['aelio.workflow.outcome'] = !observed ? 'not_observed' : failed ? 'failed' : 'delivered';
    } else if (scopeWorkflow) a['aelio.workflow.name'] = scopeWorkflow;
  }

  private parseResponse(job: Job, pr: P.ParsedRequest): P.ParsedResponse {
    const api = job.route.api;
    let body = concat(job.chunks);
    if (!job.decoded) {
      let dec: Uint8Array | null;
      try {
        dec = P.decodeBody(body, job.contentEncoding, Math.max(0, (job.maxCaptureBytes ?? (4 << 20)) - (job.requestBody?.length ?? 0)));
      } catch (error) {
        if (error instanceof P.DecodeLimitError) return P.newResponse({partial: true, reason: 'limit'});
        throw error;
      }
      if (dec === null) return P.newResponse({ partial: true, reason: 'unsupported_body' });
      if (dec !== body) {
        job.chunks = [[job.chunks.length ? job.chunks[job.chunks.length - 1]![0] : job.endMonoNs, dec]];
        body = dec;
      }
    }
    if (job.excType !== null && job.status === null) return P.newResponse({ failed: true, errorType: job.excType, partial: true, reason: 'transport' });
    if (job.status !== null && job.status >= 400) {
      const out = P.newResponse({ failed: true, errorType: P.errorTypeFromBody(job.status, job.truncated ? null : body) });
      if (job.truncated) {
        out.partial = true;
        out.reason = 'limit';
      }
      return out;
    }
    if (job.contentType.toLowerCase().includes('text/event-stream')) {
      const events = P.parseSse(job.chunks);
      const sr = api === P.CHAT ? P.assembleChat(events, pr.n) : api === P.RESPONSES ? P.assembleResponses(events) : P.assembleAnthropic(events);
      if (sr.errorType) {
        const out = sr.obj && Object.keys(sr.obj).length && sr.terminal ? P.parseResponseObj(api, sr.obj, this.norm) : P.newResponse();
        out.outputs = [];
        out.alternatives = [];
        out.toolCalls = [];
        out.usage = null;
        out.usageRaw = null;
        out.failed = true;
        out.errorType = sr.errorType;
        out.ttft = sr.firstOutputTs;
        return out;
      }
      let out: P.ParsedResponse;
      if (sr.terminal && sr.obj !== null) out = P.parseResponseObj(api, sr.obj, this.norm);
      else {
        out = P.newResponse({ partial: true });
        out.reason = job.truncated ? 'limit' : sr.malformed ? 'parse_error' : job.excType ? 'transport' : job.cancelled ? 'cancelled' : 'missing_terminal';
      }
      if (job.truncated && !out.partial) {
        out.partial = true;
        out.reason = 'limit';
      }
      if (job.excType) {
        out.failed = true;
        out.errorType = job.excType;
        if (!out.partial) {
          out.partial = true;
          out.reason = 'transport';
        }
      }
      out.ttft = sr.firstOutputTs;
      return out;
    }
    if (job.excType) return P.newResponse({ failed: true, errorType: job.excType, partial: true, reason: 'transport' });
    if (job.truncated) return P.newResponse({ partial: true, reason: 'limit' });
    let obj: unknown;
    try {
      obj = pyLoads(body);
    } catch {
      return P.newResponse({ partial: true, reason: 'parse_error' });
    }
    return P.parseResponseObj(api, obj, this.norm);
  }

  record(job: Job): Envelope {
    const env: Envelope = { seq: job.seq, spans: [], contents: [] };
    const route = job.route;
    const pr = P.parseRequest(route.api, job.truncated && job.requestBody === null ? null : job.requestBody, this.norm);
    if (job.truncated && job.requestBody !== null && !pr.ok) pr.reason = 'limit';
    const resp = this.parseResponse(job, pr);
    this.stats.add('normalization_errors', resp.normalizationErrors);
    if (!pr.ok) {
      resp.partial = true;
      resp.reason = resp.reason || pr.reason || 'parse_error';
      resp.outputs = [];
      resp.alternatives = [];
      resp.toolCalls = [];
      resp.usage = null;
      this.stats.add('normalization_errors', pr.reason === 'parse_error' ? 1 : 0);
    }
    if (resp.partial) {
      this.stats.add('partial_captures', 1);
      resp.usage = null;
      resp.usageRaw = null;
    }

    const contents = new Map<string, P.Content>();
    for (const c of [...pr.inputs, ...resp.outputs, ...(pr.toolDefs ? [pr.toolDefs] : [])]) if (!contents.has(c.hash)) contents.set(c.hash, c);

    const scope = job.scope;
    const explicit = scope.caseKey ? explicitCaseId(scope.caseKey, this.environment, this.serviceName) : null;
    const endpoint = route.endpoint || route.host;
    const scopeKey = JSON.stringify([endpoint, route.api, scope.sessionId ?? '']);
    const convo = pr.inputs.filter((c) => c.role !== 'system');
    const chain = rollingChain(convo.map((c) => c.hash));
    const matchChain = convo.every((c) => !c.match || c.match === c.hash) ? chain : rollingChain(convo.map((c) => c.match || c.hash));
    let lastAssistant = -1;
    for (let i = convo.length - 1; i >= 0; i--) {
      if (convo[i]!.role === 'assistant') {
        lastAssistant = i;
        break;
      }
    }
    const matchParent = lastAssistant >= 0 ? matchChain[lastAssistant]! : null;
    const parent = lastAssistant >= 0 ? chain[lastAssistant]! : null;
    // Private in-process retry key (never exported): any deterministic encoding works.
    const fingerprint = sha32(Buffer.from(JSON.stringify({
      api: route.api,
      endpoint,
      inputs: pr.inputs.map((c) => c.match || c.hash),
      model: pr.model,
      params: [pr.temperature, pr.topP, pr.maxTokens, pr.toolChoice, pr.stream, pr.n],
      previous_response_id: pr.previousResponseId ?? '',
      scope: [scope.caseKey ?? '', scope.sessionId ?? '', scope.promptId ?? '', scope.promptVersion ?? ''],
      tool_defs: pr.toolDefs ? pr.toolDefs.match || pr.toolDefs.hash : '',
    }), 'utf8'));
    const assign = this.tracker.assign({ explicitCaseId: explicit, scope: scopeKey, fingerprint, retryAttempt: job.retryAttempt, previousResponseId: pr.previousResponseId, parent: pr.ok ? matchParent : null });
    const spanId = job.spanId ?? newSpanId();
    const endMono = job.endMonoNs || job.startMonoNs;
    const startNs = job.startWallNs;
    const endNs = wall(job, endMono);

    const results: [string, string, boolean | null][] = [];
    for (const c of pr.inputs) {
      for (const [callId, isError] of c.toolResults) results.push([callId, c.hash, isError]);
    }
    for (const [tool, resultHash, isError] of this.tracker.matchResults(assign.caseId, new Set(pr.inputs.map((c) => c.hash)), results)) {
      env.spans.push(this.toolSpan(tool, startNs, resultHash, isError));
    }

    const a: Attrs = {
      'aelio.span.kind': 'llm',
      'aelio.capture.layer': 'wire',
      'aelio.timing.source': 'measured',
      'aelio.case.id': assign.caseId,
      'aelio.case.source': assign.source,
      'aelio.case.confidence': assign.confidence,
      'aelio.capture.partial': resp.partial,
      'server.address': route.host,
      'aelio.llm.provider': route.provider,
      'aelio.llm.api': route.api,
      'aelio.llm.request.model': pr.model,
      'aelio.llm.request.stream': pr.stream,
      'aelio.llm.input.messages': pr.inputs.map((c) => c.hash),
      'aelio.usage.status': 'absent',
    };
    if (assign.source === 'explicit') a['aelio.case.key'] = scope.caseKey!;
    if (scope.sessionId) a['aelio.session.id'] = scope.sessionId;
    if (scope.userHash) a['aelio.user.hash'] = scope.userHash;
    if (scope.promptId) a['aelio.prompt.id'] = scope.promptId;
    if (scope.promptVersion) a['aelio.prompt.version'] = scope.promptVersion;
    if (scope.stepParent) {
      a['aelio.step.parent'] = scope.stepParent;
      this.tracker.noteStepCase(scope.stepParent, assign, assign.source === 'explicit' ? scope.caseKey : null);
    }
    if (scope.workflow) a['aelio.workflow.name'] = scope.workflow;
    if (resp.partial) a['aelio.capture.reason'] = resp.reason || 'missing_terminal';
    if (job.status !== null) a['http.response.status_code'] = job.status;
    const opt: [string, string | number | null][] = [
      ['aelio.llm.request.temperature', pr.temperature],
      ['aelio.llm.request.top_p', pr.topP],
      ['aelio.llm.request.max_tokens', pr.maxTokens],
      ['aelio.llm.request.tool_choice', pr.toolChoice],
      ['aelio.llm.request.previous_response_id', pr.previousResponseId],
      ['aelio.llm.response.model', resp.responseModel],
      ['aelio.llm.response.id', resp.responseId],
      ['aelio.llm.response.status', resp.status],
      ['aelio.llm.response.service_tier', resp.serviceTier],
    ];
    for (const [k, v] of opt) if (v !== null) a[k] = v;
    if (pr.toolDefs) a['aelio.llm.tool_defs'] = pr.toolDefs.hash;
    if (job.retryAttempt !== null) {
      a['aelio.llm.retry.attempt'] = job.retryAttempt;
      a['aelio.llm.retry.source'] = 'sdk_header';
    }
    if (parent && pr.ok) a['aelio.case.chain.parent'] = parent;
    const status = resp.failed ? 'ERROR' : 'UNSET';
    if (resp.failed) a['error.type'] = resp.errorType || 'error';
    const success = !resp.failed && !resp.partial;
    if (success) {
      a['aelio.llm.output.messages'] = resp.outputs.map((c) => c.hash);
      if (resp.finishReason) a['aelio.llm.finish_reason'] = resp.finishReason;
      if (resp.finishRaw) a['aelio.llm.finish_reason.raw'] = resp.finishRaw;
      if (resp.toolCallCount !== null) a['aelio.llm.tool_calls.count'] = resp.toolCallCount;
      if (Object.keys(resp.builtinCalls).length) a['aelio.llm.builtin_tool_calls'] = canonicalize(resp.builtinCalls);
      if (resp.usage !== null && resp.usageRaw !== null) {
        a['aelio.usage.status'] = 'reported';
        a['aelio.usage.raw'] = resp.usageRaw;
        for (const [k, v] of Object.entries(resp.usage)) a[`aelio.usage.${k}`] = v;
      }
    }
    if (pr.stream && resp.ttft !== null && !resp.failed) {
      a['aelio.llm.ttft_ms'] = Math.max(0, Number(resp.ttft - job.startMonoNs) / 1e6);
    }

    let matchSelves: string[] = [];
    if (success && resp.outputs.length) {
      const base = chain.length ? chain[chain.length - 1]! : CHAIN_ROOT;
      const mbase = matchChain.length ? matchChain[matchChain.length - 1]! : CHAIN_ROOT;
      if (route.api === P.CHAT) {
        const selves = resp.outputs.map((o) => chainNext(base, o.hash));
        matchSelves = resp.outputs.map((o) => chainNext(mbase, o.match || o.hash));
        a['aelio.case.chain.self'] = selves[0]!;
        if (selves.length > 1) a['aelio.case.chain.self_alternatives'] = selves;
      } else {
        let prev = base;
        let mprev = mbase;
        for (const o of resp.outputs) {
          prev = chainNext(prev, o.hash);
          mprev = chainNext(mprev, o.match || o.hash);
        }
        matchSelves = [mprev];
        a['aelio.case.chain.self'] = prev;
      }
    }

    env.spans.push({
      trace_id: assign.caseId,
      span_id: spanId,
      parent_span_id: '',
      name: `llm ${route.api}`,
      kind: 3,
      start_ns: startNs,
      end_ns: maxBig(endNs, startNs),
      status,
      status_message: (a['error.type'] as string | undefined) ?? '',
      attributes: a,
    });

    if (success) {
      this.tracker.registerSuccess({ scope: scopeKey, caseId: assign.caseId, fingerprint, chainSelves: matchSelves, responseId: resp.responseId });
      if (this.onTokens && assign.source === 'explicit' && resp.usage) {
        const n = ['input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens'].reduce((t, k) => t + (resp.usage![k] ?? 0), 0);
        if (n) this.onTokens(scope.caseKey!, n);
      }
      for (const [callId, name, msgHash] of resp.toolCalls) {
        const vals = this.toolValues.has(name) ? this.values(name, this.callArgs(contents.get(msgHash), callId)) : null;
        this.tracker.addPending({ caseId: assign.caseId, spanId, callId, name, callMessage: msgHash, startNs: maxBig(endNs, startNs), source: assign.source, confidence: assign.confidence, caseKey: assign.source === 'explicit' ? scope.caseKey : null, workflow: scope.workflow, userHash: scope.userHash, values: vals });
      }
    } else if (resp.failed) {
      this.tracker.registerFailure({ fingerprint, caseId: assign.caseId });
    }
    env.contents = [...contents.values()];
    return env;
  }

  toolSpan(tool: PendingTool, observedEnd: bigint, resultHash: string | null, isError: boolean | null, reason?: string): SpanRecord {
    const a: Attrs = {
      'aelio.span.kind': 'tool',
      'aelio.capture.layer': 'wire',
      'aelio.timing.source': 'reconstructed',
      'aelio.case.id': tool.caseId,
      'aelio.case.source': tool.source,
      'aelio.case.confidence': tool.confidence,
      'aelio.capture.partial': false,
      'aelio.tool.name': tool.name,
      'aelio.tool.call_id': tool.callId,
      'aelio.tool.call.message': tool.callMessage,
      'aelio.tool.requested_by': tool.spanId,
    };
    if (tool.caseKey) a['aelio.case.key'] = tool.caseKey;
    if (tool.userHash) a['aelio.user.hash'] = tool.userHash;
    if (tool.values) a['aelio.tool.values'] = tool.values;
    let status: 'UNSET' | 'ERROR' = 'UNSET';
    if (resultHash !== null) {
      a['aelio.tool.result.status'] = 'observed';
      a['aelio.tool.result.message'] = resultHash;
      if (typeof isError === 'boolean') {
        a['aelio.tool.result.is_error'] = isError;
        if (isError) {
          status = 'ERROR';
          a['error.type'] = 'tool_result_error';
        }
      }
    } else {
      a['aelio.tool.result.status'] = 'not_observed';
      a['aelio.tool.result.reason'] = reason || 'ttl_expired';
    }
    this.workflowAttrs(a, tool.name, tool.workflow, status === 'ERROR', resultHash !== null);
    return {
      trace_id: tool.caseId,
      span_id: newSpanId(),
      parent_span_id: '',
      name: `tool ${tool.name}`,
      kind: 1,
      start_ns: tool.startNs,
      end_ns: maxBig(observedEnd, tool.startNs),
      status,
      status_message: (a['error.type'] as string | undefined) ?? '',
      attributes: a,
    };
  }

  recordStep(job: StepJob): Envelope {
    const scope = job.scope;
    let assign: Assignment;
    let caseKey: string | null = null;
    if (scope.caseKey) {
      assign = { caseId: explicitCaseId(scope.caseKey, this.environment, this.serviceName), source: 'explicit', confidence: 1 };
      caseKey = scope.caseKey;
    } else {
      // A step joins the case of the first span recorded inside it; a step with none starts its own case.
      const inner = this.tracker.takeStepCase(job.spanId);
      [assign, caseKey] = inner ?? [{ caseId: newTraceId(), source: 'new', confidence: 1 }, null];
    }
    if (scope.stepParent) this.tracker.noteStepCase(scope.stepParent, assign, caseKey);
    const a: Attrs = {
      'aelio.span.kind': job.kind,
      'aelio.capture.layer': 'manual',
      'aelio.timing.source': 'measured',
      'aelio.case.id': assign.caseId,
      'aelio.case.source': assign.source,
      'aelio.case.confidence': assign.confidence,
      'aelio.capture.partial': false,
    };
    if (caseKey && assign.source === 'explicit') a['aelio.case.key'] = caseKey;
    if (scope.sessionId) a['aelio.session.id'] = scope.sessionId;
    if (scope.userHash) a['aelio.user.hash'] = scope.userHash;
    if (job.kind === 'tool') {
      a['aelio.tool.name'] = job.name;
      if (job.callId) a['aelio.tool.call_id'] = job.callId;
      if (job.requestedBy) a['aelio.tool.requested_by'] = job.requestedBy;
    } else a['aelio.step.name'] = job.name;
    if (scope.stepParent) a['aelio.step.parent'] = scope.stepParent;
    if (job.chargeUsd !== undefined && job.chargeUsd !== null) a['aelio.step.charge_usd'] = job.chargeUsd;
    if (job.kind === 'tool') {
      const vals = this.values(job.name, job.values);
      if (vals) a['aelio.tool.values'] = vals;
      const g = job.gate;
      if (g) {
        a['aelio.gate.decision'] = g.decision;
        a['aelio.gate.policy_version'] = g.policy_version;
        a['aelio.gate.latency_us'] = g.latency_us;
        a['aelio.gate.violations'] = canonicalize(g.violations);
        if (g.rule_id) a['aelio.gate.rule_id'] = g.rule_id;
        if (g.unscoped) a['aelio.gate.unscoped'] = true;
      }
    }
    let status: 'UNSET' | 'ERROR' = 'UNSET';
    if (job.errorType !== null) {
      status = 'ERROR';
      a['error.type'] = job.errorType;
    }
    this.workflowAttrs(a, job.kind === 'tool' ? job.name : null, scope.workflow, status === 'ERROR');
    const dur = job.endMonoNs > job.startMonoNs ? job.endMonoNs - job.startMonoNs : 0n;
    return {
      seq: job.seq,
      contents: [],
      spans: [{
        trace_id: assign.caseId,
        span_id: job.spanId,
        parent_span_id: '',
        name: `${job.kind} ${job.name}`,
        kind: 1,
        start_ns: job.startWallNs,
        end_ns: job.startWallNs + dur,
        status,
        status_message: (a['error.type'] as string | undefined) ?? '',
        attributes: a,
      }],
    };
  }

  expired(tools: [PendingTool, string][], nowWallNs: bigint, seq: number): Envelope {
    return { seq, spans: tools.map(([t, reason]) => this.toolSpan(t, nowWallNs, null, null, reason)), contents: [] };
  }
}

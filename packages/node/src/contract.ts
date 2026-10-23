// Shared executable contract, synced from contracts/ by scripts/sync_contract.py and bundled at build time.
import fieldsJson from './contract/fields.json' with { type: 'json' };
import policyJson from './contract/default-v1.json' with { type: 'json' };

export interface FieldSpec {
  type: string;
  required?: boolean;
  reserved?: boolean;
  enum?: string;
  const?: unknown;
  min?: number;
  max?: number;
  /** Allowed only on spans of this aelio.capture.layer; `required` applies only there. */
  layer?: string;
  /** Required on spans of this layer, optional on the others. */
  required_on?: string;
  /** Name of a pattern in `patterns` the string value must match. */
  pattern?: string;
}

export interface Fields {
  schema_version: string;
  patterns: Record<string, string>;
  forbidden_prefixes: string[];
  enums: Record<string, string[]>;
  resource: Record<string, FieldSpec>;
  span_common: Record<string, FieldSpec>;
  llm: Record<string, FieldSpec>;
  tool: Record<string, FieldSpec>;
  content: { event_name: string; attributes: Record<string, FieldSpec> };
  stats_counters: string[];
}

export interface PolicyRule {
  name: string;
  marker: string;
  pattern: string;
  prefilter?: string;
  flags?: string;
  validator?: string;
  prefix_group?: boolean;
}

export interface Policy {
  policy: string;
  failure_marker: string;
  sensitive_keys: string[];
  sensitive_key_replacement: string;
  rules: PolicyRule[];
  examples: { input: string; output: string }[];
  negative_examples: string[];
}

export const FIELDS = fieldsJson as unknown as Fields;
export const POLICY = policyJson as unknown as Policy;
export const SCHEMA_VERSION = FIELDS.schema_version;

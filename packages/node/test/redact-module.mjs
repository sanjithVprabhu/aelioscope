// Worker-loadable custom redactor used by integration tests (synchronous string -> string).
export function redact(text) {
  return text.replaceAll('bob', '[NAME]');
}

export function boom(text) {
  throw new Error(`cannot redact ${text}`);
}

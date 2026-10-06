// Incremental Server-Sent Events parser tolerant of arbitrary chunk boundaries.

export interface SSEEvent {
  event: string;
  data: string;
  ts: bigint;
}

export class SSEParser {
  private decoder = new TextDecoder('utf-8', { fatal: false, ignoreBOM: true });
  private buf = '';
  private event = '';
  private data: string[] = [];
  private hasData = false;
  private pendingCr = false;

  feed(chunk: Uint8Array, ts: bigint): SSEEvent[] {
    return this.consume(this.decoder.decode(chunk, { stream: true }), ts);
  }

  /** Flush decoder. An unterminated trailing event is discarded per the SSE spec. */
  close(ts: bigint): SSEEvent[] {
    this.consume(this.decoder.decode(), ts);
    return [];
  }

  private consume(text: string, ts: bigint): SSEEvent[] {
    const events: SSEEvent[] = [];
    if (this.pendingCr && text.startsWith('\n')) text = text.slice(1);
    this.pendingCr = false;
    this.buf += text;
    for (;;) {
      const n = this.buf.indexOf('\n');
      const r = this.buf.indexOf('\r');
      if (n < 0 && r < 0) break;
      let line: string;
      if (r >= 0 && (n < 0 || r < n)) {
        line = this.buf.slice(0, r);
        let skip = 1;
        if (r + 1 < this.buf.length) skip = this.buf[r + 1] === '\n' ? 2 : 1;
        else this.pendingCr = true;
        this.buf = this.buf.slice(r + skip);
      } else {
        line = this.buf.slice(0, n);
        this.buf = this.buf.slice(n + 1);
      }
      const ev = this.line(line, ts);
      if (ev) events.push(ev);
    }
    return events;
  }

  private line(line: string, ts: bigint): SSEEvent | null {
    if (line === '') {
      if (!this.hasData) {
        this.event = '';
        return null;
      }
      const ev = { event: this.event || 'message', data: this.data.join('\n'), ts };
      this.event = '';
      this.data = [];
      this.hasData = false;
      return ev;
    }
    if (line.startsWith(':')) return null;
    const idx = line.indexOf(':');
    const name = idx < 0 ? line : line.slice(0, idx);
    let value = idx < 0 ? '' : line.slice(idx + 1);
    if (idx >= 0 && value.startsWith(' ')) value = value.slice(1);
    if (name === 'data') {
      this.data.push(value);
      this.hasData = true;
    } else if (name === 'event') {
      this.event = value;
    }
    return null;
  }
}

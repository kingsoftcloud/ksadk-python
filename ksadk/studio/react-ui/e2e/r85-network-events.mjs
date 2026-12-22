// Replay the original RuntimeEvent sequence using the session SSE envelope.
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';

export function sessionEvents(input) {
  const path = join(dirname(input), 'full-canonical.json');
  return JSON.parse(readFileSync(path, 'utf8')).map(event => ({
    ...event, family: 'runtime', session_id: 's',
  }));
}

export function sseFrame(event) {
  return `id: ${event.seq}\ndata: ${JSON.stringify(event)}\n\n`;
}

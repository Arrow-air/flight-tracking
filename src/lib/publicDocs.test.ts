import { describe, expect, it } from 'vitest';

// The docs the app serves next to itself (public/ is copied into dist/ as is):
// /agents.md is docs/agents.md, and /llms.txt points at it and at docs/keys.md.
// node:fs is imported by name so the app's typecheck needs no Node types.
const nodeFs = 'node:fs';
const fs = (await import(/* @vite-ignore */ nodeFs)) as {
  readFileSync(p: URL, encoding: 'utf8'): string;
};
const read = (path: string) => fs.readFileSync(new URL(`../../${path}`, import.meta.url), 'utf8');

describe('docs served by the app', () => {
  it('public/agents.md is docs/agents.md, word for word', () => {
    expect(read('public/agents.md')).toBe(read('docs/agents.md'));
  });

  it('llms.txt names the site and links both docs and the tool', () => {
    const llms = read('public/llms.txt');
    expect(llms.startsWith('# Arrow flight logs\n\n> ')).toBe(true);
    expect(llms).toContain('(https://flights.arrowair.com/agents.md)');
    expect(llms).toContain('(https://github.com/Arrow-air/flight-tracking/blob/main/docs/keys.md)');
    expect(llms).toContain('(https://raw.githubusercontent.com/Arrow-air/flight-tracking/main/tools/arrow_flights.py)');
  });

  it('agents.md keeps the ground rules an agent needs', () => {
    const agents = read('docs/agents.md');
    for (const words of ['A person makes the key and scopes it', 'The key is a secret',
      'Download links are secrets for 10 minutes', 'key_list_logs', 'key_download_urls', 'key_log_params',
      '500 logs per', '100 ids per', '400 MB per log', 'key_update_flight', 'Change only what your person asked',
      'append_notes']) {
      expect(agents).toContain(words);
    }
  });
});

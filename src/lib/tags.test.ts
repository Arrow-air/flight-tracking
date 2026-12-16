import { beforeEach, describe, expect, it, vi } from 'vitest';

// supabase mock: every query records its calls; tags.select answers from
// `known`, inserts and deletes answer with `next`.
interface Canned {
  data: unknown;
  error: { code?: string; message?: string } | null;
}

const state: {
  known: Record<string, string>;
  calls: unknown[][];
  linkError: Canned['error'];
  deleteError: Canned['error'];
} = { known: {}, calls: [], linkError: null, deleteError: null };

function query(table: string) {
  const q: Record<string, unknown> = {};
  let op = 'select';
  let name = '';
  const record = (m: string) => (...args: unknown[]) => {
    state.calls.push([table, m, ...args]);
    if (m === 'eq' && args[0] === 'name') name = String(args[1]);
    if (m === 'insert' || m === 'delete') op = m;
    return q;
  };
  for (const m of ['select', 'eq', 'in', 'insert', 'delete']) q[m] = record(m);
  q.maybeSingle = () => {
    state.calls.push([table, 'maybeSingle']);
    if (table === 'tags' && op === 'insert') {
      return Promise.resolve({ data: { id: `new-${name || 'tag'}`, name }, error: null });
    }
    return Promise.resolve({ data: state.known[name] ? { id: state.known[name] } : null, error: null });
  };
  q.then = (ok: (v: Canned) => unknown, bad?: (e: unknown) => unknown) =>
    Promise.resolve<Canned>({
      data: null,
      error: op === 'delete' ? state.deleteError : op === 'insert' ? state.linkError : null,
    }).then(ok, bad);
  return q;
}

vi.mock('./supabase', () => ({ supabase: { from: (table: string) => query(table) } }));

// insertRow (db.ts) for a new tag: answers with the new row
vi.mock('./db', async (importOriginal) => {
  const real = await importOriginal<typeof import('./db')>();
  return {
    ...real,
    insertRow: vi.fn(async (table: string, values: Record<string, unknown>) => {
      state.calls.push([table, 'insertRow', values]);
      return { id: `new-${String(values.name)}`, name: values.name };
    }),
  };
});

import { linkTag, parseTagNames, setFlightTags, tagChanges } from './tags';

beforeEach(() => {
  state.known = {};
  state.calls = [];
  state.linkError = null;
  state.deleteError = null;
});

describe('parseTagNames', () => {
  it('splits on commas, trims, lowercases, drops empties and repeats', () => {
    expect(parseTagNames(' Auto, endurance,, AUTO ,longshot ')).toEqual(['auto', 'endurance', 'longshot']);
    expect(parseTagNames('')).toEqual([]);
    expect(parseTagNames(' , ')).toEqual([]);
  });
});

describe('tagChanges', () => {
  const current = [
    { tag_id: 't-auto', tags: { name: 'auto' } },
    { tag_id: 't-legacy', tags: { name: 'Legacy' } },
  ];
  it('links what is new, unlinks what is gone, names in any case', () => {
    expect(tagChanges(['auto', 'crash'], current)).toEqual({ add: ['crash'], remove: ['t-legacy'] });
    expect(tagChanges(['legacy', 'auto'], current)).toEqual({ add: [], remove: [] });
    expect(tagChanges([], current)).toEqual({ add: [], remove: ['t-auto', 't-legacy'] });
    expect(tagChanges(['x'], [])).toEqual({ add: ['x'], remove: [] });
  });
});

describe('linkTag and setFlightTags', () => {
  it('links an existing tag without making it again', async () => {
    state.known = { auto: 't-auto' };
    await linkTag('f1', 'auto');
    expect(state.calls).toContainEqual(['flight_tags', 'insert', { flight_id: 'f1', tag_id: 't-auto' }]);
    expect(state.calls.some((c) => c[1] === 'insertRow')).toBe(false);
  });

  it('makes a new tag, then links it', async () => {
    await linkTag('f1', 'crash');
    expect(state.calls).toContainEqual(['tags', 'insertRow', { name: 'crash' }]);
    expect(state.calls).toContainEqual(['flight_tags', 'insert', { flight_id: 'f1', tag_id: 'new-crash' }]);
  });

  it('already linked is fine; another refusal is an error', async () => {
    state.known = { auto: 't-auto' };
    state.linkError = { code: '23505', message: 'duplicate' };
    await expect(linkTag('f1', 'auto')).resolves.toBeUndefined();
    state.linkError = { code: '42501', message: 'permission denied' };
    await expect(linkTag('f1', 'auto')).rejects.toThrow(/tag "auto": permission denied/);
  });

  it('setFlightTags unlinks the dropped ones in one delete, then links the new', async () => {
    state.known = { crash: 't-crash' };
    await setFlightTags('f1', ['auto', 'crash'], [
      { tag_id: 't-auto', tags: { name: 'auto' } },
      { tag_id: 't-old', tags: { name: 'old' } },
    ]);
    expect(state.calls).toContainEqual(['flight_tags', 'eq', 'flight_id', 'f1']);
    expect(state.calls).toContainEqual(['flight_tags', 'in', 'tag_id', ['t-old']]);
    expect(state.calls).toContainEqual(['flight_tags', 'insert', { flight_id: 'f1', tag_id: 't-crash' }]);
    expect(state.calls.filter((c) => c[1] === 'insert')).toHaveLength(1);
  });

  it('nothing to change: no writes', async () => {
    await setFlightTags('f1', ['auto'], [{ tag_id: 't-auto', tags: { name: 'auto' } }]);
    expect(state.calls.filter((c) => c[1] === 'insert' || c[1] === 'delete')).toEqual([]);
  });

  it('a refused unlink is an error', async () => {
    state.deleteError = { code: '42501', message: 'permission denied' };
    await expect(setFlightTags('f1', [], [{ tag_id: 't-auto', tags: { name: 'auto' } }])).rejects.toThrow(
      /remove tags: permission denied/,
    );
  });
});

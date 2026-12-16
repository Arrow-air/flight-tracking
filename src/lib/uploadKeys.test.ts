import { beforeEach, describe, expect, it, vi } from 'vitest';

// supabase mock: a chainable, thenable query builder plus rpc, both answering
// with whatever the test put in `next`.
interface Canned {
  data: unknown;
  error: { code?: string; message?: string; details?: string | null } | null;
}

const state: { next: Canned; calls: Record<string, unknown[][]> } = {
  next: { data: null, error: null },
  calls: {},
};

function builder() {
  const b: Record<string, unknown> = {};
  for (const m of ['select', 'eq', 'order']) {
    b[m] = (...args: unknown[]) => {
      (state.calls[m] ??= []).push(args);
      return b;
    };
  }
  b.then = (ok: (v: Canned) => unknown, bad?: (e: unknown) => unknown) =>
    Promise.resolve(state.next).then(ok, bad);
  return b;
}

vi.mock('./supabase', () => ({
  supabase: {
    from: (table: string) => {
      (state.calls.from ??= []).push([table]);
      return builder();
    },
    rpc: (fn: string, args: unknown) => {
      (state.calls.rpc ??= []).push([fn, args]);
      return Promise.resolve(state.next);
    },
  },
}));

import {
  activeKeyCount,
  createUploadKey,
  expiresAtFor,
  KEY_COLUMNS,
  KEYS_GUIDE_URL,
  keyStatus,
  listAllKeys,
  listMyKeys,
  revokeUploadKey,
  SCOPE_LABELS,
  scopesFrom,
  scopeText,
} from './uploadKeys';

beforeEach(() => {
  state.next = { data: null, error: null };
  state.calls = {};
});

describe('expiresAtFor', () => {
  const now = new Date('2026-12-11T12:00:00Z');
  it('90 days', () => {
    expect(expiresAtFor('90d', now)).toBe('2027-03-11T12:00:00.000Z');
  });
  it('1 year', () => {
    expect(expiresAtFor('1y', now)).toBe('2027-12-11T12:00:00.000Z');
  });
  it('never is null (the database stores no expiry)', () => {
    expect(expiresAtFor('never', now)).toBeNull();
  });
});

describe('keyStatus', () => {
  const now = Date.parse('2026-12-11T12:00:00Z');
  it('active without expiry or before it', () => {
    expect(keyStatus({ revoked_at: null, expires_at: null }, now)).toBe('active');
    expect(keyStatus({ revoked_at: null, expires_at: '2027-01-01T00:00:00Z' }, now)).toBe('active');
  });
  it('expired at or after expires_at', () => {
    expect(keyStatus({ revoked_at: null, expires_at: '2026-12-11T12:00:00Z' }, now)).toBe('expired');
  });
  it('revoked wins over expired', () => {
    expect(
      keyStatus({ revoked_at: '2026-12-01T00:00:00Z', expires_at: '2026-12-02T00:00:00Z' }, now),
    ).toBe('revoked');
  });
  it('counts active keys only', () => {
    expect(
      activeKeyCount(
        [
          { revoked_at: null, expires_at: null },
          { revoked_at: '2026-12-01T00:00:00Z', expires_at: null },
          { revoked_at: null, expires_at: '2026-12-01T00:00:00Z' },
        ],
        now,
      ),
    ).toBe(1);
  });
});

describe('listing never asks for the hash', () => {
  it('KEY_COLUMNS leaves out secret_hash and *', () => {
    expect(KEY_COLUMNS).not.toMatch(/secret_hash|\*/);
  });

  it('KEY_COLUMNS has the scopes', () => {
    expect(KEY_COLUMNS.split(', ')).toContain('scopes');
  });

  it('listMyKeys: own rows (admins would see everyone\'s), named columns', async () => {
    state.next = { data: [{ id: 'k1' }], error: null };
    expect(await listMyKeys('u1')).toEqual([{ id: 'k1' }]);
    expect(state.calls.from).toEqual([['upload_keys']]);
    expect(state.calls.select).toEqual([[KEY_COLUMNS]]);
    expect(state.calls.eq).toEqual([['user_id', 'u1']]);
  });

  it('listAllKeys embeds the owner name, still no hash', async () => {
    state.next = { data: [], error: null };
    await listAllKeys();
    const sel = state.calls.select[0][0] as string;
    expect(sel).toContain('user_profiles(name)');
    expect(sel).not.toMatch(/secret_hash|\*/);
  });
});

describe('createUploadKey', () => {
  it('trims the name and sends the expiry (null for never); upload by default', async () => {
    state.next = {
      data: { id: 'k1', key: 'aft_x', name: 'Barn MacBook', prefix: 'aft_x', scopes: ['upload'], created_at: '', expires_at: null },
      error: null,
    };
    const made = await createUploadKey('  Barn MacBook ', 'never');
    expect(made.key).toBe('aft_x');
    expect(state.calls.rpc).toEqual([
      ['create_upload_key', { p_name: 'Barn MacBook', p_expires_at: null, p_scopes: ['upload'] }],
    ]);
  });

  it('sends the scopes ticked', async () => {
    state.next = {
      data: { id: 'k2', key: 'aft_y', name: 'Zeynep tuning', prefix: 'aft_y', scopes: ['download'], created_at: '', expires_at: null },
      error: null,
    };
    await createUploadKey('Zeynep tuning', 'never', ['download']);
    expect((state.calls.rpc[0][1] as { p_scopes: string[] }).p_scopes).toEqual(['download']);
  });

  it('refuses a key that may do nothing, without calling the database', async () => {
    await expect(createUploadKey('nothing', '1y', [])).rejects.toThrow(
      /Upload logs, Download logs and Edit flight details/,
    );
    expect(state.calls.rpc).toBeUndefined();
  });

  it('sends edit with the others (v3.0)', async () => {
    state.next = {
      data: { id: 'k3', key: 'aft_z', name: 'Erick PC agent', prefix: 'aft_z', scopes: ['upload', 'edit'], created_at: '', expires_at: null },
      error: null,
    };
    await createUploadKey('Erick PC agent', '1y', ['upload', 'edit']);
    expect((state.calls.rpc[0][1] as { p_scopes: string[] }).p_scopes).toEqual(['upload', 'edit']);
  });

  it('refuses an empty or long name without calling the database', async () => {
    await expect(createUploadKey('   ', '1y')).rejects.toThrow(/1 to 60 characters/);
    await expect(createUploadKey('x'.repeat(61), '1y')).rejects.toThrow(/1 to 60 characters/);
    expect(state.calls.rpc).toBeUndefined();
  });

  it('surfaces the database refusal (20-key limit)', async () => {
    state.next = {
      data: null,
      error: { code: 'P0001', message: 'you already have 20 active upload keys; revoke one first' },
    };
    await expect(createUploadKey('one more', '1y')).rejects.toThrow(/20 active upload keys/);
  });

  it('an answer without a key is an error, never a silent success', async () => {
    state.next = { data: null, error: null };
    await expect(createUploadKey('x', '90d')).rejects.toThrow(/no key came back/);
  });
});

describe('scopes', () => {
  it('scopesFrom: upload first', () => {
    expect(scopesFrom({ upload: true, download: false })).toEqual(['upload']);
    expect(scopesFrom({ upload: true, download: true })).toEqual(['upload', 'download']);
    expect(scopesFrom({ upload: false, download: true })).toEqual(['download']);
    expect(scopesFrom({ upload: false, download: false })).toEqual([]);
  });

  it('scopesFrom: edit last, alone or with the others', () => {
    expect(scopesFrom({ upload: false, download: false, edit: true })).toEqual(['edit']);
    expect(scopesFrom({ upload: true, download: true, edit: true })).toEqual(['upload', 'download', 'edit']);
    expect(scopesFrom({ upload: true, download: false, edit: true })).toEqual(['upload', 'edit']);
  });

  it('the edit scope is labelled the way the profile page ticks it', () => {
    expect(SCOPE_LABELS.edit).toBe('Edit flight details');
  });

  it('scopeText: a key without scopes uploads', () => {
    expect(scopeText(['upload', 'download', 'edit'])).toBe('upload, download, edit');
    expect(scopeText(['upload', 'download'])).toBe('upload, download');
    expect(scopeText(['download'])).toBe('download');
    expect(scopeText(undefined)).toBe('upload');
    expect(scopeText([])).toBe('upload');
  });

  it('the guide link is the pilots\' doc on main', () => {
    expect(KEYS_GUIDE_URL).toBe('https://github.com/Arrow-air/flight-tracking/blob/main/docs/keys.md');
  });
});

describe('revokeUploadKey', () => {
  it('calls revoke_upload_key with the id', async () => {
    state.next = { data: { id: 'k1', revoked_at: '2026-12-11T12:00:00Z' }, error: null };
    const r = await revokeUploadKey('k1');
    expect(r.revoked_at).toBe('2026-12-11T12:00:00Z');
    expect(state.calls.rpc).toEqual([['revoke_upload_key', { p_id: 'k1' }]]);
  });

  it('a refusal throws', async () => {
    state.next = { data: null, error: { code: 'P0002', message: 'no upload key with that id is yours to revoke' } };
    await expect(revokeUploadKey('k2')).rejects.toThrow(/yours to revoke/);
  });
});

/**
 * Keys (v2.6 upload keys, supabase/migrations/20261211130000_v26_upload_keys.sql;
 * v2.9 scopes, 20261211150000_v29_download_keys.sql; v3.0 edit,
 * 20261215220000_v30_edit_keys.sql): what a card reader, a companion
 * computer, a script or an agent uploads or downloads logs with, or sets a
 * flight's details with, made and revoked on the profile page, all of them
 * listed for admins.
 *
 * A key never signs in. It works only through the key_* database functions,
 * each one step done as its owner, and the storage tokens those hand out are
 * good for one file. Its scopes say which functions take it, in any mix:
 * upload (add logs), download (list and pull logs), edit (title, notes, tags
 * and pilot of flights the owner can edit). This page only makes, lists and
 * revokes keys:
 *  - create_upload_key returns the key once; the database keeps its sha256.
 *  - Listing names its columns: secret_hash isn't readable by any signed-in
 *    role, so select('*') on upload_keys is refused.
 *  - revoke_upload_key: the owner, or an admin for anyone's.
 */
import { friendlyDbError, selectRows } from './db';
import { supabase } from './supabase';

/** What a key may do. Keys from before v2.9 are ['upload']. */
export type KeyScope = 'upload' | 'download' | 'edit';

export interface UploadKey {
  id: string;
  user_id: string;
  name: string;
  /** The key's first 12 characters, to tell keys apart. */
  prefix: string;
  scopes: KeyScope[];
  created_at: string;
  last_used_at: string | null;
  /** null: never expires */
  expires_at: string | null;
  revoked_at: string | null;
  /** Admin listing only: the owner's profile. */
  user_profiles?: { name: string | null } | null;
}

/** create_upload_key's answer, the key itself included (shown once). */
export interface NewUploadKey {
  id: string;
  key: string;
  name: string;
  prefix: string;
  scopes: KeyScope[];
  created_at: string;
  expires_at: string | null;
}

/** Every column but secret_hash. */
export const KEY_COLUMNS =
  'id, user_id, name, prefix, scopes, created_at, last_used_at, expires_at, revoked_at';

/** The how-to for pilots (docs/keys.md); docs/agents.md for scripts and agents. */
export const KEYS_GUIDE_URL = 'https://github.com/Arrow-air/flight-tracking/blob/main/docs/keys.md';

export const SCOPE_LABELS: Record<KeyScope, string> = {
  upload: 'Upload logs',
  download: 'Download logs',
  edit: 'Edit flight details',
};

/** The scopes ticked, in the database's order: upload, download, edit (pure). */
export function scopesFrom(choice: { upload: boolean; download: boolean; edit?: boolean }): KeyScope[] {
  const out: KeyScope[] = [];
  if (choice.upload) out.push('upload');
  if (choice.download) out.push('download');
  if (choice.edit) out.push('edit');
  return out;
}

/** 'upload', 'download, edit' and so on; a key without scopes (a database
 *  from before v2.9) uploads (pure). */
export function scopeText(scopes: readonly KeyScope[] | null | undefined): string {
  return (scopes?.length ? scopes : ['upload']).join(', ');
}

/** The database refuses a 21st active key. */
export const MAX_ACTIVE_KEYS = 20;
export const KEY_NAME_MAX = 60;

export type KeyExpiry = '90d' | '1y' | 'never';

export const EXPIRY_OPTIONS: { label: string; value: KeyExpiry }[] = [
  { label: '90 days', value: '90d' },
  { label: '1 year', value: '1y' },
  { label: 'Never', value: 'never' },
];

const DAY_MS = 24 * 60 * 60 * 1000;

/** The expires_at to ask for; null for a key that never expires (pure). */
export function expiresAtFor(choice: KeyExpiry, now: Date = new Date()): string | null {
  if (choice === 'never') return null;
  if (choice === '90d') return new Date(now.getTime() + 90 * DAY_MS).toISOString();
  const d = new Date(now.getTime());
  d.setUTCFullYear(d.getUTCFullYear() + 1);
  return d.toISOString();
}

export type KeyStatus = 'active' | 'expired' | 'revoked';

/** Revoked wins over expired (pure). */
export function keyStatus(
  k: Pick<UploadKey, 'revoked_at' | 'expires_at'>,
  now: number = Date.now(),
): KeyStatus {
  if (k.revoked_at) return 'revoked';
  if (k.expires_at && Date.parse(k.expires_at) <= now) return 'expired';
  return 'active';
}

export function activeKeyCount(
  keys: readonly Pick<UploadKey, 'revoked_at' | 'expires_at'>[],
  now: number = Date.now(),
): number {
  return keys.filter((k) => keyStatus(k, now) === 'active').length;
}

/** The signed-in person's own keys, newest first. RLS shows admins everyone's,
 *  hence the owner filter. */
export function listMyKeys(userId: string): Promise<UploadKey[]> {
  return selectRows<UploadKey[]>(
    supabase
      .from('upload_keys')
      .select(KEY_COLUMNS)
      .eq('user_id', userId)
      .order('created_at', { ascending: false }),
    'load upload keys',
  );
}

/** Everyone's keys with the owner's name (admins; others get their own). */
export function listAllKeys(): Promise<UploadKey[]> {
  return selectRows<UploadKey[]>(
    supabase
      .from('upload_keys')
      .select(`${KEY_COLUMNS}, user_profiles(name)`)
      .order('created_at', { ascending: false }),
    'load upload keys',
  );
}

export async function createUploadKey(
  name: string,
  expiry: KeyExpiry,
  scopes: KeyScope[] = ['upload'],
): Promise<NewUploadKey> {
  const trimmed = name.trim();
  if (!trimmed || trimmed.length > KEY_NAME_MAX) {
    throw new Error(`Give the key a name of 1 to ${KEY_NAME_MAX} characters.`);
  }
  if (!scopes.length) {
    throw new Error('Tick at least one of Upload logs, Download logs and Edit flight details.');
  }
  const { data, error } = await supabase.rpc('create_upload_key', {
    p_name: trimmed,
    p_expires_at: expiresAtFor(expiry),
    p_scopes: scopes,
  });
  if (error) throw friendlyDbError('create upload key', error);
  const made = data as NewUploadKey | null;
  if (!made?.key) throw new Error('create upload key: no key came back. Nothing was made.');
  return made;
}

export async function revokeUploadKey(id: string): Promise<{ id: string; revoked_at: string }> {
  const { data, error } = await supabase.rpc('revoke_upload_key', { p_id: id });
  if (error) throw friendlyDbError('revoke upload key', error);
  return data as { id: string; revoked_at: string };
}

/**
 * Upload keys (v2.6, supabase/migrations/20261211130000_v26_upload_keys.sql):
 * what a card reader or a companion computer uploads logs with, made and
 * revoked on the profile page, all of them listed for admins.
 *
 * A key never signs in. It works only through the key_* database functions,
 * each one upload step done as its owner, and the storage tokens those hand
 * out are good for one file. This page only makes, lists and revokes keys:
 *  - create_upload_key returns the key once; the database keeps its sha256.
 *  - Listing names its columns: secret_hash isn't readable by any signed-in
 *    role, so select('*') on upload_keys is refused.
 *  - revoke_upload_key: the owner, or an admin for anyone's.
 */
import { friendlyDbError, selectRows } from './db';
import { supabase } from './supabase';

export interface UploadKey {
  id: string;
  user_id: string;
  name: string;
  /** The key's first 12 characters, to tell keys apart. */
  prefix: string;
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
  created_at: string;
  expires_at: string | null;
}

/** Every column but secret_hash. */
export const KEY_COLUMNS =
  'id, user_id, name, prefix, created_at, last_used_at, expires_at, revoked_at';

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

export async function createUploadKey(name: string, expiry: KeyExpiry): Promise<NewUploadKey> {
  const trimmed = name.trim();
  if (!trimmed || trimmed.length > KEY_NAME_MAX) {
    throw new Error(`Give the key a name of 1 to ${KEY_NAME_MAX} characters.`);
  }
  const { data, error } = await supabase.rpc('create_upload_key', {
    p_name: trimmed,
    p_expires_at: expiresAtFor(expiry),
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

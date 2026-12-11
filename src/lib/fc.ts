/**
 * Flight controller IDs (v2.5, migration 20261211120000). The ID is the three
 * hex words of the board line a log starts with (binlog.ts parseBoardLine),
 * stored uppercased with single spaces on aircraft.fc_uid, one aircraft per
 * flight controller. A log whose ID matches an aircraft files itself there on
 * upload; nothing links an ID to an aircraft unless someone ticks the box on
 * the upload page or saves it on the aircraft page.
 *
 * Pure helpers, unit-tested in fc.test.ts.
 */
import { parseBoardLine } from './binlog';

/** The stored form; the migration's check constraint uses the same pattern. */
export const FC_UID_PATTERN = /^[0-9A-F]{8} [0-9A-F]{8} [0-9A-F]{8}$/;

export const FC_UID_EXAMPLE = '003D004A 33335101 31313837';

export interface FcAircraft {
  id: string;
  serial: string;
  name: string | null;
  fc_uid?: string | null;
}

/** 'Quiver 3 (Q-0003)', or just the serial when the aircraft has no name
 *  (same as the parser's warning text). */
export function aircraftLabel(a: Pick<FcAircraft, 'serial' | 'name'>): string {
  return a.name ? `${a.name} (${a.serial})` : a.serial;
}

/**
 * What someone typed or pasted → the stored form, or null if it isn't an ID.
 * Takes any case and spacing, and a whole board line too (people copy it
 * from a log viewer).
 */
export function normalizeFcUid(input: string): string | null {
  const words = input.trim().split(/\s+/).filter(Boolean);
  if (words.length === 4) return parseBoardLine(words.join(' '))?.fcUid ?? null;
  const uid = words.join(' ').toUpperCase();
  return FC_UID_PATTERN.test(uid) ? uid : null;
}

/** aircraft.fc_uid → aircraft (the unique index allows one per ID). */
export function aircraftByFc<A extends FcAircraft>(aircraft: A[]): Map<string, A> {
  const m = new Map<string, A>();
  for (const a of aircraft) if (a.fc_uid) m.set(a.fc_uid, a);
  return m;
}

export interface FileTarget<A extends FcAircraft = FcAircraft> {
  /** Where the file will be filed; null when it needs the batch pick and
   *  there is none yet, or when it's blocked. */
  aircraft: A | null;
  /** 'fc': its flight controller is linked to that aircraft; 'batch': it
   *  didn't match, so it takes the batch's aircraft. */
  via: 'fc' | 'batch';
  /** Why the file can't go anywhere: its flight controller is linked to an
   *  aircraft this user can't upload to. Shown per file; the file is skipped. */
  blocked: string | null;
}

/** Where one file goes (BulkUpload's per-file "Aircraft" column). */
export function fileTarget<A extends FcAircraft>(
  fcUid: string | null,
  byFc: Map<string, A>,
  canWrite: (aircraftId: string) => boolean,
  batch: A | null,
): FileTarget<A> {
  const matched = fcUid ? byFc.get(fcUid) : undefined;
  if (matched) {
    if (canWrite(matched.id)) return { aircraft: matched, via: 'fc', blocked: null };
    return {
      aircraft: null,
      via: 'fc',
      blocked: `Its flight controller is linked to ${aircraftLabel(matched)}, which you can't upload to.`,
    };
  }
  return { aircraft: batch, via: 'batch', blocked: null };
}

export type LinkOffer<A extends FcAircraft = FcAircraft> =
  | { kind: 'link'; fcUid: string; aircraft: A }
  | { kind: 'several'; count: number }
  | null;

/**
 * Whether to offer "Link flight controller <uid> to <aircraft>": the files
 * that take the batch pick carry exactly one flight controller no aircraft
 * has, and the batch aircraft has none yet. Several unknown ones can't all go
 * on one aircraft, so then nothing is offered and the page says why.
 */
export function linkOffer<A extends FcAircraft>(
  unmatchedFcUids: (string | null)[],
  byFc: Map<string, unknown>,
  batch: A | null,
): LinkOffer<A> {
  if (!batch || batch.fc_uid) return null;
  const unknown = new Set(unmatchedFcUids.filter((u): u is string => !!u && !byFc.has(u)));
  if (unknown.size === 1) return { kind: 'link', fcUid: [...unknown][0], aircraft: batch };
  if (unknown.size > 1) return { kind: 'several', count: unknown.size };
  return null;
}

/** One session_id per aircraft in a batch (flights.session_id groups a day's
 *  flights of one airframe). */
export function sessionIds(newId: () => string = () => crypto.randomUUID()) {
  const ids = new Map<string, string>();
  return (aircraftId: string): string => {
    let id = ids.get(aircraftId);
    if (!id) {
      id = newId();
      ids.set(aircraftId, id);
    }
    return id;
  };
}

/**
 * The aircraft-page message for a unique violation on aircraft.fc_uid, or
 * null when `err` is something else. `holder` is the aircraft that has it.
 */
export function fcTakenMessage(err: unknown, holder: Pick<FcAircraft, 'serial'> | null): string | null {
  const msg = err instanceof Error ? err.message : String(err);
  if (!/duplicate/i.test(msg) || !/fc_uid/.test(msg)) return null;
  return holder ? `Already linked to ${holder.serial}.` : 'Already linked to another aircraft.';
}

import { describe, expect, it } from 'vitest';
import {
  FC_UID_PATTERN,
  aircraftByFc,
  aircraftLabel,
  fcTakenMessage,
  fileTarget,
  linkOffer,
  normalizeFcUid,
  sessionIds,
  type FcAircraft,
} from './fc';

// v2.5: the upload page's per-file decisions and the aircraft page's checks.
const U1 = '003D004A 33335101 31313837';
const U2 = '00470043 33335105 33313737';
const U3 = '11111111 22222222 33333333';

const mine: FcAircraft = { id: 'a1', serial: 'Q-0001', name: 'Quiver 1', fc_uid: U1 };
const theirs: FcAircraft = { id: 'a2', serial: 'Q-0002', name: null, fc_uid: U2 };
const bare: FcAircraft = { id: 'a3', serial: 'Q-0003', name: 'Quiver 3', fc_uid: null };
const fleet = [mine, theirs, bare];
const byFc = aircraftByFc(fleet);
const writable = new Set(['a1', 'a3']);
const canWrite = (id: string) => writable.has(id);

describe('normalizeFcUid', () => {
  it('stores three uppercase words with single spaces', () => {
    expect(normalizeFcUid(U1)).toBe(U1);
    expect(normalizeFcUid('  003d004a   33335101\t31313837 ')).toBe(U1);
  });

  it('takes a whole board line', () => {
    expect(normalizeFcUid('Pixhawk6C-arrow 00470043 33335105 33313737')).toBe(U2);
  });

  it.each(['', '003D004A 33335101', '003D004A 33335101 3131383Z', '003D004A33335101 31313837',
    'Pixhawk6C 003D004A 33335101 31313837 extra'])('rejects %j', (s) => {
    expect(normalizeFcUid(s)).toBeNull();
  });

  it('matches the migration check constraint', () => {
    expect(FC_UID_PATTERN.source).toBe('^[0-9A-F]{8} [0-9A-F]{8} [0-9A-F]{8}$');
  });
});

describe('fileTarget', () => {
  it('files a matched log under its aircraft, whatever the batch pick', () => {
    expect(fileTarget(U1, byFc, canWrite, bare)).toEqual({ aircraft: mine, via: 'fc', blocked: null });
  });

  it('skips a log whose flight controller is on an aircraft the user cannot write', () => {
    const t = fileTarget(U2, byFc, canWrite, bare);
    expect(t.aircraft).toBeNull();
    expect(t.blocked).toBe("Its flight controller is linked to Q-0002, which you can't upload to.");
  });

  it('gives unmatched and board-less logs the batch pick (or nothing yet)', () => {
    expect(fileTarget(U3, byFc, canWrite, bare)).toEqual({ aircraft: bare, via: 'batch', blocked: null });
    expect(fileTarget(null, byFc, canWrite, bare)).toEqual({ aircraft: bare, via: 'batch', blocked: null });
    expect(fileTarget(U3, byFc, canWrite, null)).toEqual({ aircraft: null, via: 'batch', blocked: null });
  });
});

describe('linkOffer', () => {
  it('offers to link the one unknown flight controller to a batch aircraft without one', () => {
    expect(linkOffer([U3, null, U3], byFc, bare)).toEqual({ kind: 'link', fcUid: U3, aircraft: bare });
  });

  it('offers nothing when the batch aircraft already has a flight controller', () => {
    expect(linkOffer([U3], byFc, mine)).toBeNull();
  });

  it('offers nothing without a batch aircraft or an unknown flight controller', () => {
    expect(linkOffer([U3], byFc, null)).toBeNull();
    expect(linkOffer([null, null], byFc, bare)).toBeNull();
    // a known one never counts (it would have matched)
    expect(linkOffer([U1], byFc, bare)).toBeNull();
  });

  it('says how many when there are several unknown ones', () => {
    expect(linkOffer([U3, '44444444 55555555 66666666', U3], byFc, bare)).toEqual({
      kind: 'several',
      count: 2,
    });
  });
});

describe('sessionIds', () => {
  it('gives each aircraft one session id per batch', () => {
    let n = 0;
    const sessionFor = sessionIds(() => `s${++n}`);
    expect([sessionFor('a1'), sessionFor('a3'), sessionFor('a1'), sessionFor('a3')]).toEqual([
      's1',
      's2',
      's1',
      's2',
    ]);
  });
});

describe('aircraftLabel / fcTakenMessage', () => {
  it('labels like the parser does', () => {
    expect(aircraftLabel(mine)).toBe('Quiver 1 (Q-0001)');
    expect(aircraftLabel(theirs)).toBe('Q-0002');
  });

  it('turns the unique violation into "already linked to <serial>"', () => {
    // what db.ts friendlyDbError makes of PostgREST's 23505
    const dup = new Error(
      'update aircraft: duplicate — a record with this unique value already exists. ' +
        `(Key (fc_uid)=(${U2}) already exists.)`,
    );
    expect(fcTakenMessage(dup, theirs)).toBe('Already linked to Q-0002.');
    expect(fcTakenMessage(dup, null)).toBe('Already linked to another aircraft.');
    expect(fcTakenMessage(new Error('update aircraft: permission denied'), theirs)).toBeNull();
    expect(
      fcTakenMessage(new Error('duplicate — (Key (serial)=(Q-0002) already exists.)'), theirs),
    ).toBeNull();
  });
});

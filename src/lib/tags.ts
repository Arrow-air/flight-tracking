/**
 * Flight tags as people type them, on Quick Log and the flight page's Edit
 * form: comma-separated names, trimmed and lowercased, each once. A tag
 * nobody has used yet is made (RLS "create tags": by the person signed in);
 * a flight's tags are its rows in flight_tags (RLS: whoever can write the
 * flight). Keys set the same tags with key_update_flight (v3.0,
 * supabase/migrations/20261215220000_v30_edit_keys.sql).
 */
import { friendlyDbError, insertRow, type Tag } from './db';
import { supabase } from './supabase';

/** A flight's tag as the flight query embeds it: flight_tags(tag_id, tags(name)). */
export interface FlightTagLink {
  tag_id: string;
  tags: { name: string } | null;
}

/** 'Auto, endurance,, AUTO' -> ['auto', 'endurance'] (pure). */
export function parseTagNames(text: string): string[] {
  const out: string[] = [];
  for (const part of text.split(',')) {
    const name = part.trim().toLowerCase();
    if (name && !out.includes(name)) out.push(name);
  }
  return out;
}

/** The names to link and the tag ids to unlink so a flight's tags become
 *  `wanted`. A tag already on the flight counts in any case (pure). */
export function tagChanges(
  wanted: readonly string[],
  current: readonly FlightTagLink[],
): { add: string[]; remove: string[] } {
  const have = current.map((c) => ({ id: c.tag_id, name: (c.tags?.name ?? '').toLowerCase() }));
  return {
    add: wanted.filter((w) => !have.some((h) => h.name === w)),
    remove: have.filter((h) => !wanted.includes(h.name)).map((h) => h.id),
  };
}

/** Put a tag on a flight by name, making the tag first if it's new. Already
 *  linked is fine. */
export async function linkTag(flightId: string, name: string): Promise<void> {
  const { data: existing } = await supabase.from('tags').select('id').eq('name', name).maybeSingle();
  let tagId = (existing as Tag | null)?.id;
  if (!tagId) {
    const created = await insertRow<Tag>('tags', { name }, `create tag "${name}"`);
    tagId = created.id;
  }
  const { error } = await supabase.from('flight_tags').insert({ flight_id: flightId, tag_id: tagId });
  if (error && error.code !== '23505') {
    throw new Error(`tag "${name}": ${error.message}`);
  }
}

/** Make a flight's tags exactly `wanted`: unlink the others, link the new. */
export async function setFlightTags(
  flightId: string,
  wanted: readonly string[],
  current: readonly FlightTagLink[],
): Promise<void> {
  const { add, remove } = tagChanges(wanted, current);
  if (remove.length) {
    const { error } = await supabase
      .from('flight_tags')
      .delete()
      .eq('flight_id', flightId)
      .in('tag_id', remove);
    if (error) throw friendlyDbError('remove tags', error);
  }
  for (const name of add) await linkTag(flightId, name);
}

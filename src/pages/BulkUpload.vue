<script setup lang="ts">
/**
 * /upload — bulk-dump intake: drop a whole day's .BIN files, set batch
 * defaults once (aircraft / pilot / site), and every file becomes a flight
 * stub timed from the log's own GPS clock (fallback: file mtime) with the
 * log queued for the parser. Near-zero typing; details editable later on
 * each flight card. Stubs of one aircraft share a session_id (the "day"
 * grouping).
 *
 * v2.5: each file goes to the aircraft its flight controller is linked to
 * (aircraft.fc_uid, matched on the log's board line), so the batch's aircraft
 * pick only covers files that didn't match. A match on an aircraft this user
 * can't upload to is skipped with a message, never sent to fail. A flight
 * controller no aircraft has is only linked when the user leaves the
 * "Link flight controller" box ticked.
 */
import { computed, onMounted, ref, watch } from 'vue';
import AppShell from '../components/AppShell.vue';
import AppBadge from '../components/ui/AppBadge.vue';
import AppButton from '../components/ui/AppButton.vue';
import AppInput from '../components/ui/AppInput.vue';
import AppTable from '../components/ui/AppTable.vue';
import type { TableColumn } from '../components/ui/AppTable.vue';
import AlertBanner from '../components/AlertBanner.vue';
import { auth, isAdmin, userId } from '../lib/auth';
import {
  insertRow,
  selectRows,
  updateRow,
  type Aircraft,
  type Flight,
  type Profile,
  type Site,
} from '../lib/db';
import { supabase } from '../lib/supabase';
import { extractLogInfo, sha256Hex } from '../lib/binlog';
import { uploadFlightLog, findLogByChecksum, DuplicateLogError } from '../lib/logs';
import {
  aircraftByFc,
  aircraftLabel,
  fcTakenMessage,
  fileTarget,
  linkOffer,
  sessionIds,
  type FileTarget,
} from '../lib/fc';
import { fmtBytes, fmtDateTime } from '../lib/format';

type ItemState =
  | 'hashing'
  | 'queued'
  | 'creating'
  | 'uploading'
  | 'done'
  | 'duplicate'
  | 'skipped'
  | 'failed';

interface Item {
  file: File;
  state: ItemState;
  checksum: string | null;
  startTime: Date | null;
  timeSource: 'gps' | 'mtime' | null;
  /** From the log's board line; null when its head has none. */
  fcUid: string | null;
  /** Where its flight stub was created (set once filed). */
  filed: FileTarget<Aircraft> | null;
  flightId: string | null;
  message: string;
}

const aircraft = ref<Aircraft[]>([]);
const sites = ref<Site[]>([]);
const profiles = ref<Profile[]>([]);
const error = ref('');
const loading = ref(true);

// P7: `title` is the optional SHARED title applied to every flight stub in
// the batch; blank keeps the per-file "Bulk dump · <filename>" default.
const defaults = ref({
  aircraft_id: '',
  pilot_id: '',
  site_id: '',
  title: '',
  gps_private: true,
});

const items = ref<Item[]>([]);
const running = ref(false);
const dragOver = ref(false);

const writableAircraft = computed(() =>
  isAdmin.value ? aircraft.value : aircraft.value.filter((a) => auth.operatorOf.includes(a.id)),
);
const writableIds = computed(() => new Set(writableAircraft.value.map((a) => a.id)));

// Matching uses every aircraft (fleet-visible), not only writable ones, so a
// log from someone else's aircraft is recognised and skipped instead of being
// filed under the batch pick.
const byFc = computed(() => aircraftByFc(aircraft.value));
const batchAircraft = computed(
  () => aircraft.value.find((a) => a.id === defaults.value.aircraft_id) ?? null,
);

function targetOf(item: Item): FileTarget<Aircraft> {
  return fileTarget(item.fcUid, byFc.value, (id) => writableIds.value.has(id), batchAircraft.value);
}

/** Still to be filed by the next "Create" (a failed one is retried). */
function isPending(item: Item): boolean {
  return item.state === 'queued' || item.state === 'failed';
}

const pending = computed(() => items.value.filter(isPending));
const unmatched = computed(() => pending.value.filter((i) => targetOf(i).via === 'batch'));
const runnableCount = computed(() => pending.value.filter((i) => !targetOf(i).blocked).length);
/** The batch's aircraft pick is needed only for files that didn't match. */
const needsBatchAircraft = computed(() => unmatched.value.length > 0);

const offer = computed(() =>
  linkOffer(unmatched.value.map((i) => i.fcUid), byFc.value, batchAircraft.value),
);
// "on by default": ticked again whenever the offer changes
const linkFc = ref(true);
watch(
  () => (offer.value?.kind === 'link' ? `${offer.value.fcUid}|${offer.value.aircraft.id}` : ''),
  () => {
    linkFc.value = true;
  },
);

async function loadAircraft() {
  aircraft.value = await selectRows<Aircraft[]>(
    supabase.from('aircraft').select('*, aircraft_types(name)').order('serial'),
    'load aircraft',
  );
}

onMounted(async () => {
  try {
    [, sites.value, profiles.value] = await Promise.all([
      loadAircraft(),
      // F2: sites dropdown is scoped server-side by RLS (own + public +
      // admin) — no operator edge exists on sites in the schema.
      selectRows<Site[]>(supabase.from('sites').select('*').order('name'), 'load sites'),
      selectRows<Profile[]>(
        supabase.from('user_profiles').select('id,name,roles,gps_default_private').order('name'),
        'load pilots',
      ),
    ]);
    defaults.value.pilot_id = userId.value ?? '';
    defaults.value.gps_private = auth.profile?.gps_default_private ?? true;
    if (writableAircraft.value.length === 1) {
      defaults.value.aircraft_id = writableAircraft.value[0].id;
    }
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
});

function addFiles(list: FileList | File[] | null) {
  if (!list) return;
  for (const f of Array.from(list)) {
    if (!/\.bin$/i.test(f.name)) continue;
    if (items.value.some((i) => i.file.name === f.name && i.file.size === f.size)) continue;
    items.value.push({
      file: f,
      state: 'hashing',
      checksum: null,
      startTime: null,
      timeSource: null,
      fcUid: null,
      filed: null,
      flightId: null,
      message: '',
    });
    // F1: screen for duplicates (sha256 + checksum lookup) BEFORE any
    // flight stub is created — grab the reactive proxy just pushed.
    void screenItem(items.value[items.value.length - 1]);
  }
}

/**
 * F1 pre-upload dedupe: dupes get flagged/skipped before processAll runs.
 * Then the log head: start time, and the flight controller that decides
 * which aircraft the file goes to, both known before anything is created.
 */
async function screenItem(item: Item) {
  try {
    item.checksum = await sha256Hex(item.file);
    const staged = items.value.find((o) => o !== item && o.checksum === item.checksum);
    if (staged) {
      item.state = 'duplicate';
      item.message = `Same content as ${staged.file.name} — will be skipped.`;
      return;
    }
    const existing = await findLogByChecksum(item.checksum);
    if (existing) {
      item.state = 'duplicate';
      item.flightId = existing.flight_id;
      item.message = 'Already uploaded — will be skipped.';
      return;
    }
  } catch {
    // best-effort pre-check: the unique checksum index still catches dupes
  }
  const info = await extractLogInfo(item.file);
  item.startTime = info.time;
  item.timeSource = info.source;
  item.fcUid = info.fcUid;
  item.state = 'queued';
}

function onDrop(ev: DragEvent) {
  dragOver.value = false;
  addFiles(ev.dataTransfer?.files ?? null);
}

function onPick(ev: Event) {
  addFiles((ev.target as HTMLInputElement).files);
}

/** The ticked "Link flight controller" box: set aircraft.fc_uid first. */
async function linkFlightController(fcUid: string, target: Aircraft): Promise<boolean> {
  try {
    const row = await updateRow<Aircraft>(
      'aircraft',
      target.id,
      { fc_uid: fcUid },
      `link flight controller ${fcUid} to ${target.serial}`,
    );
    target.fc_uid = row.fc_uid ?? fcUid;
    return true;
  } catch (e) {
    // Most likely linked elsewhere meanwhile: reload so every file shows
    // where it would go now, and upload nothing until they look again.
    await loadAircraft().catch(() => undefined);
    const holder = byFc.value.get(fcUid) ?? null;
    const taken = fcTakenMessage(e, holder);
    error.value = taken
      ? `Flight controller ${fcUid}: ${taken} Nothing was uploaded; check where each file goes now.`
      : e instanceof Error
        ? e.message
        : String(e);
    return false;
  }
}

async function processAll() {
  error.value = '';
  if (needsBatchAircraft.value && !defaults.value.aircraft_id) {
    error.value = 'Pick an aircraft for the files no flight controller matches.';
    return;
  }
  running.value = true;
  try {
    const o = offer.value;
    if (o?.kind === 'link' && linkFc.value && !(await linkFlightController(o.fcUid, o.aircraft))) {
      return;
    }
    const sessionFor = sessionIds();
    for (const item of items.value) {
      if (!isPending(item)) continue;
      const target = targetOf(item);
      if (target.blocked) {
        item.state = 'skipped';
        item.message = `${target.blocked} Skipped.`;
        continue;
      }
      if (!target.aircraft) {
        item.state = 'failed';
        item.message = 'Pick an aircraft for the batch first.';
        continue;
      }
      try {
        const time = item.startTime ?? new Date(item.file.lastModified);
        item.state = 'creating';
        const flight = await insertRow<Flight>('flights', {
          aircraft_id: target.aircraft.id,
          pilot_id: defaults.value.pilot_id || null,
          site_id: defaults.value.site_id || null,
          started_at: time.toISOString(),
          // P7: shared batch title when set (same trim-or-fallback semantics
          // as QuickLog's title insert); blank = the per-file default.
          title: defaults.value.title.trim() || `Bulk dump · ${item.file.name}`,
          session_id: sessionFor(target.aircraft.id),
          gps_private: defaults.value.gps_private,
        }, `create flight stub for ${item.file.name}`);
        item.flightId = flight.id;
        item.filed = target;

        item.state = 'uploading';
        await uploadFlightLog(flight.id, item.file, item.checksum ?? undefined);
        item.state = 'done';
        item.message = 'Flight stub created, log queued for parsing.';
      } catch (e) {
        if (e instanceof DuplicateLogError) {
          item.state = 'duplicate';
          item.message = e.message;
        } else {
          item.state = 'failed';
          item.message = e instanceof Error ? e.message : String(e);
        }
      }
    }
  } finally {
    running.value = false;
  }
}

const columns: TableColumn[] = [
  { key: 'name', label: 'File', mono: true },
  { key: 'size', label: 'Size', width: '90px', align: 'right', mono: true },
  { key: 'time', label: 'Start time', width: '190px', mono: true },
  { key: 'aircraft', label: 'Aircraft', width: '200px' },
  { key: 'state', label: 'Status', width: '130px' },
  { key: 'message', label: 'Detail' },
];

interface AircraftCell {
  label: string;
  how: string;
}

/** The Aircraft cell: where the file goes (or went), and why. */
function aircraftCell(i: Item): AircraftCell {
  if (i.state === 'hashing') return { label: '…', how: '' };
  if (i.state === 'duplicate') return { label: '—', how: '' };
  const t = i.filed ?? (isPending(i) || i.state === 'skipped' ? targetOf(i) : null);
  if (!t) return { label: '—', how: '' };
  if (t.blocked) return { label: '—', how: 'not yours' };
  if (!t.aircraft) return { label: '—', how: 'pick an aircraft above' };
  return {
    label: aircraftLabel(t.aircraft),
    how: t.via === 'fc' ? 'matched by flight controller' : 'batch pick',
  };
}

function blockedNote(i: Item): string | null {
  const why = targetOf(i).blocked;
  return why ? `${why} It will be skipped.` : null;
}

const rows = computed(() =>
  items.value.map((i, idx) => ({
    id: idx,
    name: i.file.name,
    size: fmtBytes(i.file.size),
    time: i.startTime
      ? `${fmtDateTime(i.startTime.toISOString())}${i.timeSource === 'mtime' ? ' (mtime)' : ''}`
      : '—',
    aircraft: aircraftCell(i),
    fcUid: i.fcUid,
    state: i.state,
    message: i.message || (isPending(i) ? blockedNote(i) : null) || '—',
    flightId: i.flightId,
  })),
);

const stateVariant: Record<ItemState, 'neutral' | 'info' | 'warning' | 'success' | 'danger'> = {
  hashing: 'info',
  queued: 'neutral',
  creating: 'info',
  uploading: 'warning',
  done: 'success',
  duplicate: 'warning',
  skipped: 'warning',
  failed: 'danger',
};

const doneCount = computed(() => items.value.filter((i) => i.state === 'done').length);
const hashingCount = computed(() => items.value.filter((i) => i.state === 'hashing').length);
</script>

<template>
  <AppShell :crumbs="[{ label: 'Flights', to: '/flights' }, { label: 'Bulk upload' }]">
    <div class="page-header">
      <h1>Bulk upload</h1>
      <p class="page-header__description">
        End of the day? Drop every log at once. Each file becomes a flight
        stub timed from the log itself, under the aircraft its flight
        controller is linked to — add details later if you want.
      </p>
    </div>

    <AlertBanner v-if="error" kind="error" :message="error" />
    <AlertBanner
      v-if="!loading && writableAircraft.length === 0"
      kind="warning"
      message="You are not assigned as operator of any aircraft — batch creation would be rejected. Ask a manufacturer/admin for an assignment."
    />
    <AlertBanner
      v-if="doneCount > 0 && !running"
      kind="success"
      :message="`${doneCount} flight stub${doneCount === 1 ? '' : 's'} created — logs are queued for the parser. See Log status.`"
    />

    <h2>Batch defaults</h2>
    <div class="bulk-defaults">
      <AppInput
        v-model="defaults.aircraft_id"
        as="select"
        label="Aircraft"
        :required="needsBatchAircraft"
        hint="For files no flight controller matches"
        data-test="bulk-aircraft"
        :options="[
          { label: 'Select aircraft…', value: '' },
          ...writableAircraft.map((a) => ({
            label: `${a.name || a.serial} (${a.serial})`,
            value: a.id,
          })),
        ]"
      />
      <AppInput
        v-model="defaults.pilot_id"
        as="select"
        label="Pilot"
        :options="[{ label: '—', value: '' }, ...profiles.map((p) => ({ label: p.name ?? p.id, value: p.id }))]"
      />
      <AppInput
        v-model="defaults.site_id"
        as="select"
        label="Site"
        :options="[{ label: '—', value: '' }, ...sites.map((s) => ({ label: s.name, value: s.id }))]"
      />
      <AppInput
        v-model="defaults.title"
        label="Title (applied to every flight)"
        placeholder="blank = “Bulk dump · <filename>”"
        data-test="bulk-title"
      />
      <AppInput v-model="defaults.gps_private" as="checkbox" label="GPS private" />
    </div>

    <div
      class="dropzone"
      :class="{ 'is-over': dragOver }"
      data-test="dropzone"
      @dragover.prevent="dragOver = true"
      @dragleave="dragOver = false"
      @drop.prevent="onDrop"
    >
      <p class="dropzone__title">Drop .BIN files here</p>
      <p class="dropzone__sub">or</p>
      <label class="dropzone__pick">
        Browse…
        <input type="file" multiple accept=".bin,.BIN" @change="onPick" />
      </label>
    </div>

    <div v-if="items.length" class="bulk-actions">
      <span class="mono-label">{{ items.length }} file(s) staged</span>
      <div class="bulk-actions__go">
        <AppInput
          v-if="offer?.kind === 'link'"
          v-model="linkFc"
          as="checkbox"
          :label="`Link flight controller ${offer.fcUid} to ${aircraftLabel(offer.aircraft)}`"
          :disabled="running"
          data-test="link-fc"
        />
        <p v-else-if="offer?.kind === 'several'" class="bulk-actions__note" data-test="link-fc-several">
          These files come from {{ offer.count }} flight controllers no aircraft has, so none
          gets linked. Link one on its aircraft page.
        </p>
        <AppButton
          :disabled="
            running ||
            hashingCount > 0 ||
            runnableCount === 0 ||
            (needsBatchAircraft && !defaults.aircraft_id)
          "
          data-test="start-bulk"
          @click="processAll"
        >
          {{
            running
              ? 'Processing…'
              : hashingCount > 0
                ? 'Checking for duplicates…'
                : `Create ${runnableCount} flight stub(s)`
          }}
        </AppButton>
      </div>
    </div>

    <AppTable v-if="items.length" :columns="columns" :rows="rows" row-key="id">
      <template #cell-aircraft="{ row, value }">
        <span
          class="bulk-aircraft"
          :title="row.fcUid ? `Flight controller ${row.fcUid}` : 'No board line in this log'"
        >
          <span>{{ (value as AircraftCell).label }}</span>
          <span v-if="(value as AircraftCell).how" class="bulk-aircraft__how">
            {{ (value as AircraftCell).how }}
          </span>
        </span>
      </template>
      <template #cell-state="{ value }">
        <AppBadge :variant="stateVariant[value as ItemState]" square dot>{{ value }}</AppBadge>
      </template>
      <template #cell-message="{ row, value }">
        <router-link v-if="row.flightId" :to="`/flights/${row.flightId}`">open flight</router-link>
        <template v-if="row.flightId"> · </template>{{ value }}
      </template>
    </AppTable>
  </AppShell>
</template>

<style scoped>
.bulk-defaults {
  display: grid;
  grid-template-columns: 2fr 1fr 1fr 1.6fr auto;
  gap: 1rem;
  align-items: end;
  margin-bottom: 1.25rem;
}

@media (max-width: 900px) {
  .bulk-defaults {
    grid-template-columns: 1fr;
  }
}

.dropzone {
  border: 2px dashed var(--docs-border, #d0d9f3);
  background: var(--docs-bg-subtle, #f7f8fa);
  padding: 2.25rem 1.5rem;
  text-align: center;
  margin-bottom: 1.25rem;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.dropzone.is-over {
  border-color: var(--docs-primary);
  background: var(--docs-primary-light, rgba(8, 67, 191, 0.08));
}

.dropzone__title {
  font-family: var(--font-mono);
  font-size: 14px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: var(--docs-primary);
  margin: 0;
}

.dropzone__sub {
  margin: 0.4rem 0;
  color: var(--docs-text-muted);
  font-size: 12px;
}

.dropzone__pick {
  display: inline-block;
  cursor: pointer;
  font-family: var(--font-mono);
  font-size: 12px;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--docs-primary);
  border: 1px solid var(--docs-primary);
  padding: 0.4rem 0.9rem;
  background: var(--docs-bg);
}

.dropzone__pick input {
  display: none;
}

.bulk-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 1rem;
  margin-bottom: 1rem;
}

.bulk-actions__go {
  display: flex;
  align-items: center;
  gap: 1.25rem;
  flex-wrap: wrap;
  justify-content: flex-end;
}

.bulk-actions__note {
  margin: 0;
  max-width: 34rem;
  font-size: 13px;
  color: var(--status-warning-text, #92400e);
}

.bulk-aircraft {
  display: flex;
  flex-direction: column;
  gap: 0.1rem;
}

.bulk-aircraft__how {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--docs-text-muted);
}
</style>

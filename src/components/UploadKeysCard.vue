<script setup lang="ts">
/**
 * Keys on /profile (v2.6 upload keys, v2.9 scopes, v3.0 edit): make a key
 * for a card reader, a companion computer, a script or an agent, see your
 * keys, revoke one. The key is shown once, right after it's made; the
 * database only keeps its hash. What a key can do is decided in the database
 * (src/lib/uploadKeys.ts): with Upload logs, add logs as you to aircraft you
 * can write; with Download logs, read logs the way you can signed in; with
 * Edit flight details, set the title, notes, tags and pilot of flights you
 * can edit. It never signs in. docs/keys.md (the link here) says how to use
 * one.
 */
import { computed, onMounted, onUnmounted, ref } from 'vue';
import AlertBanner from './AlertBanner.vue';
import AppBadge from './ui/AppBadge.vue';
import AppButton from './ui/AppButton.vue';
import AppCard from './ui/AppCard.vue';
import AppInput from './ui/AppInput.vue';
import AppTable from './ui/AppTable.vue';
import ConfirmDialog from './ui/ConfirmDialog.vue';
import type { TableColumn } from './ui/AppTable.vue';
import { userId } from '../lib/auth';
import { fmtDate, fmtDateTime } from '../lib/format';
import {
  EXPIRY_OPTIONS,
  KEYS_GUIDE_URL,
  KEY_NAME_MAX,
  MAX_ACTIVE_KEYS,
  activeKeyCount,
  createUploadKey,
  keyStatus,
  listMyKeys,
  revokeUploadKey,
  scopeText,
  scopesFrom,
  type KeyExpiry,
  type NewUploadKey,
  type UploadKey,
} from '../lib/uploadKeys';

const keys = ref<UploadKey[]>([]);
const loading = ref(true);
const error = ref('');

const name = ref('');
const expiry = ref<KeyExpiry>('1y');
const canUpload = ref(true);
const canDownload = ref(false);
const canEdit = ref(false);
const scopes = computed(() =>
  scopesFrom({ upload: canUpload.value, download: canDownload.value, edit: canEdit.value }),
);
const creating = ref(false);
/** The key just made: on screen until dismissed, never again. */
const fresh = ref<NewUploadKey | null>(null);
const copied = ref(false);
let copyTimer: ReturnType<typeof setTimeout> | null = null;

const revoking = ref<UploadKey | null>(null);
const revokeBusy = ref(false);

const active = computed(() => activeKeyCount(keys.value));
const atLimit = computed(() => active.value >= MAX_ACTIVE_KEYS);

async function load() {
  if (!userId.value) return;
  keys.value = await listMyKeys(userId.value);
}

onMounted(async () => {
  try {
    await load();
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
});

onUnmounted(() => {
  if (copyTimer) clearTimeout(copyTimer);
});

async function create() {
  error.value = '';
  creating.value = true;
  try {
    fresh.value = await createUploadKey(name.value, expiry.value, scopes.value);
    copied.value = false;
    name.value = '';
    await load();
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    creating.value = false;
  }
}

async function copyKey() {
  if (!fresh.value) return;
  try {
    await navigator.clipboard.writeText(fresh.value.key);
    copied.value = true;
    if (copyTimer) clearTimeout(copyTimer);
    copyTimer = setTimeout(() => (copied.value = false), 2000);
  } catch {
    error.value = 'Clipboard unavailable: select the key and copy it.';
  }
}

async function revoke() {
  const k = revoking.value;
  if (!k) return;
  error.value = '';
  revokeBusy.value = true;
  try {
    await revokeUploadKey(k.id);
    if (fresh.value?.id === k.id) fresh.value = null;
    await load();
    revoking.value = null;
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
    revoking.value = null;
  } finally {
    revokeBusy.value = false;
  }
}

// The profile page is narrow: the key's prefix sits under its name.
const columns: TableColumn[] = [
  { key: 'name', label: 'Key' },
  { key: 'created', label: 'Created', width: '96px' },
  { key: 'lastUsed', label: 'Last used', width: '118px' },
  { key: 'expires', label: 'Expires', width: '96px' },
  { key: 'status', label: 'Status', width: '104px' },
  { key: 'actions', label: '', width: '76px', align: 'right' },
];

const rows = computed(() =>
  keys.value.map((k) => ({
    id: k.id,
    name: k.name,
    prefix: `${k.prefix}…`,
    scopes: scopeText(k.scopes),
    created: fmtDate(k.created_at),
    lastUsed: k.last_used_at ? fmtDateTime(k.last_used_at) : 'never',
    expires: k.expires_at ? fmtDate(k.expires_at) : 'never',
    status: keyStatus(k),
    revokedAt: k.revoked_at,
    _key: k,
  })),
);

const statusVariant = { active: 'success', expired: 'neutral', revoked: 'danger' } as const;
</script>

<template>
  <AppCard title="Keys" class="keys">
    <div class="keys__body">
      <p class="keys__intro">
        A key lets a card reader, a companion computer, a script or an AI agent
        upload or download logs as you, or fill in a flight's details. It can't
        sign in or change your account.
        <a :href="KEYS_GUIDE_URL" target="_blank" rel="noopener" data-test="keys-guide">How to use a key</a>
      </p>

      <AlertBanner v-if="error" kind="error" :message="error" />

      <div v-if="fresh" class="keys__fresh" data-test="new-key">
        <div class="keys__fresh-note">
          <strong>{{ fresh.name }}</strong> ({{ scopeText(fresh.scopes) }}): copy this key now.
          It won't be shown again.
        </div>
        <div class="keys__fresh-row">
          <code class="keys__secret" data-test="new-key-value">{{ fresh.key }}</code>
          <AppButton size="sm" variant="secondary" data-test="copy-key" @click="copyKey">
            {{ copied ? 'Copied ✓' : 'Copy' }}
          </AppButton>
          <AppButton size="sm" variant="ghost" data-test="dismiss-key" @click="fresh = null">
            Done
          </AppButton>
        </div>
      </div>

      <form class="keys__form" @submit.prevent="create">
        <AppInput
          v-model="name"
          label="Name"
          placeholder="e.g. Barn MacBook card reader"
          :disabled="creating || atLimit"
          data-test="key-name"
        />
        <AppInput
          v-model="expiry"
          as="select"
          label="Expires"
          :options="EXPIRY_OPTIONS"
          :disabled="creating || atLimit"
          data-test="key-expiry"
        />
        <!-- placed on the second row on wide screens; before the button on phones -->
        <div class="keys__scopes">
          <AppInput
            v-model="canUpload"
            as="checkbox"
            label="Upload logs"
            :disabled="creating || atLimit"
            data-test="key-scope-upload"
          />
          <AppInput
            v-model="canDownload"
            as="checkbox"
            label="Download logs"
            :disabled="creating || atLimit"
            data-test="key-scope-download"
          />
          <div class="keys__scope">
            <AppInput
              v-model="canEdit"
              as="checkbox"
              label="Edit flight details"
              :disabled="creating || atLimit"
              data-test="key-scope-edit"
            />
            <span class="keys__hint">title, notes, tags and pilot of flights you can edit</span>
          </div>
        </div>
        <AppButton
          type="submit"
          size="sm"
          :disabled="creating || atLimit || !scopes.length || !name.trim() || name.trim().length > KEY_NAME_MAX"
          data-test="create-key"
        >
          {{ creating ? 'Creating…' : 'Create key' }}
        </AppButton>
      </form>
      <p v-if="atLimit" class="keys__muted">
        You have {{ MAX_ACTIVE_KEYS }} active keys. Revoke one to make another.
      </p>

      <p v-if="loading" class="keys__muted">Loading keys…</p>
      <AppTable
        v-else
        :columns="columns"
        :rows="rows"
        row-key="id"
        empty-text="No keys yet."
        data-test="key-list"
      >
        <template #cell-name="{ row }">
          <span class="keys__name">{{ (row as any).name }}</span>
          <code class="keys__prefix">{{ (row as any).prefix }}</code>
          <span class="keys__can" :data-test="`key-scopes-${(row as any).id}`">{{ (row as any).scopes }}</span>
        </template>
        <template #cell-status="{ row }">
          <AppBadge :variant="statusVariant[(row as any).status as 'active' | 'expired' | 'revoked']" square>
            {{ (row as any).status }}
          </AppBadge>
          <span v-if="(row as any).revokedAt" class="keys__when">
            {{ fmtDate((row as any).revokedAt) }}
          </span>
        </template>
        <template #cell-actions="{ row }">
          <AppButton
            v-if="(row as any).status !== 'revoked'"
            size="sm"
            variant="ghost"
            :data-test="`revoke-${(row as any).id}`"
            @click="revoking = (row as any)._key"
          >
            Revoke
          </AppButton>
        </template>
      </AppTable>
    </div>

    <template #meta>
      <span class="mono-label">{{ active }} of {{ MAX_ACTIVE_KEYS }} active</span>
    </template>

    <ConfirmDialog
      v-if="revoking"
      title="Revoke this key?"
      confirm-label="Revoke key"
      busy-label="Revoking…"
      :busy="revokeBusy"
      @confirm="revoke"
      @cancel="revoking = null"
    >
      <p>
        <strong>{{ revoking.name }}</strong> (<code>{{ revoking.prefix }}…</code>) stops
        working at once. Whatever uses it can't upload, download or edit until it gets a new key.
      </p>
    </ConfirmDialog>
  </AppCard>
</template>

<style scoped>
.keys {
  margin-top: 1.25rem;
}

/* AppCard zeroes paragraph margins in its body; space the parts here */
.keys__body {
  display: flex;
  flex-direction: column;
  gap: 0.85rem;
}

.keys__intro {
  font-size: 14px;
  color: var(--docs-text-secondary, #3d5270);
}

.keys__fresh {
  border: 1px solid #0636a0;
  background: var(--docs-bg-subtle, #f3f6f9);
  padding: 0.75rem;
}

.keys__fresh-note {
  font-size: 14px;
  margin-bottom: 0.5rem;
}

.keys__name {
  display: block;
}

.keys__prefix {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--docs-text-muted);
}

.keys__fresh-row {
  display: flex;
  align-items: center;
  gap: 0.6rem;
  flex-wrap: wrap;
}

.keys__secret {
  font-family: var(--font-mono);
  font-size: 13px;
  background: #fff;
  border: 1px solid var(--docs-border, #e5e7eb);
  padding: 0.3rem 0.5rem;
  user-select: all;
  word-break: break-all;
  flex: 1 1 22rem;
}

.keys__form {
  display: grid;
  grid-template-columns: minmax(12rem, 1fr) 10rem auto;
  align-items: end;
  gap: 0.75rem;
}

/* the scope boxes, on their own row under name and expiry */
.keys__scopes {
  grid-column: 1 / -1;
  grid-row: 2;
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  gap: 0.5rem 1.5rem;
}

.keys__scope {
  display: flex;
  flex-direction: column;
  gap: 0.15rem;
}

.keys__hint {
  font-size: 12px;
  color: var(--docs-text-muted);
  padding-left: 1.6rem;
}

@media (max-width: 640px) {
  .keys__form {
    grid-template-columns: 1fr;
  }

  .keys__scopes {
    grid-row: auto;
  }
}

.keys__can {
  margin-left: 0.5rem;
  font-size: 12px;
  color: var(--docs-text-secondary, #3d5270);
}

.keys__muted {
  font-size: 13px;
  color: var(--docs-text-muted);
}

.keys__when {
  margin-left: 0.4rem;
  font-size: 12px;
  color: var(--docs-text-muted);
}
</style>

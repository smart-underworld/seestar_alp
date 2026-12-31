import { readonly, writable } from "svelte/store";
import type { ScheduleItem } from "../api";

type Drafts = Record<number, ScheduleItem[]>;
const storageKey = "seestar-alp-schedule-drafts";

function restoreDrafts(): Drafts {
  try {
    return JSON.parse(sessionStorage.getItem(storageKey) ?? "{}") ?? {};
  } catch {
    return {};
  }
}

const drafts = writable<Drafts>(restoreDrafts());
export const scheduleDrafts = readonly(drafts);

function updateDraft(device: number, update: (items: ScheduleItem[]) => ScheduleItem[]) {
  drafts.update((current) => {
    const next = { ...current, [device]: update(current[device] ?? []) };
    try {
      sessionStorage.setItem(storageKey, JSON.stringify(next));
    } catch {
      // The in-memory draft still works when browser storage is unavailable.
    }
    return next;
  });
}

export function newDraftItemId(): string {
  // Unlike randomUUID, getRandomValues is available over plain HTTP on a LAN.
  return Array.from(crypto.getRandomValues(new Uint32Array(4)),
    (word) => word.toString(16).padStart(8, "0")).join("");
}

export function addToScheduleDraft(device: number, action: string, params: unknown) {
  const item = { action, params, schedule_item_id: newDraftItemId() };
  updateDraft(device, (items) => [...items, item]);
}

export function replaceScheduleDraft(device: number, items: ScheduleItem[]) {
  updateDraft(device, () => items);
}

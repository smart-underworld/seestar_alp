import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/svelte";
import { get, writable } from "svelte/store";

// Planning.svelte uses fetch() from onMount for its data — mocking that reliably
// in jsdom/onMount context is not supported here. These tests cover the static
// template structure (section cards, controls) which render independently of data.

vi.mock("../lib/stores/deviceStore", () => ({
  activeDevNum: writable<number>(1),
  isConnected: writable<boolean>(false),
  activeDeviceStatus: writable(null),
}));

vi.mock("../lib/api", () => ({
  api: { devices: { schedule: { addItem: vi.fn().mockResolvedValue({}) } } },
}));

// Provide a no-op fetch so the onMount doesn't throw; data-display tests are
// intentionally omitted — they'd require jsdom fetch interception.
vi.stubGlobal("fetch", vi.fn().mockResolvedValue({
  ok: true,
  json: async () => ({ lat: 0, lon: 0, utc_offset: 0, twilight: {}, clear_dark_sky: {} }),
}));

import Planning from "./Planning.svelte";
import { api } from "../lib/api";
import { isConnected } from "../lib/stores/deviceStore";
import { replaceScheduleDraft, scheduleDrafts } from "../lib/stores/scheduleDrafts";
import { push } from "svelte-spa-router";

vi.mock("svelte-spa-router", () => ({ push: vi.fn().mockResolvedValue(undefined) }));

describe("Planning — page structure", () => {
  it("renders the Planning page heading", () => {
    render(Planning);
    expect(screen.getByRole("heading", { name: "Planning" })).toBeInTheDocument();
  });

  it("renders all five section card headings", () => {
    render(Planning);
    expect(screen.getByText("AstroMosaic")).toBeInTheDocument();
    expect(screen.getByText("Twilight Times")).toBeInTheDocument();
    expect(screen.getByText("Clear Dark Sky")).toBeInTheDocument();
    expect(screen.getByText("Astrospheric")).toBeInTheDocument();
    expect(screen.getByText("Clear Outside")).toBeInTheDocument();
  });

  it("renders AstroMosaic search input and model selector", () => {
    render(Planning);
    expect(screen.getByLabelText("Seestar Model")).toBeInTheDocument();
    expect(screen.getByLabelText("Search")).toBeInTheDocument();
  });

  it("renders AstroMosaic grid controls", () => {
    render(Planning);
    expect(screen.getByLabelText("Grid (X × Y)")).toBeInTheDocument();
    expect(screen.getByLabelText("Overlap %")).toBeInTheDocument();
  });

  it("adds a target to the offline draft without writing to the live queue", async () => {
    replaceScheduleDraft(1, []);
    vi.mocked(api.devices.schedule.addItem).mockClear();
    render(Planning);
    await fireEvent.click(screen.getByRole("button", { name: /Send/ }));
    await fireEvent.input(screen.getByLabelText("Target Name"), { target: { value: "S Per" } });
    await fireEvent.input(screen.getByLabelText("Right Ascension"), { target: { value: "02h22m51.7s" } });
    await fireEvent.input(screen.getByLabelText("Declination"), { target: { value: "+58d35m11.4s" } });
    // The scope may reconnect while the draft dialog is open.
    (isConnected as ReturnType<typeof writable<boolean>>).set(true);
    try {
      await fireEvent.click(screen.getByRole("button", { name: "Add to Draft" }));
      expect(get(scheduleDrafts)[1]).toEqual([expect.objectContaining({
        action: "start_mosaic",
        params: expect.objectContaining({ target_name: "S Per", ra_num: 1, dec_num: 1 }),
      })]);
      expect(api.devices.schedule.addItem).not.toHaveBeenCalled();
      expect(push).toHaveBeenCalledWith("/schedule?draft");
    } finally {
      (isConnected as ReturnType<typeof writable<boolean>>).set(false);
      replaceScheduleDraft(1, []);
    }
  });
});

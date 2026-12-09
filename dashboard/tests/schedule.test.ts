import { test } from "node:test";
import assert from "node:assert/strict";
import { parseCallingHours, resolveTimeZone, isWithinCallingHours, describeCallingWindow } from "../src/lib/gpu/schedule.ts";

test("parses common formats", () => {
  assert.deepEqual(parseCallingHours("9:00 AM – 8:00 PM"), { days: [0,1,2,3,4,5,6], startMin: 540, endMin: 1200, allDay: false });
  assert.deepEqual(parseCallingHours("Mon–Fri 9am-5pm")!.days, [1,2,3,4,5]);
  assert.equal(parseCallingHours("Mon-Fri 9-5")!.endMin, 17 * 60);
  assert.equal(parseCallingHours("9-5")!.startMin, 9 * 60);
  assert.equal(parseCallingHours("08:00-21:00")!.endMin, 21 * 60);
  assert.equal(parseCallingHours("10am to 6")!.endMin, 18 * 60);
  assert.equal(parseCallingHours("24/7")!.allDay, true);
  assert.deepEqual(parseCallingHours("weekdays 9am-5pm")!.days, [1,2,3,4,5]);
  assert.deepEqual(parseCallingHours("Fri-Mon 9am-5pm")!.days, [5,6,0,1]);
  assert.equal(parseCallingHours("whenever"), null);
  assert.match(describeCallingWindow("Mon–Fri 9am-5pm"), /9:00 AM – 5:00 PM, Mon, Tue, Wed, Thu, Fri/);
});

test("time zones", () => {
  assert.equal(resolveTimeZone("US Eastern (ET)"), "America/New_York");
  assert.equal(resolveTimeZone("Pacific"), "America/Los_Angeles");
  assert.equal(resolveTimeZone("America/Chicago"), "America/Chicago");
  assert.equal(resolveTimeZone(""), "America/New_York");
});

test("window check", () => {
  // Wed 2026-12-09 14:00 UTC = 09:00 ET
  const at = (iso: string) => new Date(iso);
  assert.equal(isWithinCallingHours("9:00 AM – 8:00 PM", "ET", at("2026-12-09T14:00:00Z")), true);
  assert.equal(isWithinCallingHours("9:00 AM – 8:00 PM", "ET", at("2026-12-09T13:55:00Z")), false);
  assert.equal(isWithinCallingHours("9:00 AM – 8:00 PM", "ET", at("2026-12-09T13:55:00Z"), 10), true);
  assert.equal(isWithinCallingHours("9:00 AM – 8:00 PM", "ET", at("2026-12-10T01:00:00Z")), false);
  // Saturday 15:00 ET, weekdays only
  assert.equal(isWithinCallingHours("Mon-Fri 9am-5pm", "ET", at("2026-12-12T20:00:00Z")), false);
  // Overnight: 6pm-2am, Mon only; Tue 01:00 ET counts
  assert.equal(isWithinCallingHours("Mon 6pm-2am", "ET", at("2026-12-15T06:00:00Z")), true);
  assert.equal(isWithinCallingHours("garbage", "ET", at("2026-12-15T06:00:00Z")), true);
});

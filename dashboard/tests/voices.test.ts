import { test } from "node:test";
import assert from "node:assert/strict";
import { BUILTIN_VOICES, inspectWav, isBuiltinVoice } from "../src/lib/voices.ts";

function wav(seconds: number, rate = 16000): Uint8Array {
  const dataBytes = Math.round(seconds * rate) * 2;
  const buf = new Uint8Array(44 + dataBytes);
  const v = new DataView(buf.buffer);
  const put = (o: number, s: string) => [...s].forEach((c, i) => (buf[o + i] = c.charCodeAt(0)));
  put(0, "RIFF");
  v.setUint32(4, 36 + dataBytes, true);
  put(8, "WAVE");
  put(12, "fmt ");
  v.setUint32(16, 16, true);
  v.setUint16(20, 1, true);
  v.setUint16(22, 1, true);
  v.setUint32(24, rate, true);
  v.setUint32(28, rate * 2, true);
  v.setUint16(32, 2, true);
  v.setUint16(34, 16, true);
  put(36, "data");
  v.setUint32(40, dataBytes, true);
  return buf;
}

test("accepts a 20 s WAV and measures it", () => {
  const info = inspectWav(wav(20));
  assert.equal(info.ok, true);
  if (info.ok) assert.equal(info.durationMs, 20000);
});

test("rejects non-WAV, too short and too long", () => {
  assert.equal(inspectWav(new TextEncoder().encode("ID3 not a wav file at all, just mp3 bytes....")).ok, false);
  assert.equal(inspectWav(wav(1)).ok, false);
  assert.equal(inspectWav(wav(70, 8000)).ok, false);
});

test("built-in voices match the GPU's ids", () => {
  assert.deepEqual(
    BUILTIN_VOICES.map((v) => v.id).sort(),
    ["builtin:benu_v2", "builtin:benu_v3", "builtin:benu_v5", "builtin:original"],
  );
  assert.equal(isBuiltinVoice("builtin:benu_v5"), true);
  assert.equal(isBuiltinVoice("3f2a-uuid"), false);
  assert.equal(isBuiltinVoice(null), false);
});

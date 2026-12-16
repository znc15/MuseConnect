import test from "node:test";
import assert from "node:assert/strict";
import {
  isPasteShortcut, keyMessage, modifierMask, screenPoint, textMessage, SCREEN_HEIGHT, SCREEN_WIDTH,
} from "../src/lib/cdp-screen.ts";

const rect = { left: 20, top: 10, width: 512, height: 384 };

test("maps pointer coordinates onto the fixed 1024x768 viewport", () => {
  assert.deepEqual(screenPoint(20, 10, rect), { x: 0, y: 0 });
  assert.deepEqual(screenPoint(276, 202, rect), { x: 512, y: 384 });
  assert.deepEqual(screenPoint(20 + 512, 10 + 384, rect), { x: SCREEN_WIDTH, y: SCREEN_HEIGHT });
  assert.deepEqual(screenPoint(-40, 900, rect), { x: 0, y: SCREEN_HEIGHT });
  assert.deepEqual(screenPoint(4000, -900, rect), { x: SCREEN_WIDTH, y: 0 });
});

test("maps coordinates onto a custom screencast viewport", () => {
  assert.deepEqual(
    screenPoint(400, 300, { left: 0, top: 0, width: 800, height: 600 }, 1280, 720),
    { x: 640, y: 360 },
  );
  assert.deepEqual(
    screenPoint(800, 600, { left: 0, top: 0, width: 800, height: 600 }, 1280, 720),
    { x: 1280, y: 720 },
  );
  assert.deepEqual(
    screenPoint(-200, 900, { left: 0, top: 0, width: 800, height: 600 }, 1280, 720),
    { x: 0, y: 720 },
  );
});

test("lets the paste shortcut reach the browser instead of the remote page", () => {
  const base = { altKey: false, ctrlKey: false, metaKey: false, shiftKey: false };
  assert.equal(isPasteShortcut({ ...base, ctrlKey: true, key: "v" }), true);
  assert.equal(isPasteShortcut({ ...base, metaKey: true, key: "V" }), true);
  assert.equal(isPasteShortcut({ ...base, ctrlKey: true, altKey: true, key: "v" }), false);
  assert.equal(isPasteShortcut({ ...base, ctrlKey: true, key: "c" }), false);
  assert.equal(isPasteShortcut({ ...base, key: "v" }), false);
});

test("keeps coordinates finite for a collapsed frame", () => {
  const point = screenPoint(12, 34, { left: 0, top: 0, width: 0, height: 0 });
  assert.ok(Number.isFinite(point.x) && Number.isFinite(point.y));
  assert.equal(point.x, SCREEN_WIDTH);
  assert.equal(point.y, SCREEN_HEIGHT);
});

test("packs modifier keys into the CDP bitmask", () => {
  assert.equal(modifierMask({ altKey: false, ctrlKey: false, metaKey: false, shiftKey: false }), 0);
  assert.equal(modifierMask({ altKey: true, ctrlKey: false, metaKey: false, shiftKey: true }), 9);
  assert.equal(modifierMask({ altKey: true, ctrlKey: true, metaKey: true, shiftKey: true }), 15);
});

test("Enter submits with carriage return and virtual key 13", () => {
  const event = { key: "Enter", code: "Enter", keyCode: 13, altKey: false, ctrlKey: false, metaKey: false, shiftKey: false };
  assert.deepEqual(keyMessage(event, "down"), {
    type: "key", action: "down", key: "Enter", code: "Enter",
    windowsVirtualKeyCode: 13, modifiers: 0, text: "\r",
  });
  const up = keyMessage(event, "up");
  assert.equal(up.text, undefined);
  assert.equal(up.action, "up");
});

test("normalizes control keys, printable text and key-up events", () => {
  const base = { altKey: false, ctrlKey: false, metaKey: false, shiftKey: false };
  const backspace = keyMessage({ ...base, key: "Backspace", code: "Backspace" }, "down");
  assert.equal(backspace.windowsVirtualKeyCode, 8);
  assert.equal(backspace.text, undefined);
  assert.equal(keyMessage({ ...base, key: "ArrowLeft", code: "ArrowLeft" }, "down").windowsVirtualKeyCode, 37);
  assert.equal(keyMessage({ ...base, key: "a", code: "KeyA" }, "down").text, "a");
  assert.equal(keyMessage({ ...base, ctrlKey: true, key: "a", code: "KeyA" }, "down").text, undefined);
  assert.equal(keyMessage({ ...base, key: "Tab", code: "Tab" }, "up").text, undefined);
  assert.equal(keyMessage({ ...base, key: "F5", code: "F5", keyCode: 116 }, "down").windowsVirtualKeyCode, 116);
  assert.equal(keyMessage({ ...base, key: "Dead" }, "down"), undefined);
  assert.equal(keyMessage({ ...base, key: "中", isComposing: true }, "down"), undefined);
});

test("sends text for IME, paste and verification codes", () => {
  assert.deepEqual(textMessage("验证码 1234"), { type: "text", text: "验证码 1234" });
  assert.deepEqual(textMessage("x".repeat(2048)), { type: "text", text: "x".repeat(2048) });
  assert.equal(textMessage(""), undefined);
  assert.equal(textMessage("x".repeat(2049)), undefined);
  assert.equal(textMessage("bad\u0000text"), undefined);
});

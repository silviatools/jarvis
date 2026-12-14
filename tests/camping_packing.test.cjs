// Run: node --test tests/camping_packing.test.cjs
const fs = require('fs');
const path = require('path');
const { test } = require('node:test');
const assert = require('node:assert/strict');
const Pack = require('../camping-packing.js');

const ORDER = ['a', 'b', 'c', 'd', 'e'];

test('plain click selects one; second click clears', () => {
  let s = Pack.nextSelection([], 'b', { orderedIds: ORDER });
  assert.deepEqual(s.selected, ['b']);
  s = Pack.nextSelection(s.selected, 'b', { orderedIds: ORDER, anchorId: s.anchorId });
  assert.deepEqual(s.selected, []);
});

test('ctrl/meta toggles without clearing others', () => {
  let s = Pack.nextSelection([], 'a', { orderedIds: ORDER });
  s = Pack.nextSelection(s.selected, 'c', { ctrlKey: true, orderedIds: ORDER, anchorId: s.anchorId });
  assert.deepEqual(s.selected, ['a', 'c']);
  s = Pack.nextSelection(s.selected, 'a', { metaKey: true, orderedIds: ORDER, anchorId: s.anchorId });
  assert.deepEqual(s.selected, ['c']);
});

test('shift selects range from anchor', () => {
  let s = Pack.nextSelection([], 'b', { orderedIds: ORDER });
  s = Pack.nextSelection(s.selected, 'd', { shiftKey: true, orderedIds: ORDER, anchorId: s.anchorId });
  assert.deepEqual(s.selected, ['b', 'c', 'd']);
});

test('checkbox toggleInSelection keeps peers', () => {
  let s = Pack.toggleInSelection([], 'a');
  s = Pack.toggleInSelection(s.selected, 'e');
  assert.deepEqual(s.selected, ['a', 'e']);
  s = Pack.toggleInSelection(s.selected, 'a');
  assert.deepEqual(s.selected, ['e']);
});

test('dragPayload moves group only if dragged id is selected among many', () => {
  assert.deepEqual(Pack.dragPayload(['a', 'b', 'c'], 'b'), ['a', 'b', 'c']);
  assert.deepEqual(Pack.dragPayload(['a', 'b'], 'c'), ['c']);
  assert.deepEqual(Pack.dragPayload(['a'], 'a'), ['a']);
});

test('assignMany puts all items into bag and adds bag to trip', () => {
  const next = Pack.assignMany({ x: null }, [], ['a', 'b'], 'bag1');
  assert.deepEqual(next.bags, ['bag1']);
  assert.equal(next.assign.a, 'bag1');
  assert.equal(next.assign.b, 'bag1');
  assert.equal(next.assign.x, null);
});

test('assignMany to null keeps bag list, marks loose', () => {
  const next = Pack.assignMany({ a: 'bag1' }, ['bag1'], ['a', 'b'], null);
  assert.deepEqual(next.bags, ['bag1']);
  assert.equal(next.assign.a, null);
  assert.equal(next.assign.b, null);
});

test('single-item assign via assignMany matches old setItemAssign', () => {
  const next = Pack.assignMany({}, ['bag1'], ['only'], 'bag1');
  assert.equal(next.assign.only, 'bag1');
  assert.deepEqual(next.bags, ['bag1']);
});

test('desktop bags column: overflow on sticky col so right pane scrolls', () => {
  const html = fs.readFileSync(path.join(__dirname, '..', 'index (9).html'), 'utf8');
  const classNear = (testid) => {
    const i = html.indexOf(`data-testid="${testid}"`);
    assert.ok(i >= 0, testid);
    // className is on the same opening tag — search a bit before the testid.
    const window = html.slice(Math.max(0, i - 500), i + 40);
    const tpl = window.match(/className=\{`([^`]+)`\}/);
    if (tpl) return tpl[1];
    const plain = window.match(/className="([^"]+)"/);
    assert.ok(plain, `className for ${testid}`);
    return plain[1];
  };
  const col = classNear('camping-packing-bags-col');
  const bags = classNear('camping-packing-bags-panel');
  const loose = classNear('camping-packing-loose-panel');
  assert.match(col, /lg:sticky/);
  assert.match(col, /lg:h-\[calc/);
  assert.match(col, /lg:max-h-/);
  // Parent must clip/contain with a definite height: without overflow (+ height),
  // flex-1 + overflow-y-auto on children never scrolls (regression after #89).
  assert.match(col, /lg:overflow-hidden/);
  assert.doesNotMatch(col, /lg:overflow-y-auto/);
  // Bags stay visible (not flex-1), capped so loose keeps room; long bag list scrolls inside.
  assert.match(bags, /lg:flex-shrink-0/);
  assert.match(bags, /lg:max-h-/);
  assert.match(bags, /lg:overflow-y-auto/);
  assert.doesNotMatch(bags, /lg:flex-1/);
  assert.doesNotMatch(bags, /lg:min-h-0/);
  // Loose takes remaining height and scrolls.
  assert.match(loose, /lg:flex-1/);
  assert.match(loose, /lg:min-h-0/);
  assert.match(loose, /lg:overflow-y-auto/);
  assert.doesNotMatch(loose, /lg:flex-shrink-0/);
});

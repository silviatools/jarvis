// Run: node --test tests/gym_skip.test.cjs
const fs = require('fs');
const path = require('path');
const { test } = require('node:test');
const assert = require('node:assert/strict');
const GymSkip = require('../gym_skip.js');

const HTML = path.join(__dirname, '..', 'index (9).html');

test('appendSkippedSets marks only open sets of one exercise', () => {
  const logged = new Set([0]); // первый уже записан
  const next = GymSkip.appendSkippedSets(
    ['other:0'],
    'exA',
    4,
    (i) => logged.has(i) || false,
  );
  assert.deepEqual(next, ['other:0', 'exA:1', 'exA:2', 'exA:3']);
});

test('appendSkippedSets is idempotent for already skipped', () => {
  const once = GymSkip.appendSkippedSets(['exA:1'], 'exA', 3, (i) => i === 0);
  const twice = GymSkip.appendSkippedSets(once, 'exA', 3, (i) => i === 0);
  assert.deepEqual(once, ['exA:1', 'exA:2']);
  assert.deepEqual(twice, once);
});

test('findNextOpen skips logged and skipped, stays in plan order', () => {
  const exercises = [{ id: 'a' }, { id: 'b' }, { id: 'c' }];
  const rowsOf = (ex) => [{}, {}, {}];
  const logged = { 'a:0': 1, 'a:1': 1, 'a:2': 1, 'b:0': 1 };
  const skipped = ['b:1', 'b:2'];
  const next = GymSkip.findNextOpen(
    exercises,
    rowsOf,
    (exId, i) => !!logged[`${exId}:${i}`],
    skipped,
  );
  assert.equal(next.ex.id, 'c');
  assert.equal(next.index, 0);
});

test('findNextOpen returns null when workout is fully closed', () => {
  const exercises = [{ id: 'a' }];
  const next = GymSkip.findNextOpen(
    exercises,
    () => [{}, {}],
    () => false,
    ['a:0', 'a:1'],
  );
  assert.equal(next, null);
});

test('SPA wires skip-whole-exercise UI, voice and helper', () => {
  const html = fs.readFileSync(HTML, 'utf8');
  assert.match(html, /gym_skip\.js/);
  assert.match(html, /skipCurrentExercise/);
  assert.match(html, /Пропустить упражнение/);
  assert.match(html, /cmd:\s*'skipExercise'/);
  assert.match(html, /упражнен\[а-яё\]\*\\s\+пропуст/);
  assert.match(html, /GymSkip\.appendSkippedSets/);
});

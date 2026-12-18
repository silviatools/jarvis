/* Пропуск упражнения на тренировке GYM.
 *
 * Чистые функции без DOM. Подключаются и в index (9).html, и в node:test.
 * Пропущенные подходы хранятся в session.skipped как "<exerciseId>:<индекс>".
 */
(function (root) {
  'use strict';

  function skipKey(exId, i) {
    return String(exId) + ':' + String(i);
  }

  /**
   * Добавить в skipped все ещё незакрытые подходы упражнения.
   * closed(i) — true, если подход уже записан или уже в skipped.
   */
  function appendSkippedSets(skipped, exId, rowCount, closed) {
    var next = Array.isArray(skipped) ? skipped.slice() : [];
    var n = Math.max(0, rowCount | 0);
    for (var i = 0; i < n; i++) {
      if (typeof closed === 'function' && closed(i)) continue;
      var k = skipKey(exId, i);
      if (next.indexOf(k) >= 0) continue;
      next.push(k);
    }
    return next;
  }

  /**
   * Первый ещё открытый подход после обновлённого списка skipped.
   * exercises — упорядоченный список; rowsOf(ex) — массив строк плана;
   * isDone(exId, i) — уже записан.
   */
  function findNextOpen(exercises, rowsOf, isDone, skipped) {
    var list = Array.isArray(exercises) ? exercises : [];
    var sk = Array.isArray(skipped) ? skipped : [];
    for (var e = 0; e < list.length; e++) {
      var ex = list[e];
      if (!ex || ex.id == null) continue;
      var rows = typeof rowsOf === 'function' ? (rowsOf(ex) || []) : [];
      for (var i = 0; i < rows.length; i++) {
        if (typeof isDone === 'function' && isDone(ex.id, i)) continue;
        if (sk.indexOf(skipKey(ex.id, i)) >= 0) continue;
        return { ex: ex, row: rows[i], index: i };
      }
    }
    return null;
  }

  var api = {
    skipKey: skipKey,
    appendSkippedSets: appendSkippedSets,
    findNextOpen: findNextOpen,
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  } else {
    root.GymSkip = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : this);

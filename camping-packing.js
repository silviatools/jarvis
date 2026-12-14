/* Раскладка кемпинга: мультивыбор вещей → сумка.
 *
 * Чистые функции без DOM. Подключаются и в index (9).html, и в node:test.
 */
(function (root) {
  'use strict';

  function uniq(ids) {
    var out = [];
    var seen = Object.create(null);
    (ids || []).forEach(function (id) {
      if (!id || seen[id]) return;
      seen[id] = true;
      out.push(id);
    });
    return out;
  }

  /**
   * Следующее выделение после клика по вещи.
   * opts: { metaKey, ctrlKey, shiftKey, orderedIds, anchorId }
   * Возвращает { selected, anchorId }.
   */
  function nextSelection(selected, itemId, opts) {
    opts = opts || {};
    var meta = !!(opts.metaKey || opts.ctrlKey);
    var shift = !!opts.shiftKey;
    var ordered = opts.orderedIds || [];
    var anchor = opts.anchorId || null;
    var sel = (selected || []).slice();

    if (shift && anchor && ordered.length) {
      var a = ordered.indexOf(anchor);
      var b = ordered.indexOf(itemId);
      if (a >= 0 && b >= 0) {
        var lo = Math.min(a, b);
        var hi = Math.max(a, b);
        var range = ordered.slice(lo, hi + 1);
        if (meta) {
          range.forEach(function (id) {
            if (sel.indexOf(id) < 0) sel.push(id);
          });
          return { selected: sel, anchorId: anchor };
        }
        return { selected: range.slice(), anchorId: anchor };
      }
    }

    if (meta) {
      var i = sel.indexOf(itemId);
      if (i >= 0) sel.splice(i, 1);
      else sel.push(itemId);
      return { selected: sel, anchorId: itemId };
    }

    // Обычный клик: одна вещь (как раньше). Повторный клик по ней — снять.
    if (sel.length === 1 && sel[0] === itemId) {
      return { selected: [], anchorId: itemId };
    }
    return { selected: [itemId], anchorId: itemId };
  }

  /** Чекбокс: добавить/убрать, не трогая остальных. */
  function toggleInSelection(selected, itemId) {
    var sel = (selected || []).slice();
    var i = sel.indexOf(itemId);
    if (i >= 0) sel.splice(i, 1);
    else sel.push(itemId);
    return { selected: sel, anchorId: itemId };
  }

  /** Какие id уезжают при drag: группа, если тянем уже выделенное. */
  function dragPayload(selected, draggedId) {
    if (!draggedId) return [];
    var sel = selected || [];
    if (sel.indexOf(draggedId) >= 0 && sel.length > 1) return sel.slice();
    return [draggedId];
  }

  /**
   * Положить itemIds в сумку (bagId) или «без сумки» (null).
   * Сумка при необходимости добавляется в bags.
   */
  function assignMany(assign, bags, itemIds, bagIdOrNull) {
    var nextAssign = Object.assign({}, assign || {});
    var nextBags = (bags || []).slice();
    var ids = uniq(itemIds);
    if (bagIdOrNull && nextBags.indexOf(bagIdOrNull) < 0) {
      nextBags.push(bagIdOrNull);
    }
    ids.forEach(function (id) {
      nextAssign[id] = bagIdOrNull;
    });
    return { assign: nextAssign, bags: nextBags };
  }

  root.CampingPacking = {
    nextSelection: nextSelection,
    toggleInSelection: toggleInSelection,
    dragPayload: dragPayload,
    assignMany: assignMany,
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = root.CampingPacking;
  }
})(typeof window !== 'undefined' ? window : globalThis);

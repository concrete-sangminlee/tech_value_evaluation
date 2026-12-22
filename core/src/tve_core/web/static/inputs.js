// 입력 화면: 방법·모델을 고르거나 평가방법을 켜면 관련 칸을 저장 없이 바로 보이고 숨긴다.
// 규칙은 서버가 data-show에 싣는다 (forms.rule_attrs). 저장할 때 서버도 같은 규칙으로 판단한다.
(function () {
  "use strict";

  function controls(form, name) {
    return Array.prototype.filter.call(form.elements, function (el) {
      return el.name === name;
    });
  }

  function current(form, path, fallback) {
    var els = controls(form, path);
    if (!els.length) return fallback;
    var el = els[0];
    if (el.type === "checkbox") return el.checked ? "True" : "False";
    if (el.type === "radio") {
      var hit = els.filter(function (e) { return e.checked; })[0];
      return hit ? hit.value : "None";
    }
    return el.value === "" ? "None" : el.value;
  }

  function update(form) {
    form.querySelectorAll("[data-show]").forEach(function (box) {
      var rule;
      try { rule = JSON.parse(box.getAttribute("data-show")); } catch (e) { return; }
      var ok = true;
      if (rule.block) {
        var toggle = controls(form, rule.block).filter(function (e) { return e.type === "checkbox"; })[0];
        ok = toggle ? toggle.checked : !!rule.on;
      }
      Object.keys(rule.show || {}).forEach(function (path) {
        if (ok && rule.show[path].indexOf(current(form, path, rule.now[path])) < 0) ok = false;
      });
      box.hidden = !ok;
    });
  }

  // 저장에 실패하면 서버가 방금 보낸 값을 data-restore([이름, 값] 목록)에 실어 돌려준다.
  function restore(form) {
    var sent = {};
    JSON.parse(form.getAttribute("data-restore")).forEach(function (pair) {
      (sent[pair[0]] = sent[pair[0]] || []).push(pair[1]);
    });
    var seen = {};
    Array.prototype.forEach.call(form.elements, function (el) {
      if (!el.name || el.name === "csrf") return;
      var values = Object.prototype.hasOwnProperty.call(sent, el.name) ? sent[el.name] : [];
      if (el.type === "checkbox") el.checked = values.length > 0;
      else if (el.type === "radio") el.checked = values.indexOf(el.value) >= 0;
      else {
        var n = seen[el.name] || 0;
        seen[el.name] = n + 1;
        if (n < values.length) el.value = values[n];
      }
    });
  }

  // 섹션마다 따로 저장하므로, 다른 섹션에 저장하지 않은 값이 있으면 사라지기 전에 묻는다.
  var changed = [];
  var leaving = false;
  function markChanged(form) {
    if (changed.indexOf(form) < 0) changed.push(form);
  }

  document.querySelectorAll("form[data-title]").forEach(function (form) {
    if (form.hasAttribute("data-restore")) {
      restore(form);
      markChanged(form);
      form.closest("section").scrollIntoView();
    }
    form.addEventListener("input", function () { markChanged(form); });
    form.addEventListener("change", function () { markChanged(form); });
    form.addEventListener("submit", function (event) {
      var others = changed.filter(function (f) { return f !== form; });
      var names = others.map(function (f) { return f.getAttribute("data-title"); }).join(", ");
      if (others.length && !window.confirm(
        "저장하지 않은 섹션이 있습니다: " + names + "\n계속하면 그 섹션에 넣은 값은 사라집니다. 계속할까요?"
      )) {
        event.preventDefault();
        return;
      }
      leaving = true;
    });
  });
  window.addEventListener("beforeunload", function (event) {
    if (changed.length && !leaving) event.preventDefault();
  });

  document.querySelectorAll("form").forEach(function (form) {
    if (!form.querySelector("[data-show]")) return;
    form.addEventListener("change", function () { update(form); });
    update(form);
  });
})();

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

  document.querySelectorAll("form").forEach(function (form) {
    if (!form.querySelector("[data-show]")) return;
    form.addEventListener("change", function () { update(form); });
    update(form);
  });
})();

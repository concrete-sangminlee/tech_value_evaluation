// 보고서 화면: 문장 폼을 열 때 근거 목록을 채운다. 문장마다 모든 근거를 그리면 화면이 느려진다.
// 인용한 근거는 서버가 이미 그려 두었으므로, 빠진 것만 고르지 않은 상태로 더한다.
(function () {
  "use strict";
  var all = document.getElementById("evidence-list");
  if (!all) return;

  function fill(box) {
    var shown = Object.create(null);
    box.querySelectorAll('input[name="evidence"]').forEach(function (el) { shown[el.value] = true; });
    var rest = all.content.cloneNode(true);
    rest.querySelectorAll("label").forEach(function (label) {
      if (shown[label.querySelector("input").value]) label.remove();
    });
    box.appendChild(rest);
    box.removeAttribute("data-fill");
    // forms.js가 새 칸도 저장하지 않은 내용으로 살피게 한다
    box.dispatchEvent(new Event("fieldsadded", { bubbles: true }));
  }

  // toggle은 위로 올라오지 않으므로 내려가는 길에서 잡는다
  document.addEventListener("toggle", function (event) {
    if (!event.target.open) return;
    event.target.querySelectorAll('[data-fill="evidence-list"]').forEach(fill);
  }, true);
  document.querySelectorAll('details[open] [data-fill="evidence-list"]').forEach(fill);
})();

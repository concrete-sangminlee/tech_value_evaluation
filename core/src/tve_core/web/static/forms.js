// 모든 화면 공통: 적은 내용을 잃지 않게 한다 (Phase W).
// - 저장에 실패하면 서버가 #failed에 실어 돌려준 값을 폼에 다시 채운다.
// - 저장하지 않은 내용이 있으면 다른 저장·이동으로 사라지기 전에 묻는다.
// - 화면을 오래 열어 두었으면 보내기 전에 로그인이 살아 있는지 확인한다.
(function () {
  "use strict";
  var CHECK_AFTER_MS = 10 * 60 * 1000;
  var IGNORED = ["hidden", "submit", "button", "password"];
  var opened = Date.now();
  var leaving = false;

  function list(nodes) { return Array.prototype.slice.call(nodes); }
  function checkable(el) { return el.type === "checkbox" || el.type === "radio"; }
  function state(el) { return checkable(el) ? String(el.checked) : el.value; }

  // 비밀번호가 있는 폼은 브라우저가 스스로 채우므로 빼고, 검색처럼 저장이 아닌 폼도 뺀다
  var watched = list(document.querySelectorAll('form[method="post"]:not([data-nosave])')).filter(
    function (form) { return !form.querySelector('input[type="password"]'); }
  ).map(function (form) {
    var fields = list(form.elements).filter(function (el) {
      return el.name && IGNORED.indexOf(el.type) < 0;
    });
    return { form: form, fields: fields, before: fields.map(state) };
  });

  // 화면을 연 뒤 더해진 칸(static/report.js의 근거 목록)도 함께 살핀다
  document.addEventListener("fieldsadded", function (event) {
    var form = event.target.closest("form");
    watched.forEach(function (w) {
      if (w.form !== form) return;
      list(event.target.querySelectorAll("input")).forEach(function (el) {
        if (IGNORED.indexOf(el.type) >= 0 || w.fields.indexOf(el) >= 0) return;
        w.fields.push(el);
        w.before.push(state(el));
      });
    });
  });

  function dirty(w) {
    return w.fields.some(function (el, i) { return state(el) !== w.before[i]; });
  }

  function title(form) {
    var h2 = form.closest("section") && form.closest("section").querySelector("h2");
    return form.getAttribute("data-title") || (h2 ? h2.firstChild.textContent.trim() : "이 화면");
  }

  function unsaved(except) {
    var names = watched.filter(function (w) { return w.form !== except && dirty(w); })
      .map(function (w) { return title(w.form); });
    return names.filter(function (n, i) { return names.indexOf(n) === i; });
  }

  // 같은 주소로 보내는 폼이 여럿이면 숨은 칸(자료 위치 등)이 같은 폼을 고른다
  function findForm(action, sent) {
    var forms = list(document.forms).filter(function (form) {
      return form.getAttribute("action") === action ||
        list(form.querySelectorAll("[formaction]")).some(function (b) {
          return b.getAttribute("formaction") === action;
        });
    });
    var same = forms.filter(function (form) {
      return list(form.elements).every(function (el) {
        return el.type !== "hidden" || !sent[el.name] || sent[el.name].indexOf(el.value) >= 0;
      });
    });
    return same[0] || (forms.length === 1 ? forms[0] : null);
  }

  // 폼에 채우고, 채울 칸이 없던 글은 돌려준다
  function fill(form, sent) {
    var used = {};
    list(form ? form.elements : []).forEach(function (el) {
      if (!el.name || el.name === "csrf" || el.name === "seen" || el.disabled) return;
      if (el.type === "password" || el.type === "file") return;
      var values = sent[el.name] || [];
      if (checkable(el)) {
        el.checked = values.indexOf(el.value) >= 0;
        used[el.name] = values.length;
        return;
      }
      var n = used[el.name] || 0;
      if (n >= values.length) return;
      el.value = values[n];
      used[el.name] = n + 1;
    });
    return Object.keys(sent).reduce(function (rest, name) {
      return rest.concat(sent[name].slice(used[name] || 0));
    }, []).filter(function (v) { return v.trim(); });
  }

  function restore(box) {
    var sent = Object.create(null);
    JSON.parse(box.getAttribute("data-fields")).forEach(function (pair) {
      (sent[pair[0]] = sent[pair[0]] || []).push(pair[1]);
    });
    // 새로 고침이 저장 요청을 다시 보내지 않게 화면 주소로 되돌린다
    window.history.replaceState(null, "", box.getAttribute("data-url"));
    var form = findForm(box.getAttribute("data-action"), sent);
    var rest = fill(form, sent);
    if (rest.length) {
      var note = document.createElement("p");
      note.textContent = "화면에 다시 넣을 칸이 없는 내용입니다. 필요하면 복사해 두세요.";
      var copy = document.createElement("textarea");
      copy.readOnly = true;
      copy.rows = 6;
      copy.value = rest.join("\n");
      copy.setAttribute("aria-label", "저장하지 못한 내용");
      box.append(note, copy);
    }
    if (!form) return;
    for (var d = form.closest("details"); d; d = d.parentElement.closest("details")) d.open = true;
    var message = document.createElement("p");
    message.className = "issue-error";
    message.textContent = "저장하지 못했습니다. " + box.getAttribute("data-message");
    form.prepend(message);
    message.scrollIntoView({ block: "center" });
  }

  var failed = document.getElementById("failed");
  if (failed) restore(failed);

  function resend(form, submitter) {
    form.setAttribute("data-checked", "1");
    form.requestSubmit(submitter);
    form.removeAttribute("data-checked");
  }

  function checkLogin(form, submitter) {
    window.fetch("/api/session", { headers: { Accept: "application/json" } }).then(function (r) {
      if (!r.ok) throw new Error("login");
      return r.json();
    }).then(function (session) {
      var user = document.body.getAttribute("data-user");
      if (user && session.user !== user) {
        window.alert("지금은 " + session.user + " 계정으로 로그인되어 있습니다. " + user +
          " 계정으로 다시 로그인한 뒤 저장하세요. 이 화면은 닫지 마세요.");
        return;
      }
      document.querySelectorAll('input[name="csrf"]').forEach(function (el) {
        el.value = session.csrf;
      });
      opened = Date.now();
      resend(form, submitter);
    }).catch(function (error) {
      window.alert(error.message === "login"
        ? "로그인이 끊겨 저장하지 않았습니다. 적은 내용은 이 화면에 남아 있습니다. " +
          "새 탭에서 로그인한 뒤 이 화면에서 다시 저장하세요."
        : "서버에 연결하지 못해 저장하지 않았습니다. 적은 내용은 이 화면에 남아 있습니다.");
    });
  }

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (event.defaultPrevented) return;
    var checked = form.hasAttribute("data-checked");
    var names = checked ? [] : unsaved(form);
    if (names.length && !window.confirm(
      "저장하지 않은 내용이 있습니다: " + names.join(", ") +
      "\n계속하면 그 내용은 사라집니다. 계속할까요?"
    )) {
      event.preventDefault();
      return;
    }
    var mine = watched.some(function (w) { return w.form === form; });
    if (!checked && mine && Date.now() - opened > CHECK_AFTER_MS) {
      event.preventDefault();
      checkLogin(form, event.submitter);
      return;
    }
    leaving = true;
  });

  window.addEventListener("pageshow", function () { leaving = false; });
  window.addEventListener("beforeunload", function (event) {
    if (!leaving && unsaved(null).length) event.preventDefault();
  });
})();

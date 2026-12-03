/* 墙板开槽单：管位行动态增删与序号重排（最多 MAX_PIPES 根）。 */
(function () {
  "use strict";
  var MAX_PIPES = 24;
  var body = document.getElementById("pipes-body");
  var addBtn = document.getElementById("pipe-add");
  if (!body || !addBtn) return;

  function renumber() {
    var rows = body.querySelectorAll(".pipe-row");
    rows.forEach(function (tr, i) {
      var cell = tr.querySelector(".pipe-seq");
      if (cell) cell.textContent = String(i + 1);
    });
    addBtn.disabled = rows.length >= MAX_PIPES;
    addBtn.textContent = rows.length >= MAX_PIPES
      ? "已达上限 " + MAX_PIPES + " 根"
      : "＋ 添加一根管";
  }

  function makeRow() {
    var tr = document.createElement("tr");
    tr.className = "pipe-row";
    tr.innerHTML =
      '<td class="pipe-seq mono"></td>' +
      '<td><input name="pipe_name" list="point-options" placeholder="如 B" autocomplete="off"></td>' +
      '<td><input name="pipe_width" type="number" min="0" step="any" placeholder="如 120"></td>' +
      '<td><button type="button" class="btn-danger-ghost pipe-del">删除</button></td>';
    return tr;
  }

  addBtn.addEventListener("click", function () {
    if (body.querySelectorAll(".pipe-row").length >= MAX_PIPES) return;
    body.appendChild(makeRow());
    renumber();
  });

  body.addEventListener("click", function (ev) {
    var btn = ev.target.closest(".pipe-del");
    if (!btn) return;
    var rows = body.querySelectorAll(".pipe-row");
    if (rows.length <= 1) {
      // 至少保留一行：清空内容而不是删除。
      btn.closest(".pipe-row").querySelectorAll("input").forEach(function (i) {
        i.value = "";
      });
      return;
    }
    btn.closest(".pipe-row").remove();
    renumber();
  });

  renumber();
})();

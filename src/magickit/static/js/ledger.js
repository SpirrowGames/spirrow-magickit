/**
 * Projects と Tasks (/dashboard/projects, /dashboard/tasks)。
 *
 * - Projects: 右上の入力で名前を絞り込む。60 秒ごとの描き直しのあとも当て直す。
 * - Tasks: 行を押すと notes 全文を開く。選んだプロジェクト・フェーズ・タブを
 *   ページの URL に残す (再読み込み・共有で同じ画面が出るように)。
 */
(function () {
    "use strict";

    // --- Projects: 名前での絞り込み ------------------------------------------
    function applyProjectFilter() {
        var input = document.getElementById("project-filter");
        var root = document.getElementById("projects-body");
        if (!input || !root) return;
        var q = input.value.trim().toLowerCase();
        var tiles = root.querySelectorAll("[data-name]");
        var shownTiles = 0;
        tiles.forEach(function (el) {
            var match = !q || el.getAttribute("data-name").toLowerCase().indexOf(q) !== -1;
            el.hidden = !match;
            if (match && el.classList.contains("project-tile")) shownTiles++;
        });
        var note = root.querySelector(".filter-empty");
        if (note) note.hidden = !(q && shownTiles === 0 && root.querySelector(".project-tile"));
    }

    document.addEventListener("input", function (e) {
        if (e.target && e.target.id === "project-filter") applyProjectFilter();
    });

    // --- Tasks: notes の開閉 ---------------------------------------------------
    function toggleRow(row) {
        var button = row.querySelector(".task-toggle");
        var notes = document.getElementById(button.getAttribute("aria-controls"));
        if (!notes) return;
        var open = button.getAttribute("aria-expanded") !== "true";
        button.setAttribute("aria-expanded", open ? "true" : "false");
        row.classList.toggle("is-open", open);
        notes.hidden = !open;
    }

    document.addEventListener("click", function (e) {
        var row = e.target.closest && e.target.closest("#tasks-body tr.task-row");
        if (!row) return;
        // 行の中のリンクはそのまま (いまは無いが、足したときに開閉を奪わない)
        if (e.target.closest("a")) return;
        toggleRow(row);
    });

    // --- Tasks: 選んだ状態を URL に残す ----------------------------------------
    function syncUrl() {
        var form = document.querySelector("#tasks-body .task-pickers");
        if (!form) return;
        var params = new URLSearchParams();
        ["project", "phase", "tab"].forEach(function (name) {
            var field = form.elements[name];
            if (field && field.value) params.set(name, field.value);
        });
        var url = "/dashboard/tasks" + (params.toString() ? "?" + params.toString() : "");
        if (url !== location.pathname + location.search) history.replaceState(null, "", url);
    }

    // --- Tasks: 凡例「ブロック N」から来たら、最初のブロック中の行へ ------------
    function focusBlocked(root) {
        if (!root.querySelector('.table-wrap[data-focus="blocked"]')) return;
        var row = root.querySelector("tr.task-row.is-blocked");
        if (!row) return;
        row.scrollIntoView({ block: "center", behavior: "smooth" });
        var button = row.querySelector(".task-toggle");
        if (button) button.focus({ preventScroll: true });
        row.classList.add("is-flash");
        setTimeout(function () { row.classList.remove("is-flash"); }, 1600);
    }

    // プロジェクトを替えたら、前のプロジェクトのフェーズを持ち越さない
    document.addEventListener("change", function (e) {
        if (e.target && e.target.id === "task-project") {
            var form = e.target.form;
            if (form && form.elements.phase) form.elements.phase.value = "";
        }
    }, true);

    document.addEventListener("htmx:afterSwap", function (e) {
        if (!e.target) return;
        if (e.target.id === "projects-body") applyProjectFilter();
        if (e.target.id === "tasks-body") {
            syncUrl();
            focusBlocked(e.target);
        }
    });
})();

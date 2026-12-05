/**
 * 稼働状況 (/dashboard): 操作者のセレクトと、件数カードでの絞り込み。
 *
 * どちらも状態はページ側に持つ。#ops-table は 20 秒ごと (とループ制御の
 * 切り替えごと) に差し替わるので、差し替えのたびに当て直す。
 */
(function () {
    "use strict";

    // 操作者は Conclair の chatroom UI と同じ localStorage キーを使う
    // (proxy 越しで同一 origin。同じ問いに 2 つの答えを持たせない)。
    var KEY = "conclair.author";
    var OTHER = "__other__";
    var filter = null;

    function actorSelect() { return document.getElementById("ops-actor"); }

    function addOption(select, name) {
        if (!name) return;
        for (var i = 0; i < select.options.length; i++) {
            if (select.options[i].value === name) return;
        }
        var opt = document.createElement("option");
        opt.value = name;
        opt.textContent = name;
        // 「名前を入力…」は常に最後
        select.insertBefore(opt, select.querySelector('option[value="' + OTHER + '"]'));
    }

    function refreshActors() {
        var select = actorSelect();
        if (!select) return;
        var current = select.value && select.value !== OTHER ? select.value : localStorage.getItem(KEY) || "";
        addOption(select, current);
        document.querySelectorAll("#ops-table [data-actor]").forEach(function (row) {
            addOption(select, row.getAttribute("data-actor"));
        });
        select.value = current;
    }

    function onActorChange() {
        var select = actorSelect();
        var value = select.value;
        if (value === OTHER) {
            var typed = (window.prompt("操作者の名前（ループ制御の記録に残ります）", "") || "").trim();
            if (typed) {
                addOption(select, typed);
                value = typed;
            } else {
                value = localStorage.getItem(KEY) || "";
            }
            select.value = value;
        }
        if (value) { localStorage.setItem(KEY, value); } else { localStorage.removeItem(KEY); }
    }

    var LABELS = { running: "稼働中", stalled: "動きなし", held: "HOLD", unmanaged: "ループ未接続" };

    function applyFilter() {
        var root = document.getElementById("ops-table");
        if (!root) return;
        var shown = 0;
        root.querySelectorAll("tr[data-status]").forEach(function (row) {
            var match = !filter || row.getAttribute("data-status") === filter;
            row.hidden = !match;
            if (match) shown++;
        });
        root.querySelectorAll(".stat-filter").forEach(function (card) {
            var on = card.getAttribute("data-filter") === filter;
            card.classList.toggle("is-active", on);
            card.setAttribute("aria-pressed", on ? "true" : "false");
        });
        var note = root.querySelector(".ops-filter-note");
        if (note) {
            note.hidden = !filter;
            var name = note.querySelector(".ops-filter-name");
            if (name) name.textContent = filter ? LABELS[filter] : "";
        }
        var none = root.querySelector(".ops-filter-empty");
        var table = root.querySelector(".ops-table");
        // 未接続は表に無い (下の折りたたみ) ∴ 「該当なし」とは言わない
        if (none) none.hidden = !(filter && filter !== "unmanaged" && shown === 0);
        if (table) table.closest(".table-wrap").hidden = !!filter && shown === 0;
        var fold = document.getElementById("ops-unmanaged");
        if (fold && filter === "unmanaged") fold.open = true;
    }

    document.addEventListener("click", function (e) {
        var card = e.target.closest && e.target.closest("#ops-table .stat-filter");
        if (card) {
            var value = card.getAttribute("data-filter");
            filter = filter === value ? null : value;
            applyFilter();
            if (filter === "unmanaged") {
                var fold = document.getElementById("ops-unmanaged");
                if (fold) fold.scrollIntoView({ behavior: "smooth", block: "start" });
            }
            return;
        }
        if (e.target.closest && e.target.closest("#ops-table .ops-filter-clear")) {
            filter = null;
            applyFilter();
        }
    });

    document.addEventListener("DOMContentLoaded", function () {
        var select = actorSelect();
        if (select) {
            refreshActors();
            select.addEventListener("change", onActorChange);
        }
    });

    document.addEventListener("htmx:afterSwap", function (e) {
        if (e.target && e.target.id === "ops-table") {
            refreshActors();
            applyFilter();
        }
    });
})();

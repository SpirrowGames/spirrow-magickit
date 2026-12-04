/* やること (受信箱) の操作。
 *
 * 一覧 (#inbox) は poll で丸ごと差し替わる ∴ リスナは document に 1 組だけ
 * 張り、そこから探す (委譲)。タブ・絞り込み・選択の今の値は一覧の外の
 * #inbox-state に置き、poll はそれを hx-include で送る。
 *
 * どのリンクも実 URL を持つ: JS が無ければ全体の再読み込みで同じ画面が開く。
 * ここでしているのは、それを部分更新に置き換えることと、
 * 「選択肢を選ぶまで投稿できない」の 2 つだけ。
 */
(function () {
    "use strict";

    window.__inboxBusy = false;

    // 一覧と詳細が縦に積まれる幅 (dashboard.css の inbox の media query と同じ値)。
    var STACKED = "(max-width: 768px)";
    // 行を押した直後の詳細の読み込みだけ、詳細の先頭へ送る。poll や
    // 状態変更の読み直しで勝手に画面が動かないように、押したときだけ立てる。
    var scrollToDetail = false;

    function stacked() {
        return !!(window.matchMedia && window.matchMedia(STACKED).matches);
    }

    function scrollTo(el) {
        if (!el) return;
        el.scrollIntoView({ block: "start", behavior: "smooth" });
    }

    function state() { return document.getElementById("inbox-state"); }

    function field(name) {
        var form = state();
        return form ? form.querySelector("input[name='" + name + "']") : null;
    }

    function get(name) { var f = field(name); return f ? f.value : ""; }

    function set(name, value) { var f = field(name); if (f) f.value = value || ""; }

    function pageUrl(withoutSelection) {
        var params = new URLSearchParams();
        var names = withoutSelection ? ["tab", "type", "project"] : ["tab", "type", "project", "sel"];
        names.forEach(function (name) {
            var v = get(name);
            if (v && !(name === "tab" && v === "new")) params.set(name, v);
        });
        var q = params.toString();
        return "/dashboard/decisions" + (q ? "?" + q : "");
    }

    function remember() {
        try { history.replaceState(null, "", pageUrl()); } catch (e) { /* 古い実装 */ }
    }

    function refreshList() {
        var list = document.getElementById("inbox");
        if (list && window.htmx) htmx.trigger(list, "inbox-refresh");
    }

    function markSelected(key) {
        var rows = document.querySelectorAll(".inbox-row");
        for (var i = 0; i < rows.length; i++) {
            var on = rows[i].getAttribute("data-key") === key;
            rows[i].classList.toggle("is-selected", on);
            if (on) rows[i].setAttribute("aria-current", "true");
            else rows[i].removeAttribute("aria-current");
        }
    }

    function loadDetail(key) {
        if (!key || !window.htmx) return;
        htmx.ajax("GET", "/dashboard/decisions/_item?key=" + encodeURIComponent(key), {
            target: "#inbox-detail",
            swap: "innerHTML"
        });
    }

    function plainClick(e) {
        return !(e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey);
    }

    document.addEventListener("click", function (e) {
        if (!plainClick(e)) return;
        var tab = e.target.closest ? e.target.closest(".inbox-tab[data-tab]") : null;
        if (tab) {
            e.preventDefault();
            set("tab", tab.getAttribute("data-tab"));
            remember();
            refreshList();
            return;
        }
        var row = e.target.closest ? e.target.closest(".inbox-row[data-key]") : null;
        if (row) {
            e.preventDefault();
            var key = row.getAttribute("data-key");
            set("sel", key);
            markSelected(key);
            remember();
            scrollToDetail = stacked();
            loadDetail(key);
            return;
        }
        // 「一覧に戻る」: 選んでいた行へ戻る (無ければ一覧の先頭)。
        var back = e.target.closest ? e.target.closest(".detail-back") : null;
        if (back) {
            e.preventDefault();
            var selected = document.querySelector(".inbox-row.is-selected") ||
                document.getElementById("inbox");
            scrollTo(selected);
            if (selected && selected.focus) selected.focus({ preventScroll: true });
        }
    });

    document.addEventListener("change", function (e) {
        var el = e.target;
        if (el && el.matches && el.matches("select[data-filter]")) {
            set(el.getAttribute("data-filter"), el.value);
            remember();
            window.__inboxBusy = false;

    // 一覧と詳細が縦に積まれる幅 (dashboard.css の inbox の media query と同じ値)。
    var STACKED = "(max-width: 768px)";
    // 行を押した直後の詳細の読み込みだけ、詳細の先頭へ送る。poll や
    // 状態変更の読み直しで勝手に画面が動かないように、押したときだけ立てる。
    var scrollToDetail = false;

    function stacked() {
        return !!(window.matchMedia && window.matchMedia(STACKED).matches);
    }

    function scrollTo(el) {
        if (!el) return;
        el.scrollIntoView({ block: "start", behavior: "smooth" });
    }
            refreshList();
        }
        if (el && el.closest && el.closest("#inbox-decide-form")) updateSubmit();
    });

    document.addEventListener("input", function (e) {
        if (e.target && e.target.closest && e.target.closest("#inbox-decide-form")) updateSubmit();
    });

    // 絞り込みの select を開いている間は poll を止める (開いた select が
    // 差し替えで閉じるため)。
    document.addEventListener("focusin", function (e) {
        if (e.target && e.target.matches && e.target.matches("select[data-filter]")) {
            window.__inboxBusy = true;
        }
    });
    document.addEventListener("focusout", function (e) {
        if (e.target && e.target.matches && e.target.matches("select[data-filter]")) {
            window.__inboxBusy = false;

    // 一覧と詳細が縦に積まれる幅 (dashboard.css の inbox の media query と同じ値)。
    var STACKED = "(max-width: 768px)";
    // 行を押した直後の詳細の読み込みだけ、詳細の先頭へ送る。poll や
    // 状態変更の読み直しで勝手に画面が動かないように、押したときだけ立てる。
    var scrollToDetail = false;

    function stacked() {
        return !!(window.matchMedia && window.matchMedia(STACKED).matches);
    }

    function scrollTo(el) {
        if (!el) return;
        el.scrollIntoView({ block: "start", behavior: "smooth" });
    }
        }
    });

    /* 「裁定を投稿」は、選択肢を選ぶまで押せない。選択肢の無い項目
     * (材料なし・古い材料) は、補足を書くまで押せない。 */
    function updateSubmit() {
        var form = document.getElementById("inbox-decide-form");
        var button = document.getElementById("inbox-submit");
        if (!form || !button) return;
        var ok;
        if (form.getAttribute("data-has-choices") === "true") {
            ok = !!form.querySelector("input[name='content']:checked");
        } else {
            var text = form.querySelector("textarea[name='_freeform']");
            ok = !!(text && text.value.trim());
        }
        button.disabled = !ok;
    }

    // 投稿後に今のタブ・絞り込みへ戻る。
    document.addEventListener("submit", function (e) {
        var form = e.target;
        if (!form || form.id !== "inbox-decide-form") return;
        var back = form.querySelector("input[name='_return_to']");
        if (back) back.value = pageUrl(true);
    });

    document.body.addEventListener("inbox-detail-refresh", function () {
        loadDetail(get("sel"));
    });

    document.body.addEventListener("htmx:afterSwap", function (e) {
        var target = e.detail && e.detail.target;
        if (!target) return;
        if (target.id === "inbox-detail") {
            updateSubmit();
            if (scrollToDetail) {
                scrollToDetail = false;
                scrollTo(target);
                var title = document.getElementById("inbox-detail-title");
                if (title) title.focus({ preventScroll: true });
            }
            return;
        }
        if (target.id !== "inbox") return;
        // 選択が無ければ、いまの一覧の先頭を開く (何も出ていない詳細を見せない)。
        var key = get("sel");
        if (key) {
            markSelected(key);
            return;
        }
        var first = document.querySelector(".inbox-row[data-key]");
        if (first) {
            key = first.getAttribute("data-key");
            set("sel", key);
            markSelected(key);
            loadDetail(key);
        }
    });
})();

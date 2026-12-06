/**
 * Chatroom (/dashboard/chatroom)。
 *
 * - 一覧の行・絞り込みのチップを押すと、ページ全体を読み直さずに差し替え、
 *   URL に残す (リンク自体は実 URL なので JS が無くても動く)。
 * - プロジェクトのセレクトを変えると、そのプロジェクトでページを開き直す。
 * - 投稿欄: 投稿者に合わせて役割の選択肢を替え、embodiment が要る組み合わせで
 *   だけ embodiment を出し、decide のときだけ close の欄を出す。
 *   **通すかどうかはサーバ (chatroom_writes の gate) が決める**。ここは選べる
 *   ものを絞るだけ。
 * - 投稿が通ったら (HX-Trigger: messagePosted) 本文を空にし、発言と一覧を読み直す。
 *   拒否されたら、サーバが返した理由が #chat-flash に入る。
 */
(function () {
    "use strict";

    function stateInput(name) {
        return document.querySelector('#chat-state input[name="' + name + '"]');
    }

    function pageUrl() {
        var p = new URLSearchParams();
        ["project", "filter", "thread"].forEach(function (name) {
            var input = stateInput(name);
            if (input && input.value) p.set(name, input.value);
        });
        return "/dashboard/chatroom?" + p.toString();
    }

    function refreshList() {
        var list = document.getElementById("chat-list");
        if (list) htmx.trigger(list, "chat-list-refresh");
    }

    function isStacked() {
        return window.matchMedia("(max-width: 768px)").matches;
    }

    function openThread(threadId, push) {
        var project = stateInput("project").value;
        stateInput("thread").value = threadId;
        document.querySelectorAll(".chat-row").forEach(function (row) {
            var on = row.getAttribute("data-thread") === threadId;
            row.classList.toggle("is-selected", on);
            if (on) row.setAttribute("aria-current", "true");
            else row.removeAttribute("aria-current");
        });
        if (push) history.pushState({ chatThread: threadId }, "", pageUrl());
        htmx.ajax(
            "GET",
            "/dashboard/chatroom/_thread?project=" + encodeURIComponent(project) +
                "&thread=" + encodeURIComponent(threadId),
            { target: "#chat-thread", swap: "innerHTML" }
        ).then(function () {
            var pane = document.getElementById("chat-thread");
            if (isStacked() && pane) pane.scrollIntoView({ block: "start" });
            var title = document.getElementById("chat-title");
            if (title) title.focus({ preventScroll: !isStacked() });
        });
    }

    document.addEventListener("click", function (e) {
        if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey) return;
        var row = e.target.closest && e.target.closest(".chat-row");
        if (row) {
            e.preventDefault();
            openThread(row.getAttribute("data-thread"), true);
            return;
        }
        var chip = e.target.closest && e.target.closest(".chat-filter");
        if (chip) {
            e.preventDefault();
            stateInput("filter").value = chip.getAttribute("data-filter");
            history.pushState({}, "", pageUrl());
            document.querySelectorAll(".chat-filter").forEach(function (c) {
                c.classList.toggle("is-active", c === chip);
            });
            refreshList();
            return;
        }
        var back = e.target.closest && e.target.closest(".detail-back");
        if (back) {
            var selected = document.querySelector(".chat-row.is-selected");
            if (selected) {
                e.preventDefault();
                selected.scrollIntoView({ block: "center" });
                selected.focus();
            }
        }
    });

    window.addEventListener("popstate", function () {
        var params = new URLSearchParams(location.search);
        if (params.get("project") !== stateInput("project").value) {
            location.reload();
            return;
        }
        stateInput("filter").value = params.get("filter") || "open";
        var thread = params.get("thread") || "";
        refreshList();
        if (thread) openThread(thread, false);
    });

    document.addEventListener("change", function (e) {
        if (e.target && e.target.id === "chat-project-select") {
            var p = new URLSearchParams();
            p.set("project", e.target.value);
            p.set("filter", stateInput("filter").value || "open");
            location.href = "/dashboard/chatroom?" + p.toString();
            return;
        }
        if (e.target && (e.target.id === "chat-author" || e.target.id === "chat-type")) {
            syncForm();
        }
    });

    // 一覧の select を開いている間 / 入力中は poll を止める (inbox と同じ)。
    document.addEventListener("focusin", function (e) {
        if (e.target && e.target.closest && e.target.closest("#chat-list")) window.__chatBusy = true;
    });
    document.addEventListener("focusout", function () { window.__chatBusy = false; });

    // --- 投稿欄 --------------------------------------------------------------
    function syncForm() {
        var form = document.getElementById("chat-post");
        if (!form) return;
        var author = document.getElementById("chat-author");
        var role = document.getElementById("chat-role");
        var type = document.getElementById("chat-type");
        var option = author.options[author.selectedIndex];
        var roles = (option && option.getAttribute("data-roles") || "").split(",").filter(Boolean);

        // 役割: 投稿者の allowed_roles だけ。今の値がその中にあれば保つ。
        var current = role.value;
        role.innerHTML = "";
        if (!roles.length) {
            role.add(new Option("（記録しない）", ""));
        }
        roles.forEach(function (r) { role.add(new Option(r, r, false, r === current)); });

        // embodiment: human 以外 × 状態を動かす種類のときだけ (必須)。
        var humans = (form.getAttribute("data-human") || "").split(",");
        var mandatory = (form.getAttribute("data-mandatory-embodiment") || "").split(",");
        var needs = humans.indexOf(author.value) === -1 && mandatory.indexOf(type.value) !== -1;
        var field = document.getElementById("chat-embodiment-field");
        var select = document.getElementById("chat-embodiment");
        field.hidden = !needs;
        select.disabled = !needs;
        select.required = needs;
        document.getElementById("chat-embodiment-help").hidden = !needs;

        // close は decide だけ。
        var decide = type.value === "decide";
        var box = document.getElementById("chat-decide");
        box.hidden = !decide;
        box.querySelectorAll("input").forEach(function (input) {
            input.disabled = !decide;
            if (!decide && input.type === "checkbox") input.checked = false;
        });
    }

    function reloadMessages(form) {
        var project = stateInput("project").value;
        var thread = form.getAttribute("data-thread");
        htmx.ajax(
            "GET",
            "/dashboard/chatroom/_messages?project=" + encodeURIComponent(project) +
                "&thread=" + encodeURIComponent(thread),
            { target: "#chat-messages", swap: "outerHTML" }
        ).then(function () {
            var list = document.getElementById("chat-messages");
            var last = list && list.getAttribute("data-last-msg");
            var reply = document.getElementById("chat-reply-to");
            if (last && reply) reply.value = last;
            var content = document.getElementById("chat-content");
            if (last && content) content.placeholder = "本文（Markdown）。" + last + " への返信として投稿します。";
        });
    }

    document.addEventListener("messagePosted", function (e) {
        var form = document.getElementById("chat-post");
        if (!form) return;
        document.getElementById("chat-content").value = "";
        var closes = document.getElementById("chat-closes");
        if (closes) closes.checked = false;
        reloadMessages(form);
        refreshList();
    });

    function flash(text) {
        var box = document.getElementById("chat-flash");
        if (!box) return;
        var div = document.createElement("div");
        div.className = "alert alert-error";
        div.textContent = text;
        box.innerHTML = "";
        box.appendChild(div);
    }

    // サーバが 4xx/5xx を返したとき htmx は何も差し替えない ∴ 自分で出す。
    document.addEventListener("htmx:responseError", function (e) {
        if (e.detail.elt && e.detail.elt.id === "chat-post") {
            flash("投稿できませんでした（HTTP " + e.detail.xhr.status + "）。入力を確かめてください。");
        }
    });
    document.addEventListener("htmx:sendError", function (e) {
        if (e.detail.elt && e.detail.elt.id === "chat-post") {
            flash("サーバに届きませんでした。投稿されていません。");
        }
    });
    document.addEventListener("htmx:beforeRequest", function (e) {
        if (e.detail.elt && e.detail.elt.id === "chat-post") {
            var button = document.getElementById("chat-submit");
            if (button) button.disabled = true;
            var box = document.getElementById("chat-flash");
            if (box) box.innerHTML = "";
        }
    });
    document.addEventListener("htmx:afterRequest", function (e) {
        if (e.detail.elt && e.detail.elt.id === "chat-post") {
            var button = document.getElementById("chat-submit");
            if (button) button.disabled = false;
        }
    });

    // URL の #msg-123 (やること・判断ページ・停止からのリンク) の発言まで送る。
    // スレッドはページの後から読み込まれる ∴ ブラウザ自身はそこへ飛べない。
    // 最初に開いたスレッドで 1 回だけ (後で別のスレッドを開いたら関係ない)。
    var pendingAnchor = location.hash ? decodeURIComponent(location.hash.slice(1)) : "";

    // スレッドは最後の 20 件しか読まない ∴ その発言が含まれる範囲を頼む
    // (サーバは anchor から最後までを返す)。付けないと、古い発言へのリンクは
    // 行き先が画面に無いまま終わる (PR #150 gate round 1 Obj-1)。
    document.addEventListener("htmx:configRequest", function (e) {
        if (pendingAnchor && e.detail.path.indexOf("/dashboard/chatroom/_thread?") === 0) {
            e.detail.parameters.anchor = pendingAnchor;
        }
    });

    function revealAnchor() {
        if (!pendingAnchor) return;
        var el = document.getElementById(pendingAnchor);
        pendingAnchor = "";
        if (!el || !el.classList.contains("msg")) return;
        el.classList.add("is-anchor");
        // 先頭 (誰がいつ書いたか) から見せる。長い発言で center にすると途中から始まる。
        el.scrollIntoView({ block: "start" });
    }

    document.addEventListener("htmx:afterSwap", function (e) {
        if (e.detail.target && e.detail.target.id === "chat-thread") {
            syncForm();
            revealAnchor();
        }
    });
    syncForm();
})();

/* 判断フォームの「次の担当」を、選んだ選択肢に合わせて切り替える。
 *
 * 判断ページ (/dashboard/decisions/{p}/{t}) と、やることの右ペインの両方で
 * 読む。右ペインは HTMX で差し替わる ∴ リスナは document に 1 組だけ張る。
 *
 * - 選択肢の radio は data-next (その選択肢を選んだら次に動く人の推定、
 *   無ければ空) を持つ。select は data-fallback (推定が無いときの既定) を持つ。
 * - 人が select を触ったら data-touched を立て、以後は切り替えない
 *   (手で選んだ値を黙って上書きしない)。
 * - select に無い値にはしない (Prismind 未登録の名前など)。空 (= 宛先を送らない) は
 *   select にあるので、推定も fallback も無い選択肢ではそこへ戻る。
 *
 * JS が無くても、サーバが描いた初期値のまま送れる (上乗せ)。
 */
(function () {
    "use strict";

    function selectOf(form) {
        return form.querySelector("select[name='next_participant']");
    }

    function hasOption(select, value) {
        for (var i = 0; i < select.options.length; i++) {
            if (select.options[i].value === value) return true;
        }
        return false;
    }

    document.addEventListener("change", function (e) {
        var el = e.target;
        if (!el || !el.closest) return;
        var form = el.closest("form[data-next-follow]");
        if (!form) return;
        var select = selectOf(form);
        if (!select) return;

        if (el === select) {
            select.setAttribute("data-touched", "1");
            return;
        }
        if (el.name !== "content" || el.type !== "radio" || !el.checked) return;
        if (select.getAttribute("data-touched")) return;

        // 推定の無い選択肢 (「自由記述だけ」を含む) は fallback に戻す。fallback が
        // 空なら「宛先を送らない」(value="") に戻す: 空を飛ばすと、前に選んだ
        // 選択肢の宛先が残ったまま送られる (サーバの initial_target と食い違う)。
        var next = el.getAttribute("data-next") || select.getAttribute("data-fallback") || "";
        if (hasOption(select, next)) select.value = next;
    });
})();

/* 起動できない次の担当の警告と確認 (T-decision-page-warns-unspawnable-
 * next-participant msg-2076 v0.3)。
 *
 * - 判定は材料が運ぶ Conductor の判定 (.decision-spawn の data-spawn-blocked、
 *   正規化キーの配列) だけを使う。ここで判定はしない。
 * - 実効宛先 = select の値。「宛先を送らない」なら本文の最後の単独行 NEXT:。
 *   それが判定に載っていれば警告と確認 checkbox を出し、checkbox の値を
 *   その宛先のキーにする。宛先が変わったら印を外す (確認し直し)。
 * - 本文の途中の行だけが載っている名前を指すときは、警告だけを出す。
 * - 送信の可否を決めるのはサーバ (chatroom_writes の確認検査)。これは表示だけ。
 */
(function () {
    "use strict";

    var FREEFORM_ONLY = "(自由記述のみ)";
    var HUMANS = ["human"];
    var NEXT_RE = /^\s*NEXT:\s+(\S+)/i;
    var NEXT_LINE_RE = /^\s*NEXT:\s/i;

    // ADR-11 の正規化 (core/identity_normalize.py) の表示用の写し。
    // 照合の正はサーバ側で、ここが外れても起きるのは表示のずれだけ。
    function norm(name) {
        return (name || "").trim().replace(/[\s_-]+/g, "-").toLowerCase();
    }

    function nextTargets(body) {
        var out = [];
        (body || "").split(/\r?\n/).forEach(function (line) {
            if (!NEXT_LINE_RE.test(line)) return;
            var m = NEXT_RE.exec(line);
            out.push(m ? m[1].replace(/^[*_`.,;:!。、]+|[*_`.,;:!。、]+$/g, "") : "");
        });
        return out;
    }

    function composedBody(form) {
        var content = "";
        var checked = form.querySelector("input[name='content']:checked")
            || form.querySelector("input[type='hidden'][name='content']");
        if (checked && checked.value !== FREEFORM_ONLY) content = checked.value;
        var free = form.querySelector("textarea[name='_freeform']");
        var freeform = free ? free.value : "";
        if (!content) return freeform;
        if (!freeform) return content;
        return content + "\n\n" + freeform;
    }

    function refresh(form) {
        var box = form.querySelector(".decision-spawn");
        var select = form.querySelector("select[name='next_participant']");
        if (!box || !select || !box.getAttribute("data-spawn-known")) return;
        var blocked;
        try { blocked = JSON.parse(box.getAttribute("data-spawn-blocked") || "[]"); }
        catch (err) { return; }
        function isBlocked(key) {
            return key && HUMANS.indexOf(key) < 0 && blocked.indexOf(key) >= 0;
        }
        var targets = nextTargets(composedBody(form));
        var effective = select.value
            ? norm(select.value)
            : norm(targets.length ? targets[targets.length - 1] : "");

        var ack = box.querySelector(".decision-spawn-ack");
        var checkbox = ack && ack.querySelector("input[type='checkbox']");
        if (ack && checkbox) {
            if (isBlocked(effective)) {
                if (checkbox.value !== effective) checkbox.checked = false;
                checkbox.value = effective;
                checkbox.disabled = false;
                ack.hidden = false;
            } else {
                checkbox.checked = false;
                checkbox.disabled = true;
                ack.hidden = true;
            }
        }

        var mention = box.querySelector(".decision-spawn-mention");
        if (mention) {
            var named = targets.map(norm).filter(function (k, i, all) {
                return isBlocked(k) && k !== effective && all.indexOf(k) === i;
            });
            mention.hidden = named.length === 0;
            mention.textContent = named.length
                ? "本文の NEXT: 行の " + named.join(", ")
                  + " は自動では起動されません（今の宛先には効かない行です）。"
                : "";
        }
    }

    function onEvent(e) {
        var el = e.target;
        if (!el || !el.closest) return;
        var form = el.closest("form");
        if (form) refresh(form);
    }
    document.addEventListener("change", onEvent);
    document.addEventListener("input", onEvent);

    // 初回描画 (と HTMX で差し込まれた右ペイン) でも一度合わせる: 入力を
    // 触らずに送る人にも、今の本文に合った表示を出す (PR #154 gate round 1
    // obj 1)。初回の警告文はサーバも描くので、JS が無くても欠けない。
    function refreshWithin(root) {
        if (!root || !root.querySelectorAll) return;
        var boxes = root.querySelectorAll(".decision-spawn");
        for (var i = 0; i < boxes.length; i++) {
            var form = boxes[i].closest("form");
            if (form) refresh(form);
        }
    }
    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", function () {
            refreshWithin(document);
        });
    } else {
        refreshWithin(document);
    }
    document.addEventListener("htmx:afterSwap", function (e) {
        refreshWithin(e.target);
    });
})();

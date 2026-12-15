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

    // 判例のヒントの「提案を下書きに使う」(T-precedent-hints-on-decision-cards
    // 設計 v4 C)。下書き・宛先・「自由記述のみ」をフォームに入れ、hidden の
    // _adopted_proposal を有効にする。この hidden を入れるのはこのボタンだけ。
    // 送ると、サーバは採用した時点の計画と比べる (変えていれば changed)。
    document.addEventListener("click", function (e) {
        var btn = e.target && e.target.closest && e.target.closest("[data-precedent-draft]");
        if (!btn) return;
        var form = btn.closest("form");
        if (!form) return;
        e.preventDefault();
        var option = btn.getAttribute("data-option") || "";
        var radios = form.querySelectorAll("input[type='radio'][name='content']");
        for (var i = 0; i < radios.length; i++) {
            radios[i].checked = radios[i].value === option;
        }
        var text = form.querySelector("textarea[name='_freeform']");
        if (text) text.value = btn.getAttribute("data-body") || "";
        var select = selectOf(form);
        var target = btn.getAttribute("data-target") || "";
        if (select && hasOption(select, target)) {
            select.value = target;
            select.setAttribute("data-touched", "1");
        }
        var hidden = form.querySelector("input[data-adopted-proposal]");
        if (hidden) {
            hidden.value = btn.getAttribute("data-adopted") || "";
            hidden.disabled = false;
        }
    });
})();

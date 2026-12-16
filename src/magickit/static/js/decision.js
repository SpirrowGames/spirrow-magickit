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
